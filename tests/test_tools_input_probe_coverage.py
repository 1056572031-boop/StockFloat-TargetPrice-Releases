"""真实覆盖 tools/*_latency_probe 的安全边界与结果判定。"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TOOLS))

try:
    from _base import SFCase
except ImportError:  # pragma: no cover
    from tests._base import SFCase


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INPUT = load_tool("input_latency_probe")
TYPING = load_tool("typing_latency_probe")
GLASS = load_tool("glass_follow_probe")


class InputLatencyContracts(SFCase):
    def test_percentile_is_sorted_and_uses_one_based_rank(self):
        self.assertEqual(INPUT._pct([9, 1, 5, 3], 0.5), 3)  # discipline-ok(R5): tested percentile helper
        self.assertEqual(INPUT._pct([8, 2], 0.0), 2)  # discipline-ok(R5): tested percentile helper
        self.assertEqual(INPUT._pct([4], 1.0), 4)  # discipline-ok(R5): tested percentile helper

    def test_child_arguments_keep_defaults_and_native_switch(self):
        args = INPUT.child_args([])  # discipline-ok(R5): CLI parser has no public wrapper
        self.assertEqual(args.scenarios, "hover,press,drag,resize,drag_panel")
        self.assertEqual(args.mode, "trading")
        self.assertTrue(args.native)

        args = INPUT.child_args(["--scenarios", "idle,hover", "--mode", "off", "--no-native"])
        self.assertEqual(args.scenarios, "idle,hover")
        self.assertEqual(args.mode, "off")
        self.assertFalse(args.native)

    def test_child_arguments_reject_unknown_mode(self):
        with self.assertRaises(SystemExit):
            INPUT.child_args(["--mode", "holiday"])

    def test_brief_reports_errors_and_all_available_measurements(self):
        data = {
            "mode": "trading", "native": False, "trading_clock": True,
            "stubbed": ["_force_top"], "window": {"w": 100, "h": 80},
            "target_step_ms": 8.0, "screen_refresh_hint": "60Hz",
            "scenarios": {
                "failed": {"error": "not opened"},
                "drag": {
                    "steps": 4, "delivered_input_events": 4, "moved_px": 12,
                    "events_per_s": {"MouseMove": 20.0},
                    "update_per_s": {"drag.py|整窗": 3.0},
                    "paint_per_s": {"render.py|局部": 4.0},
                    "step_gap_ms": {"mean": 8.1, "lag_pct": 1.2, "p95": 9.0, "max": 10.0},
                    "queue_wait_ms": {"mean": 0.3, "p95": 0.5, "max": 0.7},
                    "in2paint_ms": {"mean": 1.0, "p95": 1.2, "max": 1.4, "n": 4},
                    "trail_px": {"mean": 0.5, "max": 1.0},
                    "press_feedback_ms": {"mean": 2.0, "max": 3.0, "n": 1},
                    "release_settle_ms": 4.0,
                    "handlers": {"move": {"n": 4, "mean_us": 2.0, "p95_us": 3.0,
                                                "max_us": 4.0, "total_ms": 0.01}},
                    "release_then": {"release": {"n": 1, "mean_us": 2.0,
                                                   "max_us": 3.0, "total_ms": 0.0}},
                },
                "idle": {"update_per_s": {"a": 1.0}, "paint_per_s": {"b": 2.0}},
            },
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            INPUT.brief(data)  # discipline-ok(R5): reporting helper is the tested unit
        text = out.getvalue()
        for expected in ("指针交互延迟画像", "退化模式", "[failed]", "未完成",
                         "手势生效核对", "Qt 事件到达速率", "update() 请求来源",
                         "实际绘制来源", "实际节拍", "排队等待", "输入→画完",
                         "按下→按下态上屏", "松开→收口完成", "(松开后)"):
            self.assertIn(expected, text)

    def test_main_emits_json_from_child_result(self):
        child = {"mode": "off", "native": False, "trading_clock": False,
                 "stubbed": [], "window": {"w": 1, "h": 2}, "target_step_ms": 8,
                 "steps_per_gesture": 1, "scenarios": {}}
        completed = types.SimpleNamespace(stdout=json.dumps(child), stderr="", returncode=0)
        out = io.StringIO()
        with mock.patch.object(INPUT.subprocess, "run", return_value=completed) as run, \
                mock.patch.object(INPUT.sys, "argv", ["input_latency_probe.py", "--json", "--no-native"]), \
                contextlib.redirect_stdout(out):
            INPUT.main()  # discipline-ok(R5): CLI entrypoint is tested without GUI child
        self.assertEqual(json.loads(out.getvalue()), child)
        command = run.call_args.args[0]
        self.assertIn("--child", command)
        self.assertIn("--no-native", command)

    def test_main_reports_empty_child_output_and_exits(self):
        completed = types.SimpleNamespace(stdout="", stderr="child failed", returncode=1)
        with mock.patch.object(INPUT.subprocess, "run", return_value=completed), \
                mock.patch.object(INPUT.sys, "argv", ["input_latency_probe.py"]), \
                self.assertRaises(SystemExit) as caught:
            INPUT.main()  # discipline-ok(R5): error path is the tested CLI behavior
        self.assertEqual(caught.exception.code, 1)


class TypingLatencyContracts(SFCase):
    def test_brief_reports_error_and_measurement_sections(self):
        error = io.StringIO()
        with contextlib.redirect_stdout(error):
            TYPING.brief({"error": "no editor"})  # discipline-ok(R5): reporting helper has no public facade
        self.assertIn("未完成", error.getvalue())

        data = {
            "target": "editor", "mode": "off", "trading_clock": False,
            "key_to_paint_ms": {"mean": 1.0, "p95": 1.5, "max": 2.0, "n": 3},
            "field_repaints": 3, "force_top_during_typing": {
                "calls": 2, "per_s": 1.0, "mean_us": 4.0, "max_us": 5.0,
                "occupied_pct_of_wall": 0.2,
            }, "keys_delivered": 3, "keys_typed": 3,
            "text_before_after": ["", "607"], "instrumentation_ok": True,
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            TYPING.brief(data)  # discipline-ok(R5): reporting helper is the tested unit
        text = out.getvalue()
        self.assertIn("打字链路", text)
        self.assertIn("按键→输入框重绘", text)
        self.assertIn("打字期间置顶复核", text)
        self.assertIn("instrumentation_ok=True", text)

    def test_main_forwards_panel_mode_and_json_result(self):
        result = {"target": "target_panel", "mode": "trading", "trading_clock": True,
                  "instrumentation_ok": True}
        completed = types.SimpleNamespace(stdout=json.dumps(result), stderr="", returncode=0)
        out = io.StringIO()
        with mock.patch.object(TYPING.subprocess, "run", return_value=completed) as run, \
                mock.patch.object(TYPING.sys, "argv", ["typing_latency_probe.py", "--target-panel", "--json"]), \
                contextlib.redirect_stdout(out):
            TYPING.main()  # discipline-ok(R5): CLI entrypoint is tested without GUI child
        self.assertEqual(json.loads(out.getvalue()), result)
        command = run.call_args.args[0]
        self.assertIn("--target-panel", command)
        self.assertIn("--child", command)

    def test_main_rejects_empty_child_output(self):
        completed = types.SimpleNamespace(stdout="", stderr="typing failed", returncode=1)
        with mock.patch.object(TYPING.subprocess, "run", return_value=completed), \
                mock.patch.object(TYPING.sys, "argv", ["typing_latency_probe.py"]), \
                self.assertRaises(SystemExit) as caught:
            TYPING.main()  # discipline-ok(R5): CLI error path is the tested behavior
        self.assertEqual(caught.exception.code, 1)


class FakeQuartz:
    kCGWindowListOptionOnScreenOnly = 1
    kCGNullWindowID = 0
    kCGHIDEventTap = 2
    kCGMouseButtonLeft = 0
    kCGEventLeftMouseDown = "down"
    kCGEventLeftMouseDragged = "dragged"
    kCGEventLeftMouseUp = "up"

    def __init__(self, windows):
        self.windows = list(windows)
        self.events = []

    def CGWindowListCopyWindowInfo(self, *_args):
        return self.windows

    def CGEventCreate(self, _):
        return object()

    def CGEventGetLocation(self, _):
        return types.SimpleNamespace(x=12.0, y=18.0)

    def CGEventCreateMouseEvent(self, _a, kind, point, button):
        return (kind, point, button)

    def CGEventPost(self, _tap, event):
        self.events.append(event)


def window_rows(content_x=100.0, glass_x=100.0):
    return [
        {"kCGWindowOwnerName": GLASS.OWNER, "kCGWindowNumber": 11,
         "kCGWindowBounds": {"X": content_x, "Y": 20, "Width": 500, "Height": 200}},
        {"kCGWindowOwnerName": GLASS.OWNER, "kCGWindowNumber": 22,
         "kCGWindowBounds": {"X": glass_x, "Y": 20, "Width": 500, "Height": 200}},
        {"kCGWindowOwnerName": "Other", "kCGWindowNumber": 99,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1, "Height": 1}},
    ]


class GlassFollowContracts(SFCase):
    def test_windows_filters_owner_and_returns_numeric_bounds(self):
        quartz = FakeQuartz(window_rows(101.2, 99.8))
        with mock.patch.dict(sys.modules, {"Quartz": quartz}):
            result = GLASS._windows()  # discipline-ok(R5): native boundary wrapper is the tested unit
        self.assertEqual(result, [(11, 101.2, 20.0, 500.0, 200.0),
                                  (22, 99.8, 20.0, 500.0, 200.0)])

    def test_sample_collects_two_visible_windows_and_serializes_rows(self):
        quartz = FakeQuartz(window_rows())
        clock = iter([0.0] + [0.1] * 50 + [0.7])
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.time, "perf_counter", side_effect=lambda: next(clock)), \
                mock.patch.object(GLASS.time, "sleep"), \
                contextlib.redirect_stdout(out):
            GLASS.sample(0.6, 0.01)  # discipline-ok(R5): sampler is tested with a clock boundary only
        rows = json.loads(out.getvalue())
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0][1][0], 11)
        self.assertEqual(rows[0][2][0], 22)

    def test_drag_returns_two_window_error_before_touching_hid(self):
        quartz = FakeQuartz([])
        with mock.patch.dict(sys.modules, {"Quartz": quartz}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                result = GLASS.drag(10, 0, 2, 1)
        self.assertEqual(result, 2)
        self.assertEqual(quartz.events, [])

    def test_drag_reports_empty_sample_as_invalid(self):
        quartz = FakeQuartz(window_rows())
        child = mock.Mock()
        child.communicate.return_value = ("[]", "")
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.subprocess, "Popen", return_value=child), \
                mock.patch.object(GLASS.time, "sleep"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = GLASS.drag(30, 0, 2, 0)
        self.assertEqual(result, 1)
        self.assertIn("采样为空", out.getvalue())

    @staticmethod
    def _json_from_output(text):
        start = text.find("{\n")
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value

    def test_drag_verdicts_invalid_stuck_and_permanent_desync(self):
        quartz = FakeQuartz(window_rows())
        samples = [[0, [11, 100, 20], [22, 100, 20]],
                   [1, [11, 101, 20], [22, 105, 20]],
                   [2, [11, 102, 20], [22, 110, 20]]]
        child = mock.Mock()
        child.communicate.return_value = (json.dumps(samples), "")
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.subprocess, "Popen", return_value=child), \
                mock.patch.object(GLASS.time, "sleep"), \
                mock.patch.object(GLASS, "_windows", return_value=[(11, 100.0, 20.0, 500.0, 200.0),
                                                                     (22, 100.0, 20.0, 500.0, 200.0)]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = GLASS.drag(100, 0, 1, 0, no_return=True)
        self.assertEqual(result, 0)
        data = self._json_from_output(out.getvalue())
        self.assertEqual(data["moved_px"], 2.0)
        self.assertIn("窗口没被拖走", data["verdict"])

        stuck_samples = [[0, [11, 100, 20], [22, 100, 20]],
                         [1, [11, 140, 20], [22, 150, 20]],
                         [2, [11, 160, 20], [22, 170, 20]]]
        child.communicate.return_value = (json.dumps(stuck_samples), "")
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.subprocess, "Popen", return_value=child), \
                mock.patch.object(GLASS.time, "sleep"), \
                mock.patch.object(GLASS, "_windows", return_value=[(11, 100.0, 20.0, 500.0, 200.0),
                                                                     (22, 100.0, 20.0, 500.0, 200.0)]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = GLASS.drag(60, 0, 1, 0, no_return=True)
        self.assertEqual(result, 0)
        data = self._json_from_output(out.getvalue())
        self.assertIn("松手后背景仍与内容错位", data["verdict"])

    def test_drag_reports_following_verdict_and_returns_window(self):
        quartz = FakeQuartz(window_rows())
        samples = [[0, [11, 100, 20], [22, 100, 20]],
                   [1, [11, 130, 20], [22, 130, 20]],
                   [2, [11, 160, 20], [22, 160, 20]]]
        child = mock.Mock()
        child.communicate.return_value = (json.dumps(samples), "")
        window_list = [(11, 160.0, 20.0, 500.0, 200.0),
                       (22, 160.0, 20.0, 500.0, 200.0)]
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.subprocess, "Popen", return_value=child), \
                mock.patch.object(GLASS.time, "sleep"), \
                mock.patch.object(GLASS, "_windows", return_value=window_list):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = GLASS.drag(60, 0, 1, 0)
        self.assertEqual(result, 0)
        data = self._json_from_output(out.getvalue())
        self.assertIn("跟得上", data["verdict"])
        self.assertGreaterEqual(len(quartz.events), 3)

    def test_main_dispatches_sample_and_drag_modes(self):
        with mock.patch.object(GLASS.sys, "argv", ["glass_follow_probe.py", "--sample"]), \
                mock.patch.object(GLASS, "sample") as sample:
            self.assertEqual(GLASS.main(), 0)
            sample.assert_called_once()

        with mock.patch.object(GLASS.sys, "argv", ["glass_follow_probe.py", "--dx", "12", "--steps", "3"]), \
                mock.patch.object(GLASS, "drag", return_value=7) as drag:
            self.assertEqual(GLASS.main(), 7)
            drag.assert_called_once_with(12.0, 180.0, 3, 20.0, False)


if __name__ == "__main__":
    unittest.main()
