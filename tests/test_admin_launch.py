"""Admin-launch regressions; no UAC prompts, hardware, or real application startup."""
import json
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

from test_latency_regressions import OfflineCase
import main


class TestAdminLaunch(OfflineCase):
    def run_main(self, argv, elevated, approval=False):
        with patch.object(main.sys, "argv", ["main.py", *argv]), \
             patch.object(main, "load_dotenv"), patch.object(main, "_configure_logging"), \
             patch.object(main, "_is_admin", return_value=elevated), \
             patch.object(main, "_relaunch_as_admin", return_value=approval) as relaunch, \
             patch.object(main, "_write_runtime_status") as status, \
             patch.object(main, "QApplication") as qt, patch.object(main, "JarvisApp") as app:
            app.return_value.start.return_value = 0
            code = main.main()
            return code, relaunch, status, qt, app

    def test_denied_elevation_never_silently_runs_standard(self):
        code, relaunch, _, qt, app = self.run_main([], False, False)
        self.assertEqual(code, 1)
        relaunch.assert_called_once()
        qt.instance.assert_not_called()
        app.assert_not_called()

    def test_approved_elevation_parent_exits_without_duplicate_instance(self):
        code, relaunch, _, qt, app = self.run_main(["--minimized"], False, True)
        self.assertEqual(code, 0)
        relaunch.assert_called_once_with(minimized=True)
        app.assert_not_called()

    def test_elevated_child_checks_token_and_cannot_relaunch_in_loop(self):
        code, relaunch, _, _, app = self.run_main(["--elevated-child"], False)
        self.assertEqual(code, 1)
        relaunch.assert_not_called()
        app.assert_not_called()

    def test_actual_admin_token_runs_app_and_reports_status(self):
        code, relaunch, status, _, app = self.run_main(["--elevated-child"], True)
        self.assertEqual(code, 0)
        relaunch.assert_not_called()
        self.assertTrue(app.call_args.kwargs["is_admin"])
        self.assertEqual([c.args for c in status.call_args_list], [("starting", True), ("ready", True), ("stopped", True)])

    def test_explicit_standard_mode_still_available(self):
        code, relaunch, _, _, app = self.run_main(["--no-admin"], False)
        self.assertEqual(code, 0)
        relaunch.assert_not_called()
        self.assertFalse(app.call_args.kwargs["is_admin"])

    def test_elevation_quotes_arguments_and_adds_child_guard_once(self):
        execute = MagicMock(return_value=42)
        with patch.object(main.sys, "argv", ["main.py", "--test-hud", "--elevated-child"]), \
             patch.object(main.ctypes.windll.shell32, "ShellExecuteW", execute):
            self.assertTrue(main._relaunch_as_admin())
        args = execute.call_args.args
        self.assertEqual(args[1], "runas")
        self.assertEqual(args[3], subprocess.list2cmdline([str(Path(main.__file__).resolve()), "--test-hud", "--elevated-child"]))

    def test_runtime_status_is_current_process_and_actual_mode(self):
        output = Path(self.tmp.name) / "runtime.json"
        with patch.object(main, "RUNTIME_STATUS_PATH", output):
            main._write_runtime_status("ready", True)
        data = json.loads(output.read_text())
        self.assertEqual(data["state"], "ready")
        self.assertTrue(data["administrator"])
        self.assertEqual(data["pid"], main.os.getpid())

    def test_brain_reports_real_privileges_instead_of_assuming_admin(self):
        brain = self.brain()
        with patch.object(main.ctypes.windll.shell32, "IsUserAnAdmin", return_value=0):
            self.assertIn("Actual Windows access: Standard user", brain._system_prompt())
        with patch.object(main.ctypes.windll.shell32, "IsUserAnAdmin", return_value=1):
            self.assertIn("Actual Windows access: Administrator", brain._system_prompt())
