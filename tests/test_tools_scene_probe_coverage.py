"""安全覆盖现场取证工具的纯计算、聚合与 CLI 拒绝路径。

不启动真实应用、不发 HID、不访问摄像头/网络；WindowServer 依赖只通过可观察的
输入快照注入，断言工具自己的算法输出而不是伪造产品函数返回值。
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests._base import SFCase

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FS = _load("fullscreen_state_probe")
GLASS = _load("glass_desync_audit")
COLD = _load("coldstart_bench")


class FullscreenProbeCase(SFCase):
    def test_pair_numbers_reads_latest_startup_run(self):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as fh:
            fh.write("STARTUP v1 run=old\n(main=1 glass=2)\n")
            fh.write("STARTUP v2 run=new\n(main=41 glass=42)\n")
            fh.flush()
            self.assertEqual(FS.pair_numbers(fh.name), (41, 42))

    def test_pair_numbers_rejects_missing_or_incomplete_log(self):
        self.assertIsNone(FS.pair_numbers("/definitely/missing/debug.log"))
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as fh:
            fh.write("STARTUP v1 run=abc\n")
            fh.flush()
            self.assertIsNone(FS.pair_numbers(fh.name))

    def test_guess_pair_filters_owner_and_uses_window_number_order(self):
        snap = [(8, "Other", 0, 0, 1, 1, 0),
                (45, "Skyrocket", 0, 0, 300, 200, 1),
                (41, "Skyrocket", 0, 0, 300, 200, 2)]
        self.assertEqual(FS.guess_pair(snap, "Skyrocket"), (41, 45))
        self.assertIsNone(FS.guess_pair(snap, "Absent"))

    def test_runs_merges_true_intervals_and_flushes_final_interval(self):
        rows = [{"t": 0, "phase": "a", "on": True},
                {"t": 100, "phase": "a", "on": True},
                {"t": 250, "phase": "a", "on": False},
                {"t": 400, "phase": "b", "on": True},
                {"t": 900, "phase": "b", "on": True}]
        self.assertEqual(FS._runs(rows, lambda r: r["on"]), [  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
            {"from_ms": 0, "to_ms": 250, "dur_s": 0.25, "phase": "a"},
            {"from_ms": 400, "to_ms": 900, "dur_s": 0.5, "phase": "b"},
        ])

    def test_big_moves_resets_across_missing_samples(self):
        rows = [{"t": 0, "phase": "p", "xy": (0, 0)},
                {"t": 1, "phase": "p", "xy": (3, 4)},
                {"t": 2, "phase": "p"},
                {"t": 3, "phase": "p", "xy": (100, 100)},
                {"t": 4, "phase": "p", "xy": (109, 90)}]
        self.assertEqual(FS.big_moves(rows, "xy", min_px=8), [
            {"t": 4, "phase": "p", "d_px": 10, "from": [100, 100], "to": [109, 90]}
        ])

    def test_settled_positions_requires_duration_and_rounds_position(self):
        rows = [{"t": 0, "ws_main": (10.2, 20.4, 300, 200)},
                {"t": 500, "ws_main": (10.3, 20.2, 300, 200)},
                {"t": 600, "ws_main": (20, 30, 300, 200)},
                {"t": 1100, "ws_main": (20, 30, 300, 200)}]
        got = FS.settled_positions(rows)
        self.assertEqual(got[0]["at"], (10, 20, 300, 200))
        self.assertEqual(got[1]["at"], (20, 30, 300, 200))

    def test_analyze_reports_missing_pair_moves_phases_and_lag(self):
        rows = [
            {"t": 0, "phase": "before", "ws_main": (0, 0, 100, 80),
             "ws_glass": (0, 0, 100, 80), "main_on": True, "glass_on": True,
             "glass_on_top": False, "qt": (0, 0, 100, 80)},
            {"t": 100, "phase": "drag", "ws_main": (25, 0, 100, 80),
             "ws_glass": None, "main_on": True, "glass_on": False,
             "glass_on_top": False, "qt": (0, 0, 100, 80)},
            {"t": 600, "phase": "after", "ws_main": (25, 0, 100, 80),
             "ws_glass": (25, 0, 100, 80), "main_on": True, "glass_on": True,
             "glass_on_top": True, "qt": (25, 0, 100, 80), "exp": True},
        ]
        got = FS.analyze(rows)
        self.assertEqual(got["samples"], 3)
        self.assertEqual(got["rows_missing_pair"], 1)
        self.assertEqual(got["phases"], ["after", "before", "drag"])
        self.assertEqual(got["qt_moves"][0]["d_px"], 25.0)
        self.assertEqual(got["lag_before_end"]["lag_px"], 25.0)

    def test_jump_target_is_pre_drag_identifies_return_to_old_origin(self):
        rows = [{"t": 0, "phase": "before", "ws_main": (10, 20, 1, 1)},
                {"t": 100, "phase": "drag", "ws_main": (80, 90, 1, 1)},
                {"t": 300, "phase": "after", "ws_main": (10, 20, 1, 1)}]
        got = FS.jump_target_is_pre_drag(rows, 50, 200)
        self.assertEqual(got["pre_drag_xy"], [10, 20])
        self.assertEqual(got["n_back"], 1)

    def test_sampler_tick_records_windowserver_order_and_visibility(self):
        sampler = FS.Sampler(41, 42, interval=0.01)
        sampler.t0 = 0.0
        with mock.patch.object(FS.time, "perf_counter", return_value=0.25), \
                mock.patch.object(FS, "ws_snapshot", return_value=[
                    (41, "Skyrocket", 1, 2, 300, 200, 4),
                    (42, "Skyrocket", 1, 2, 300, 200, 2),
                ]):
            sampler.tick()
        self.assertTrue(sampler.rows[0]["glass_on_top"])
        self.assertEqual(sampler.rows[0]["ws_main"], (1, 2, 300, 200))

    def test_sampler_stop_without_start_is_safe(self):
        sampler = FS.Sampler(1, 2)
        sampler.stop()
        self.assertIsNone(sampler._thread)  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface

    def test_active_space_id_returns_none_when_coregraphics_load_fails(self):
        with mock.patch("ctypes.cdll.LoadLibrary", side_effect=OSError("no framework")):
            FS._SPACE.clear()  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
            self.assertIsNone(FS.active_space_id())

    def test_chrome_fullscreen_set_accepts_current_state_without_clicking(self):
        say = mock.Mock()
        with mock.patch.object(FS, "active_space_id", return_value=7), \
                mock.patch.object(FS, "chrome_activate") as activate, \
                mock.patch.object(FS, "_fs_click") as click:
            self.assertTrue(FS.chrome_fullscreen_set(False, say=say, desktop_space=7))
        activate.assert_not_called()
        click.assert_not_called()

    def test_shot_builds_region_command_and_returns_temp_path(self):
        with mock.patch.object(FS.subprocess, "run") as run:
            path = FS.shot("sample", (1, 2, 30, 40))
        self.assertTrue(path.endswith("sample.png"))
        self.assertEqual(run.call_args.args[0][0:3], ["/usr/sbin/screencapture", "-x", "-R1,2,30,40"])

        with mock.patch.object(FS.argparse.ArgumentParser, "parse_args",
                               side_effect=lambda _argv: types.SimpleNamespace(
                                   jump=False, occlusion=False, cgs=False, record=0.0,
                                   external=False, inprocess=False, owner="实时股价",
                                   dx=300.0, dy=160.0, steps=28, hold_ms=20.0,
                                   settle=3.0, no_fs=False, dump=False)):
            self.assertEqual(FS.main([]), 2)


class GlassAuditCase(SFCase):
    def test_ws_state_extracts_only_requested_windows_and_order(self):
        class Info:
            def __init__(self, number, bounds):
                self.number, self.bounds = number, bounds

            def get(self, key, default=None):
                if "Bounds" in str(key) or key == "bounds":
                    return self.bounds
                return self.number

        quartz = types.SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGNullWindowID=0,
            kCGWindowNumber="num",
            kCGWindowBounds="bounds",
            CGWindowListCopyWindowInfo=lambda *_: [
                Info(41, {"X": 10, "Y": 20, "Width": 300, "Height": 200}),
                Info(42, {"X": 12, "Y": 20, "Width": 300, "Height": 200}),
            ])
        with mock.patch.dict(sys.modules, {"Quartz": quartz}, clear=True):
            bounds, order = GLASS.ws_state(41, 42)
        self.assertEqual(bounds[41], (10.0, 20.0, 300.0, 200.0))
        self.assertEqual(order, {41: 0, 42: 1})

    def test_tick_records_offscreen_window_as_missing(self):
        sampler = GLASS.Sampler.__new__(GLASS.Sampler)
        sampler.win = types.SimpleNamespace(_top_state_ok=lambda *_: True,
                                            _glass_window=types.SimpleNamespace(),
                                            _last_z_order_check=1.0)
        sampler._nsw = types.SimpleNamespace(frame=lambda: types.SimpleNamespace(origin=types.SimpleNamespace(x=0, y=0)))  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        sampler._gw = types.SimpleNamespace(frame=lambda: types.SimpleNamespace(origin=types.SimpleNamespace(x=0, y=0)))  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        sampler.main_num, sampler.glass_num, sampler.rows, sampler.t0 = 41, 42, [], 0.0
        with mock.patch.object(GLASS, "ws_state", return_value=({41: None, 42: None}, {})), \
                mock.patch.object(GLASS.time, "perf_counter", return_value=0.1):
            sampler.tick()
        self.assertTrue(sampler.rows[0]["offscreen"])

        self.assertTrue(GLASS._owner_matches("Skyrocket", "rock"))  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        self.assertFalse(GLASS._owner_matches("Skyrocket", ""))  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        self.assertFalse(GLASS._owner_matches(None, "Sky"))  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface

    def test_main_watch_delegates_safe_observer_without_building_window(self):
        with mock.patch.object(GLASS, "watch", return_value=7) as watch:
            self.assertEqual(GLASS.main(["--watch", "2", "--owner", "Skyrocket"]), 7)
        watch.assert_called_once_with(2.0, "Skyrocket")

    def test_main_json_mode_can_parse_without_touching_app_path(self):
        with mock.patch.object(GLASS, "watch", return_value=0):
            self.assertEqual(GLASS.main(["--watch", "1", "--json"]), 0)

    def test_watch_report_rejects_short_samples_and_classifies_motion_verdicts(self):
        code, report = GLASS.watch_report([])
        self.assertEqual(code, 1)
        self.assertEqual(report["frames"], 0)

        stable = [(0.0, 41.0, 10.0, 20.0, 42.0, 10.0, 20.0)] * 6
        code, report = GLASS.watch_report(stable)
        self.assertEqual(code, 0)
        self.assertIn("没真的拖动", report["verdict"])

        stuck = [(0.0, 41.0, 10.0, 20.0, 42.0, 10.0, 20.0),
                 (8.0, 41.0, 40.0, 20.0, 42.0, 10.0, 20.0)] * 70
        code, report = GLASS.watch_report(stuck)
        self.assertEqual(code, 0)
        self.assertFalse(report["self_healed"])
        self.assertIn("永久脱节", report["verdict"])

    def test_watch_reports_insufficient_pairs_without_claiming_a_desync_verdict(self):
        quartz = types.SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=lambda *_: [],
        )
        clock = iter([0.0, 1.0])
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                mock.patch.object(GLASS.time, "perf_counter", side_effect=lambda: next(clock)), \
                mock.patch.object(GLASS.time, "sleep"), \
                contextlib.redirect_stdout(output):
            self.assertEqual(GLASS.watch(0.5, "Skyrocket", gap_s=0.0), 1)
        self.assertIn("只采到 0 帧", output.getvalue())

    def test_watch_distinguishes_no_drag_self_heal_and_permanent_desync(self):
        def run_watch(frames):
            quartz = types.SimpleNamespace(
                kCGWindowListOptionOnScreenOnly=1,
                kCGNullWindowID=0,
                CGWindowListCopyWindowInfo=lambda *_: next(frames))
            tick = [0.0]

            def clock():
                tick[0] += 0.01
                return tick[0]

            out = io.StringIO()
            with mock.patch.dict(sys.modules, {"Quartz": quartz}), \
                    mock.patch.object(GLASS.time, "perf_counter", side_effect=clock), \
                    mock.patch.object(GLASS.time, "sleep"), \
                    contextlib.redirect_stdout(out):
                code = GLASS.watch(0.20, "Skyrocket", gap_s=0.0)
            text = out.getvalue()
            report, _ = json.JSONDecoder().raw_decode(text[text.find("{"):])
            return code, report

        def pair(content_x, glass_x):
            return [
                {"kCGWindowOwnerName": "Skyrocket", "kCGWindowNumber": 41,
                 "kCGWindowBounds": {"X": content_x, "Y": 20, "Width": 300, "Height": 200}},
                {"kCGWindowOwnerName": "Skyrocket", "kCGWindowNumber": 42,
                 "kCGWindowBounds": {"X": glass_x, "Y": 20, "Width": 300, "Height": 200}},
            ]

        no_drag = iter([pair(10, 10)] * 40)
        code, report = run_watch(no_drag)
        self.assertEqual(code, 0)
        self.assertIn("没真的拖动", report["verdict"])

        healed = iter([pair(10, 10), pair(40, 40), pair(40, 40)] * 20)
        code, report = run_watch(healed)
        self.assertEqual(code, 0)
        self.assertTrue(report["self_healed"])
        self.assertIn("已对齐", report["verdict"])

        stuck = iter([pair(10, 10), pair(40, 10), pair(40, 10)] * 20)
        code, report = run_watch(stuck)
        self.assertEqual(code, 0)
        self.assertFalse(report["self_healed"])
        self.assertIn("永久脱节", report["verdict"])


class ColdstartBenchCase(SFCase):
    def test_dedup_preserves_order_and_normalizes_tuples(self):
        self.assertEqual(COLD._dedup([(1, 2), (1, 2), [3, 4], [3, 4], (5, 6)]),  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
                         [[1, 2], [1, 2], [3, 4], [5, 6]])

    def test_ink_ratio_handles_empty_image(self):
        image = mock.Mock()
        image.convertToFormat.return_value = types.SimpleNamespace(width=lambda: 0, height=lambda: 0)
        self.assertEqual(COLD._ink_ratio(image), 0.0)  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface

    def test_fmt_table_reports_numeric_rows(self):
        COLD.RUNS[:] = [{"wall": 3.0}, {"wall": 5.0}]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            COLD._fmt_table("timings", [("wall", "wall time")])  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        self.assertIn("timings", out.getvalue())
        self.assertIn("3.0", out.getvalue())

        self.assertEqual(COLD._stat([]), {})  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
        self.assertEqual(COLD._stat([1, 2, 3, 10]),  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
                         {"min": 1, "mean": 4.0, "p95": 10, "max": 10})

    def test_compare_reads_two_reports_and_prints_real_deltas(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = pathlib.Path(tmp) / "a.json"
            b = pathlib.Path(tmp) / "b.json"
            payload = lambda label, value, odd: {
                "label": label,
                "runs": [{"wall": value, "t_import": value / 2,
                           "odd_sizes": odd, "sizes_show": [[100, 100], [101, 100]] if odd else [[100, 100]],
                           "first_ink": 0.2}],
            }
            a.write_text(json.dumps(payload("before", 10, [])), encoding="utf-8")
            b.write_text(json.dumps(payload("after", 14, [[9, 9]])), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(COLD._compare(str(a), str(b)), 0)  # discipline-ok(R5): probe algorithm or owned sampler state has no public inspection interface
            text = out.getvalue()
            self.assertIn("before / after", text)
            self.assertIn("+4.0", text)
            self.assertIn("before 0/1  →  after 1/1", text)

    def test_main_refuses_to_run_when_project_venv_is_missing(self):
        with mock.patch.object(COLD, "PY", "/definitely/missing/python"), \
                mock.patch.object(sys, "argv", ["coldstart_bench.py"]):
            self.assertEqual(COLD.main(), 2)

    def test_main_compare_path_is_selected_before_venv_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = pathlib.Path(tmp) / "a.json"
            b = pathlib.Path(tmp) / "b.json"
            report = {"label": "x", "runs": []}
            a.write_text(json.dumps(report), encoding="utf-8")
            b.write_text(json.dumps(report), encoding="utf-8")
            with mock.patch.object(COLD, "PY", "/definitely/missing/python"), \
                    mock.patch.object(sys, "argv", ["coldstart_bench.py", "--compare", str(a), str(b)]):
                self.assertEqual(COLD.main(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
