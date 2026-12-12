"""Quota and mid-task handoffs without spending real API quota."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from test_latency_regressions import OfflineCase
from test_major_tasks import response, PLAN, done
from command_runtime import CommandContext, command_scope
from model_routing import ModelHealth, classify_failure, duration_seconds, model_list
from task_engine import TaskStore


class APIError(RuntimeError):
    def __init__(self, status, message, headers=None, body=None):
        super().__init__(message)
        self.status_code = status
        self.response = NS(headers=headers or {}, status_code=status)
        self.body = body


def gemini(*calls, text=""):
    return NS(candidates=[], function_calls=[NS(name=name, args=args) for name, args in calls], text=text)


class TestQuotaPolicy(OfflineCase):
    def test_retry_after_and_groq_reset_headers(self):
        failure = classify_failure("groq", APIError(429, "rate limit", {
            "Retry-After": "2", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "2m5s",
        }))
        self.assertEqual(failure.cooldown, 125)
        self.assertEqual(failure.reason, "rate limit")
        failure = classify_failure("groq", APIError(429, "Requests per day", {"Retry-After": "723"}))
        self.assertEqual(failure.cooldown, 723)
        self.assertEqual(duration_seconds("1h3m2.5s"), 3782.5)
        self.assertIsNone(duration_seconds("nan"))

    def test_retry_after_http_date(self):
        stamp = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc).timestamp()
        error = APIError(429, "rate limit", {"Retry-After": "Wed, 09 Dec 2026 10:01:00 GMT"})
        self.assertEqual(classify_failure("groq", error, now=stamp).cooldown, 60)

    def test_google_daily_quota_outlasts_generic_short_retry(self):
        stamp = datetime(2026, 12, 9, 7, 50, tzinfo=timezone.utc).timestamp()
        error = APIError(429, "RESOURCE_EXHAUSTED", body={"error": {"details": [
            {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
            {"retryDelay": "30s"},
        ]}})
        failure = classify_failure("gemini", error, now=stamp)
        self.assertEqual(failure.reason, "daily quota")
        # Midnight Pacific is 08:00 UTC in December; no tz database uses a
        # conservative day-long fallback, never the misleading 30-second hint.
        self.assertIn(failure.cooldown, (602, 86400))

    def test_google_minute_quota_uses_retry_info(self):
        error = APIError(429, "RESOURCE_EXHAUSTED", body={"details": [
            {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}, {"retryDelay": "17.5s"},
        ]})
        self.assertEqual(classify_failure("gemini", error).cooldown, 17.5)
        self.assertEqual(classify_failure("groq", APIError(429, "Please try again in 3m2s")).cooldown, 182)

    def test_cooldowns_expire_and_are_scoped_to_provider(self):
        health = ModelHealth()
        with patch("model_routing.time.time", return_value=100):
            health.fail("gemini", "same-name", APIError(429, "rate limit", {"retry-after": "60"}))
            self.assertFalse(health.available("gemini", "same-name"))
            self.assertTrue(health.available("groq", "same-name"))
        with patch("model_routing.time.time", return_value=161):
            self.assertTrue(health.available("gemini", "same-name"))

    def test_authentication_and_model_permission_have_different_scope(self):
        health = ModelHealth()
        health.fail("groq", "a", APIError(401, "bad credential"))
        self.assertFalse(health.available("groq", "b"))
        self.assertTrue(health.available("gemini", "b"))
        health.fail("gemini", "a", APIError(403, "model access denied"))
        self.assertTrue(health.available("gemini", "b"))
        self.assertIsNone(classify_failure("groq", APIError(400, "malformed payload")))

    def test_custom_model_lists_deduplicate_and_bound_attempts(self):
        with patch.dict(os.environ, {"GEMINI_FALLBACK_MODELS": "model-a, model-b,model-a", "GROQ_FALLBACK_MODELS": ""}):
            self.assertEqual(model_list("GEMINI_FALLBACK_MODELS", []), ["model-a", "model-b"])
            self.assertEqual(model_list("GROQ_FALLBACK_MODELS", ["default"]), ["default"])


class TestModelHandoffs(OfflineCase):

    def test_groq_answers_after_old_round_limit(self):
        brain = self.brain()
        client = brain._groq_client.chat.completions.create
        client.side_effect = [response(("sample", {"index": i})) for i in range(5)] + [response(text="Five results.")]
        def sample(index):
            return {"ok": True, "value": index}
        with patch.dict("brain.TOOL_MAP", {"sample": sample}):
            self.assertEqual(brain.process_command("sample values"), "Five results.")
        self.assertEqual(brain.last_metrics["rounds"], 6)

    def test_repeated_batch_finishes_with_no_tools(self):
        brain = self.brain()
        client = brain._groq_client.chat.completions.create
        def reply(**kw):
            if "tools" in kw:
                return response(("sample", {}))
            self.assertTrue(any(m["role"] == "tool" for m in kw["messages"]))
            return response(text="The sample is 42.")
        client.side_effect = reply
        with patch.dict("brain.TOOL_MAP", {"sample": lambda: {"ok": True, "value": 42}}):
            self.assertEqual(brain.process_command("sample value"), "The sample is 42.")
        self.assertLessEqual(client.call_count, brain.max_rounds + 1)

    def test_groq_only_ignores_inherited_gemini_key(self):
        from model_routing import configured_gemini_key
        with patch.dict(os.environ, {"GEMINI_API_KEY": "unused", "BRAIN_PROVIDER": "groq_only"}):
            self.assertEqual(configured_gemini_key(), "")

    def test_all_groq_models_fail_then_gemini_continues_exact_pending_task(self):
        brain = self.brain()
        target = Path(self.tmp.name) / "once.txt"
        args = {"path": str(target), "content": "once", "append": True}
        calls = []
        def groq(**kw):
            calls.append(kw["model"])
            if len(calls) == 1:
                return response(PLAN)
            if len(calls) == 2:
                return response(("write_file_text", args), done(1))
            raise APIError(429, "Requests per day exhausted", {"Retry-After": "3600"})
        brain._groq_client.chat.completions.create.side_effect = groq
        brain._gemini_client.models.generate_content.side_effect = [
            gemini(("write_file_text", args), ("read_file_text", {"path": str(target)}), done(2)),
            gemini(text="Saved and checked, Sir."),
        ]
        self.assertEqual(brain.process_command("Major task: write and verify a file"), "Saved and checked, Sir.")
        self.assertEqual(target.read_text(), "once")
        self.assertEqual(set(calls), {brain.groq_model, *brain.groq_fallback_models})
        prompt = brain._gemini_client.models.generate_content.call_args_list[0].kwargs["contents"][0].parts[0].text
        self.assertIn("Execution checkpoint", prompt)
        self.assertIn(str(target.resolve()).replace("\\", "\\\\").lower(), prompt.lower())
        self.assertEqual(TaskStore().latest()["status"], "completed")
        self.assertEqual(brain.last_metrics["rounds"], 4)
        self.assertGreaterEqual(brain.last_metrics["model_switches"], 3)

    def test_all_gemini_models_fail_then_groq_finishes_without_repeating_action(self):
        brain = self.brain()
        brain.brain_provider = "gemini"
        count = 0
        def generate(**kw):
            nonlocal count
            count += 1
            if count == 1:
                return gemini(("test_action", {}))
            raise APIError(429, "rate limit", {"Retry-After": "60"})
        brain._gemini_client.models.generate_content.side_effect = generate
        brain._groq_client.chat.completions.create.side_effect = [response(("test_action", {})), response(text="Finished.")]
        action = MagicMock(return_value={"ok": True, "path": "already-created.txt"})
        with patch.dict("brain.TOOL_MAP", {"test_action": action}):
            self.assertEqual(brain.process_command("perform action"), "Finished.")
        action.assert_called_once()
        messages = brain._groq_client.chat.completions.create.call_args_list[0].kwargs["messages"]
        self.assertIn("already-created.txt", messages[1]["content"])

    def test_same_gemini_provider_handoff_keeps_results_without_old_signature(self):
        brain = self.brain()
        brain._groq_client = None
        from google.genai import types
        native = types.Content(role="model", parts=[types.Part.from_function_call(name="test_action", args={})])
        native.parts[0].thought_signature = b"private-model-signature"
        seen = []
        def generate(**kw):
            seen.append(kw)
            if len(seen) == 1:
                return NS(candidates=[NS(content=native)], function_calls=[NS(name="test_action", args={})], text="")
            if len(seen) == 2:
                raise APIError(429, "quota", {"Retry-After": "60"})
            self.assertFalse(any(getattr(part, "thought_signature", None) for c in kw["contents"] for part in c.parts))
            self.assertIn("Execution checkpoint", kw["contents"][-1].parts[0].text)
            return gemini(text="Finished.")
        brain._gemini_client.models.generate_content.side_effect = generate
        action = MagicMock(return_value={"ok": True})
        with patch.dict("brain.TOOL_MAP", {"test_action": action}):
            self.assertEqual(brain.process_command("perform action"), "Finished.")
        action.assert_called_once()
        self.assertNotEqual(seen[0]["model"], seen[-1]["model"])

    def test_completed_action_deduplicates_implicit_and_explicit_defaults(self):
        brain = self.brain()
        calls = []
        def action(mode="append"):
            calls.append(mode)
            return {"ok": True}
        brain._groq_client.chat.completions.create.side_effect = [response(("action", {})), APIError(401, "bad key")]
        brain._gemini_client.models.generate_content.side_effect = [gemini(("action", {"mode": "append"})), gemini(text="Done.")]
        with patch.dict("brain.TOOL_MAP", {"action": action}):
            self.assertEqual(brain.process_command("perform action"), "Done.")
        self.assertEqual(calls, ["append"])

    def test_conversation_context_survives_later_provider_switch(self):
        brain = self.brain()
        brain._groq_client.chat.completions.create.return_value = response(text="The project is called Atlas.")
        brain.process_command("Remember the project name Atlas")
        brain._groq_client.chat.completions.create.side_effect = APIError(401, "bad key")
        brain._gemini_client.models.generate_content.return_value = gemini(text="Atlas.")
        self.assertEqual(brain.process_command("What is its name?"), "Atlas.")
        contents = brain._gemini_client.models.generate_content.call_args.kwargs["contents"]
        self.assertEqual(contents[1].parts[0].text, "The project is called Atlas.")

    def test_cooling_models_skipped_on_next_command_then_rejoin(self):
        brain = self.brain()
        brain._gemini_client = None
        brain._groq_client.chat.completions.create.side_effect = [APIError(429, "rate limit", {"retry-after": "600"}), response(text="Ready.")]
        brain.process_command("hello")
        brain._groq_client.chat.completions.create.reset_mock(side_effect=True)
        brain._groq_client.chat.completions.create.return_value = response(text="Ready.")
        brain.process_command("hello again")
        self.assertNotEqual(brain._groq_client.chat.completions.create.call_args.kwargs["model"], brain.groq_model)
        brain._health.clear()
        brain.process_command("hello once more")
        self.assertEqual(brain._groq_client.chat.completions.create.call_args.kwargs["model"], brain.groq_model)

    def test_every_model_exhausted_stops_without_retry_storm(self):
        brain = self.brain()
        brain._groq_client.chat.completions.create.side_effect = APIError(429, "rate limit", {"retry-after": "600"})
        brain._gemini_client.models.generate_content.side_effect = APIError(429, "rate limit", {"retry-after": "600"})
        self.assertIn("unavailable", brain.process_command("hello"))
        first = brain.last_metrics["attempts"]
        self.assertEqual(first, 3 + 4)
        self.assertIn("unavailable", brain.process_command("hello again"))
        self.assertEqual(brain.last_metrics["attempts"], 0)
        self.assertEqual(brain.last_metrics["rounds"], 0)

    def test_cancel_during_failed_request_does_not_switch(self):
        brain = self.brain()
        context = CommandContext(20)
        def cancelled(**kw):
            context.cancelled.set()
            raise APIError(429, "quota")
        brain._groq_client.chat.completions.create.side_effect = cancelled
        with command_scope(context):
            self.assertEqual(brain.process_command("hello"), "")
        self.assertEqual(brain._groq_client.chat.completions.create.call_count, 1)
        brain._gemini_client.models.generate_content.assert_not_called()

    def test_failed_mutation_stops_same_provider_handoff(self):
        brain = self.brain()
        brain._groq_client = None
        brain._gemini_client.models.generate_content.side_effect = [gemini(("action", {})), APIError(429, "quota")]
        with patch.dict("brain.TOOL_MAP", {"action": lambda: {"ok": False, "error": "partial write"}}):
            self.assertIn("check its result", brain.process_command("perform action"))
        self.assertEqual(brain._gemini_client.models.generate_content.call_count, 2)

    def test_gemini_38_uses_supported_quick_thinking_level(self):
        brain = self.brain()
        cfg = brain._build_gemini_config_for_model("gemini-3.8-flash")
        self.assertEqual(cfg.thinking_config.thinking_level.value, "LOW")

    def test_failed_mutation_stops_groq_model_handoff(self):
        brain = self.brain()
        brain._groq_client.chat.completions.create.side_effect = [response(("action", {})), APIError(429, "quota")]
        with patch.dict("brain.TOOL_MAP", {"action": lambda: {"ok": False, "error": "partial write"}}):
            self.assertIn("check its result", brain.process_command("perform action"))
        self.assertEqual(brain._groq_client.chat.completions.create.call_count, 2)
        brain._gemini_client.models.generate_content.assert_not_called()

