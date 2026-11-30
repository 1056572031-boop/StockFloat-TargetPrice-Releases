"""The bundled hardware check cannot label missing permission or stopped frames as success."""
import sf_constants as C
from sf_camera_check import is_installed_app_identity, judge_camera_result
from tests._base import SFCase


class CameraCheckQualityTests(SFCase):
    def test_permission_frames_processing_and_stop_are_all_required(self):
        self.assertEqual(judge_camera_result("authorized", 10, 0, True), "passed")
        self.assertEqual(judge_camera_result("undetermined", 10, 0, True), "blocked")
        self.assertEqual(judge_camera_result("denied", 10, 0, True), "blocked")
        self.assertEqual(judge_camera_result("authorized", 0, 0, True), "failed")
        self.assertEqual(judge_camera_result("authorized", 10, 1, True), "failed")
        self.assertEqual(judge_camera_result("authorized", 10, 0, False), "failed")


class CameraCheckIdentityTests(SFCase):
    """只有装机版的身份才允许跑摄像头核验；名单必须跟着 sf_constants 走，不再各存一份。"""

    def test_current_and_legacy_bundle_ids_are_accepted(self):
        for bundle_id in (C.BUNDLE_ID, *C.LEGACY_BUNDLE_IDS):
            self.assertTrue(is_installed_app_identity(bundle_id), bundle_id)

    def test_other_or_missing_identities_are_refused(self):
        for bundle_id in (None, "", "org.python.python", "com.apple.Terminal"):
            self.assertFalse(is_installed_app_identity(bundle_id), repr(bundle_id))

    def test_main_refuses_to_run_outside_the_installed_app(self):
        """从裸解释器跑（包标识不是本程序）：不开摄像头，写出 blocked 结果并以 2 退出。"""
        import json
        import os
        import tempfile
        from unittest import mock

        import Foundation
        import sf_camera_check
        import sf_presence

        class _FakeBundle:
            @staticmethod
            def mainBundle():
                return _FakeBundle()

            @staticmethod
            def bundleIdentifier():
                return "org.python.python"

        with tempfile.TemporaryDirectory(prefix="sf_camera_check_") as directory:
            out = os.path.join(directory, "result.json")
            with mock.patch.object(Foundation, "NSBundle", _FakeBundle), \
                    mock.patch.object(sf_presence, "camera_access_status",
                                      return_value="undetermined"), \
                    mock.patch.object(sf_presence, "FacePresenceMonitor") as monitor:
                rc = sf_camera_check.main(["--seconds", "1", "--output", out])
            with open(out, encoding="utf-8") as fh:
                result = json.load(fh)
        self.assertEqual(rc, 2)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "requires-installed-app-identity")
        self.assertEqual(result["bundle_id"], "org.python.python")
        monitor.assert_not_called()


class CameraCheckEventLoopTests(SFCase):
    """Exercise the command orchestration, never hardware or real permission prompts."""

    def run_camera_scenario(self, authorization, times, running, stops):
        import json
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        import AppKit
        import Foundation
        import PyQt6.QtCore
        import PyQt6.QtWidgets
        import sf_camera_check
        import sf_presence

        events = []
        clock = iter(times)
        stop_results = iter(stops)
        callbacks = []
        bundle = SimpleNamespace(bundleIdentifier=lambda: C.BUNDLE_ID)
        monitor = SimpleNamespace(
            state=sf_presence.STATE_RUNNING if running else "idle",
            frames=7, detect_errors=0,
            is_starting=lambda: False,
            request_start=lambda: events.append("start"),
            request_access_once=lambda: events.append("request"),
            snapshot=lambda: (1, 123.0),
            stop=lambda **kwargs: next(stop_results),
        )

        class Timer:
            def __init__(self):
                self.timeout = SimpleNamespace(connect=callbacks.append)

            def setInterval(self, value):
                events.append(("interval", value))

            def start(self):
                events.append("timer-start")

            def stop(self):
                events.append("timer-stop")

            @staticmethod
            def singleShot(delay, callback):
                callbacks.insert(0, callback)

        class Application:
            @staticmethod
            def instance():
                return None

            def __init__(self, argv):
                self.code = None

            def setApplicationName(self, name):
                events.append(("name", name))

            def setQuitOnLastWindowClosed(self, value):
                events.append(("quit-last", value))

            def exit(self, code):
                self.code = code

            def exec(self):
                request, tick = callbacks
                request()
                for _ in range(8):
                    if self.code is not None:
                        return self.code
                    tick()
                raise AssertionError("camera command did not finish within fixture ticks")

        with tempfile.TemporaryDirectory(prefix="sf_camera_loop_") as directory:
            output = Path(directory) / "result.json"
            with mock.patch.object(Foundation, "NSBundle", SimpleNamespace(mainBundle=lambda: bundle)), \
                    mock.patch.object(PyQt6.QtCore, "QTimer", Timer), \
                    mock.patch.object(PyQt6.QtWidgets, "QApplication", Application), \
                    mock.patch.object(AppKit, "NSApp", SimpleNamespace(
                        activateIgnoringOtherApps_=lambda value: events.append("activate"))), \
                    mock.patch.object(sf_presence, "FacePresenceMonitor", return_value=monitor), \
                    mock.patch.object(sf_presence, "camera_access_status", return_value=authorization), \
                    mock.patch.object(sf_camera_check.time, "monotonic", side_effect=lambda: next(clock)):
                code = sf_camera_check.main(["--seconds", "1", "--output", str(output)])
            result = json.loads(output.read_text())
        return code, result, events

    def test_running_samples_are_written_only_after_camera_stop_completes(self):
        code, result, events = self.run_camera_scenario(
            "authorized", [0, 1, 2, 3, 4], True, [False, True])
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["frames"], 7)
        self.assertTrue(result["camera_stopped"])
        self.assertEqual(result["samples"], [{"seconds": 1, "faces": 1}])
        self.assertIn("timer-stop", events)
        self.assertIn("request", events)

    def test_denied_permission_finishes_blocked_without_starting_capture(self):
        code, result, events = self.run_camera_scenario(
            "denied", [0, 1, 2, 3], False, [True, True])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["frames"], 0)
        self.assertNotIn("start", events)

    def test_capture_start_timeout_and_failed_stop_cannot_report_success(self):
        code, result, events = self.run_camera_scenario(
            "authorized", [0, 91, 95, 96], False, [False, False])
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["camera_stopped"])
        self.assertIn("start", events)
