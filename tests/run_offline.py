"""Run unit and latency checks without cloud access, real audio, or desktop actions."""

import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))


def main():
    with tempfile.TemporaryDirectory(prefix="jarvis_offline_") as folder:
        env = {key: "" for key in ("GROQ_API_KEY", "GEMINI_API_KEY", "FISH_API_KEY", "EMAIL_ADDRESS", "EMAIL_PASSWORD", "EMAIL_ACCOUNTS")}
        env["JARVIS_DB_PATH"] = str(Path(folder) / "memory.db")
        env["JARVIS_TASK_DB_PATH"] = ""
        with patch.dict(os.environ, env), patch.object(socket.socket, "connect", side_effect=AssertionError("Live network forbidden")):
            import test_jarvis_modules as existing
            import test_latency_regressions as latency
            import test_major_tasks as major
            import test_model_routing as routing
            import test_admin_launch as admin
            import test_email_accounts as mail
            selected = [
                "TestSafetyGate.test_tier_classification",
                "TestSafetyGate.test_ui_approval_and_rejection",
                "TestTools.test_file_manager_lifecycle",
                "TestTools.test_email_missing_creds_graceful",
                "TestVoiceAndListener.test_listener_helpers",
                "TestBrainAdvisorTelemetry.test_brain_tools_and_fallback",
                "TestBrainAdvisorTelemetry.test_gemini_smart_model_router_and_rate_limit_fallback",
                "TestBrainAdvisorTelemetry.test_groq_tool_call_and_whisper_stt_mocked",
                "TestBrainAdvisorTelemetry.test_fast_router_lean_prompt_parallel_tools_and_latency_log",
                "TestBrainAdvisorTelemetry.test_advisor_chips",
                "TestBrainAdvisorTelemetry.test_gpu_telemetry_never_pops_console_window",
            ]
            suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(name, existing) for name in selected)
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(latency))
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(major))
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(routing))
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(admin))
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(mail))
            with patch.dict("brain.TOOL_MAP", {"audio_control": lambda **kw: {"ok": True, "volume_percent": 50}}):
                result = unittest.TextTestRunner(verbosity=2).run(suite)
            return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
