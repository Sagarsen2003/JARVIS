"""Major-task regressions with mocked providers and temporary artifacts only."""

import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from test_latency_regressions import OfflineCase
from command_runtime import CommandContext, CommandQueue, CommandTimeout, command_scope
from fast_router import FastRouter
from task_profiles import select_task_profile
from task_engine import TaskSession, TaskStore, compact_result
from tools.file_manager import read_file_text


def response(*calls, text=""):
    items = [NS(id=f"call_{i}", function=NS(name=name, arguments=json.dumps(args)))
             for i, (name, args) in enumerate(calls)]
    return NS(choices=[NS(message=NS(content=text, tool_calls=items))])


PLAN = ("set_task_plan", {"steps": ["Write artifact", "Verify artifact"]})


def done(step):
    return ("update_task_step", {"step_number": step, "status": "completed", "evidence": "Inspected the successful tool result."})


class TestMajorTasks(OfflineCase):
    def test_major_blender_failure_does_not_substitute_unrelated_demo(self):
        from tools.blender_3d import _generate_bpy_via_gemini
        context = CommandContext(60, profile=select_task_profile("Create a Blender scene"))
        with command_scope(context), self.assertRaisesRegex(RuntimeError, "explicit bpy_script"):
            _generate_bpy_via_gemini("a detailed airplane", Path(self.tmp.name) / "plane.blend", "Blender")
        client = MagicMock()
        client.models.generate_content.side_effect = RuntimeError("503 unavailable")
        with command_scope(context), patch.dict(os.environ, {"GEMINI_API_KEY": "offline"}), patch("tools.blender_3d.genai.Client", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "code generation failed"):
                _generate_bpy_via_gemini("a detailed airplane", Path(self.tmp.name) / "plane.blend", "Blender")
        client.close.assert_called_once()

    def test_test_command_reruns_after_code_changes(self):
        brain = self.brain()
        brain.profile = select_task_profile("Major task: fix code")
        brain._task = TaskSession("fix code", TaskStore())
        brain._task.plan(["Fix and test"])
        terminal = MagicMock(side_effect=[{"ok": False, "error": "test failed"}, {"ok": True}])
        writer = MagicMock(return_value={"ok": True})
        with patch.dict("brain.TOOL_MAP", {"run_terminal_command": terminal, "write_file_text": writer}):
            args = {"command": "python -m pytest"}
            self.assertFalse(brain._execute_tool_with_safety("run_terminal_command", args)["ok"])
            brain._execute_tool_with_safety("write_file_text", {"path": "app.py", "content": "fixed"})
            self.assertTrue(brain._execute_tool_with_safety("run_terminal_command", args)["ok"])
        self.assertEqual(terminal.call_count, 2)

    def test_round_and_call_limits_are_shared_across_provider_recovery(self):
        brain = self.brain()
        with patch.dict(os.environ, {"JARVIS_MAJOR_MAX_ROUNDS": "4"}):
            brain._groq_client.chat.completions.create.side_effect = [response(PLAN), response(PLAN), RuntimeError("400 invalid request")]
            brain._gemini_client.models.generate_content.return_value = NS(
                candidates=[], function_calls=[NS(name="set_task_plan", args={"steps": ["Check"]})], text="")
            brain.process_command("Major task: check files")
        self.assertEqual(brain.last_metrics["rounds"], 4)
        self.assertEqual(brain._gemini_client.models.generate_content.call_count, 2)
        with self.assertRaises(CommandTimeout):
            brain._execute_tool_calls_parallel([("read_file_text", {})] * 49, "test")

    def test_gemini_major_schema_and_budget_then_quick_budget_reset(self):
        brain = self.brain()
        brain._groq_client = None
        brain._gemini_client.models.generate_content.return_value = NS(candidates=[], function_calls=[], text="Need more detail.")
        brain.process_command("Major task: create a project")
        config = brain._gemini_client.models.generate_content.call_args.kwargs["config"]
        self.assertEqual(config.max_output_tokens, 4096)
        self.assertGreater(config.http_options.timeout, 20000)
        # Run the installed SDK's schema conversion offline too, as it differs
        # from the hand-built Groq schema.
        from google.genai import types
        from task_engine import TASK_TOOLS
        for fn in TASK_TOOLS:
            schema = types.FunctionDeclaration.from_callable(client=brain._gemini_client, callable=fn)
            self.assertEqual(schema.name, fn.__name__)
        brain.process_command("hello")
        config = brain._gemini_client.models.generate_content.call_args.kwargs["config"]
        self.assertEqual(config.max_output_tokens, 220)
        self.assertLessEqual(config.http_options.timeout, 8000)

    def test_profile_detection_and_fast_dispatch(self):
        for text in ("Build a project", "Create a Blender scene", "research a report", "open notepad then save a note", "Major task: help me"):
            with self.subTest(text=text):
                self.assertTrue(select_task_profile(text).major)
                self.assertFalse(FastRouter().try_dispatch(text).matched)
        for text in ("open notepad", "what time is it", "check CPU", "hello"):
            self.assertFalse(select_task_profile(text).major)
        with patch.dict(os.environ, {"JARVIS_MAJOR_TIMEOUT_SECONDS": "nan", "JARVIS_MAJOR_MAX_ROUNDS": "bad"}):
            self.assertEqual(select_task_profile("Major task: test").timeout, 300)
            self.assertEqual(select_task_profile("Major task: test").max_rounds, 16)

    def test_queue_wait_does_not_consume_active_budget(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        seen = {}
        def execute(text, metrics, context):
            if text == "first":
                entered.set()
                release.wait(2)
            else:
                seen.update(wait=time.perf_counter() - context.submitted_at,
                            left=context.remaining(), major=context.profile.major)
                finished.set()
        commands = CommandQueue(execute)
        self.addCleanup(commands.close)
        self.addCleanup(release.set)
        commands.submit("first")
        self.assertTrue(entered.wait(1))
        commands.submit("Major task: build project")
        time.sleep(0.08)
        release.set()
        self.assertTrue(finished.wait(1))
        self.assertGreater(seen["wait"], 0.07)
        self.assertGreater(seen["left"], 299.9)
        self.assertTrue(seen["major"])

    def test_major_workflow_writes_reads_and_saves_verified_progress(self):
        brain = self.brain()
        brain._gemini_client = None
        target = Path(self.tmp.name) / "artifact.txt"
        updates = []
        brain._state_cb = lambda **kw: updates.append(kw)
        brain._groq_client.chat.completions.create.side_effect = [
            response(PLAN), response(("write_file_text", {"path": str(target), "content": "checked"})),
            response(done(1)), response(("read_file_text", {"path": str(target)})),
            response(done(2)), response(text="Artifact saved and checked, Sir."),
        ]
        self.assertEqual(brain.process_command("Major task: write and verify an artifact"), "Artifact saved and checked, Sir.")
        self.assertEqual(target.read_text(), "checked")
        data = TaskStore().latest()
        self.assertEqual(data["status"], "completed")
        self.assertEqual([c["status"] for c in data["calls"]], ["succeeded", "succeeded"])
        self.assertEqual(brain.last_metrics["rounds"], 6)  # More than the old four-round limit.
        self.assertIn("2 of 2", brain.get_task_status())
        self.assertTrue(any(u.get("task_progress", {}).get("status") == "completed" for u in updates))
        kw = brain._groq_client.chat.completions.create.call_args_list[0].kwargs
        self.assertEqual(kw["max_tokens"], 4096)
        self.assertGreater(kw["timeout"], 20)
        self.assertIn("set_task_plan", [t["function"]["name"] for t in kw["tools"]])

    def test_plan_and_evidence_required_and_unverified_final_is_incomplete(self):
        brain = self.brain()
        write = MagicMock(return_value={"ok": True})
        brain._groq_client.chat.completions.create.side_effect = [
            response(("write_file_text", {"path": "never.txt", "content": "no"})),
            response(PLAN), response(done(1)), response(text="Done."),
        ]
        with patch.dict("brain.TOOL_MAP", {"write_file_text": write}):
            reply = brain.process_command("Major task: build a report")
        write.assert_not_called()
        self.assertTrue(reply.startswith("Task incomplete"))
        self.assertEqual(TaskStore().latest()["status"], "incomplete")

    def test_mutating_batch_is_ordered_and_stops_after_failure(self):
        brain = self.brain()
        events = []
        def first():
            time.sleep(0.04)
            events.append("first")
            return {"ok": True}
        def second():
            self.assertEqual(events, ["first"])
            events.append("second")
            return {"ok": False, "error": "stop"}
        third = MagicMock(return_value={"ok": True})
        with patch.dict("brain.TOOL_MAP", {"first": first, "second": second, "third": third}):
            result, _ = brain._execute_tool_calls_parallel([("first", {}), ("second", {}), ("third", {})], "test")
        self.assertEqual(events, ["first", "second"])
        self.assertTrue(result[-1]["skipped"])
        third.assert_not_called()

    def test_provider_recovery_reuses_completed_mutation(self):
        brain = self.brain()
        target = Path(self.tmp.name) / "once.txt"
        args = {"path": str(target), "content": "once", "append": True}
        brain._groq_client.chat.completions.create.side_effect = [
            response(PLAN), response(("write_file_text", args)), RuntimeError("400 invalid request"),
        ]
        def recover(clean, enriched):
            self.assertIn("Execution checkpoint", enriched)
            result = brain._execute_tool_with_safety("write_file_text", args)
            self.assertTrue(result["reused_completed_result"])
            brain._execute_tool_with_safety(*done(1))
            brain._execute_tool_with_safety("read_file_text", {"path": str(target)})
            brain._execute_tool_with_safety(*done(2))
            return "Checked."
        with patch.object(brain, "_process_with_gemini_router", side_effect=recover) as fallback:
            self.assertEqual(brain.process_command("Major task: write and check file"), "Checked.")
        fallback.assert_called_once()
        self.assertEqual(target.read_text(), "once")

    def test_failed_mutation_prevents_provider_replanning(self):
        brain = self.brain()
        brain._groq_client.chat.completions.create.side_effect = [
            response(PLAN), response(("write_file_text", {"path": "x", "content": "y"})), RuntimeError("400 invalid request"),
        ]
        with patch.dict("brain.TOOL_MAP", {"write_file_text": lambda **kw: {"ok": False}}), patch.object(brain, "_process_with_gemini_router") as fallback:
            brain.process_command("Major task: write a report")
        fallback.assert_not_called()
        self.assertFalse(brain._task.can_recover())

    def test_cancel_preserves_results_without_running_next_action(self):
        brain = self.brain()
        context = CommandContext(10, profile=select_task_profile("Major task: test"))
        def action():
            context.cancelled.set()
            return {"ok": True, "path": "completed-before-cancel"}
        later = MagicMock()
        brain._groq_client.chat.completions.create.side_effect = [response(PLAN), response(("action", {}), ("later", {}))]
        with command_scope(context), patch.dict("brain.TOOL_MAP", {"action": action, "later": later}):
            self.assertEqual(brain.process_command("Major task: test"), "")
        later.assert_not_called()
        data = TaskStore().latest()
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(data["calls"][0]["status"], "succeeded")

    def test_timeout_preserves_uncertain_action_and_uses_shared_deadline(self):
        brain = self.brain()
        brain._groq_client.chat.completions.create.side_effect = [response(PLAN), response(("action", {}))]
        def action():
            raise CommandTimeout("deadline")
        with patch.dict("brain.TOOL_MAP", {"action": action}):
            self.assertIn("execution limit", brain.process_command("Major task: build project"))
        data = TaskStore().latest()
        self.assertEqual(data["status"], "timed_out")
        self.assertEqual(data["calls"][0]["status"], "uncertain")
        self.assertFalse(brain._task.can_recover())

    def test_status_bypasses_queue_and_does_not_interrupt_safety_speech(self):
        from main import JarvisApp
        app = NS(listener=MagicMock(), brain=MagicMock(), hud=MagicMock(), commands=MagicMock(), voice=MagicMock())
        app.brain.get_task_status.return_value = "Task running: 1 of 3."
        JarvisApp.handle_user_command(app, "task status")
        app.commands.submit.assert_not_called()
        app.voice.speak.assert_not_called()
        self.assertEqual(app.hud.update_state.call_args.kwargs["transcript"], "Task running: 1 of 3.")

    def test_safe_confirmation_and_malformed_arguments(self):
        brain = self.brain()
        brain.profile = select_task_profile("Major task: test")
        brain._task = TaskSession("test", TaskStore())
        brain._task.plan(["Check action"])
        destructive = MagicMock()
        with patch.dict("brain.TOOL_MAP", {"empty_recycle_bin": destructive}), patch.object(brain.safety_gate, "request_confirmation", return_value=(False, "declined")) as gate:
            result = brain._execute_tool_with_safety("empty_recycle_bin", {})
            self.assertTrue(result["aborted"])
            gate.assert_called_once()
            self.assertFalse(brain._execute_tool_with_safety("empty_recycle_bin", {"__invalid_tool_arguments__": True})["ok"])
        destructive.assert_not_called()

    def test_store_survives_new_session_and_completion_cannot_regress(self):
        session = TaskSession("test", TaskStore())
        self.assertFalse(session.plan("invalid")["ok"])
        session.plan(["One", "Two"])
        idx = session.begin_call("read_file_text", {"path": "x"})
        session.end_call(idx, {"ok": True})
        self.assertTrue(session.progress(1, "completed", "Read result")["ok"])
        session.progress(1, "running")
        self.assertEqual(session.snapshot()["current_step"], 2)
        brain = self.brain()
        self.assertIn("interrupted in a previous session", brain.get_task_status())
        self.assertFalse(session.plan(["Changed", "Two"])["ok"])

    def test_read_large_file_in_bounded_unicode_chunks(self):
        target = Path(self.tmp.name) / "large.txt"
        content = "αβ🌍" * 3000
        target.write_text(content, encoding="utf-8")
        chunks, offset = [], 0
        while offset is not None:
            result = read_file_text(str(target), max_chars=1000000, start_char=offset)
            self.assertLessEqual(len(result["content"]), 4000)
            chunks.append(result["content"])
            offset = result["next_start_char"]
        self.assertEqual("".join(chunks), content)
        self.assertLess(len(json.dumps(compact_result({"ok": False, "error": "e" * 100000}))), 6500)
