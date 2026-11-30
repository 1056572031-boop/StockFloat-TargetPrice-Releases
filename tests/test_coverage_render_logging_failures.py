"""Real diagnostic files and offscreen pixels for failure evidence paths."""
from __future__ import annotations

import datetime
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QImage, QPainter

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from _base import SFCase
except ImportError:  # pragma: no cover
    from tests._base import SFCase

import sf_logging as logs
import sf_ui_render as render
import sf_diag
import sf_privacy

draw_stale = render.RenderMixin._draw_chart_stale  # discipline-ok(R5): stale-data rendering entry
draw_dot = render.RenderMixin._draw_chart_dot  # discipline-ok(R5): live/stale visual contract
draw_chart = render.RenderMixin._draw_chart  # discipline-ok(R5): minimum-height and empty-data branches
IMAGE_WIDTH, IMAGE_HEIGHT = 184, 100
FIXED_TIME = 1000.0


class Clock:
    instant = datetime.datetime(2030, 1, 8, 10)

    @staticmethod
    def now():
        return Clock.instant


class LoggingFailureEvidence(SFCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.track_patch(mock.patch.object(logs, "LOG_PATH", str(self.root / "debug.log")))
        for name, value in (("_LOG_MUTED", False), ("_LAST_FAILURES", {}),
                            ("_INTERNAL_FAULTS", {}), ("_THROTTLE_STATE", {}),
                            ("_last_failures_written_at", 0.0)):
            self.track_patch(mock.patch.object(logs, name, value))
        self.track_patch(mock.patch.object(logs, "_maybe_rotate_log"))
        self.track_patch(mock.patch.object(logs, "_nslog_line"))
        self.track_patch(mock.patch.object(logs, "datetime", types.SimpleNamespace(datetime=Clock)))
        self.track_patch(mock.patch.object(logs.time, "time", return_value=FIXED_TIME))
        Clock.instant = datetime.datetime(2030, 1, 8, 10)

    def test_summary_write_failure_does_not_lose_main_exception_log(self):
        blocked = self.root / "blocked"
        blocked.write_bytes(b"not a directory")
        with mock.patch.object(logs, "last_failures_path", return_value=str(blocked / "last.json")):
            logs.log_swallow("camera.start", RuntimeError("native failure"))
        self.assertEqual(logs.internal_faults()["write_last_failures"], 1)
        text = (self.root / "debug.log").read_text(encoding="utf-8")
        self.assertIn("SWALLOWED camera.start", text)
        self.assertIn("native failure", text)

    def test_summary_record_failure_is_counted_without_recursive_logging(self):
        with mock.patch.object(logs, "_record_swallow", side_effect=RuntimeError("summary unavailable")):
            logs.log_swallow("glass.follow", RuntimeError("timer failure"))
        self.assertEqual(logs.internal_faults()["record_swallow"], 1)
        self.assertIn("glass.follow", (self.root / "debug.log").read_text(encoding="utf-8"))

    def test_summary_keeps_newest_sites_and_truncates_exception_text(self):
        with mock.patch.object(logs, "LAST_FAILURES_MAX_KEYS", 2):
            for name in ("old", "middle", "new"):
                Clock.instant += datetime.timedelta(seconds=1)
                logs.log_swallow(name, RuntimeError("x" * 400))
        path = pathlib.Path(logs.last_failures_path())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(data["failures"]), {"middle", "new"})
        self.assertTrue(all(len(item["exc"]) <= 200 for item in data["failures"].values()))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_system_log_failure_does_not_erase_file_evidence(self):
        with mock.patch.object(logs, "_nslog_line", side_effect=RuntimeError("NSLog unavailable")):
            logs.log_line("exit cleanup failure", "WARNING")
        self.assertIn("exit cleanup failure", (self.root / "debug.log").read_text(encoding="utf-8"))


class RecordingPainter(QPainter):
    def __init__(self, image):
        super().__init__(image)
        self.labels = []
        self.ellipses = []

    def drawText(self, *args):
        self.labels.append(args[-1])
        return super().drawText(*args)

    def drawEllipse(self, *args):
        self.ellipses.append(args)
        return super().drawEllipse(*args)


class RenderFailureEvidence(SFCase):
    @classmethod
    def setUpClass(cls):
        cls.app = cls.ensure_qapp()
        render.load_bundled_fonts()

    def setUp(self):
        super().setUp()
        self.swallowed = mock.Mock()
        self.track_patch(mock.patch.object(render, "log_swallow", self.swallowed))
        self.track_patch(mock.patch.object(render, "_PAINT_DIAG", render.paint_diagnostics()))

    @staticmethod
    def font(family, size, *args):
        font = QFont(family)
        font.setPointSizeF(size)
        return font

    def image(self):
        image = QImage(IMAGE_WIDTH, IMAGE_HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        return image

    def test_baseline_geometry_error_records_degradation_without_covering_chart(self):
        target = types.SimpleNamespace(
            _font=self.font, _chart_y=mock.Mock(side_effect=RuntimeError("bad baseline geometry")))
        image = self.image()
        painter = RecordingPainter(image)
        pen = QColor(17, 34, 51)
        painter.setPen(pen)
        before = render.paint_diagnostics()
        try:
            draw_stale(target, painter, QRectF(10, 10, 164, 80), {"pre_close": 12})
            self.assertEqual(painter.labels, [])
            self.assertEqual(painter.pen().color(), pen, "degraded paint must restore caller state")
        finally:
            painter.end()
        after = render.paint_diagnostics()
        self.assertEqual(after["stale_hint_line_missing"], before["stale_hint_line_missing"] + 1)
        self.assertIsNone(after["stale_hint_last_gap_px"])
        self.assertIn("line_y", self.swallowed.call_args.args[0])
        self.assertTrue(all(image.pixelColor(x, y).alpha() == 0
                            for y in range(IMAGE_HEIGHT) for x in range(IMAGE_WIDTH)))

    def test_collapsed_chart_is_completely_blank_and_never_reads_metrics(self):
        target = types.SimpleNamespace(minute_points=[("0930", 12)],
                                       _chart_metrics=mock.Mock(side_effect=AssertionError("not drawable")))
        image = self.image()
        painter = RecordingPainter(image)
        try:
            draw_chart(target, painter, QRectF(10, 10, 164, 1))
            self.assertEqual(painter.labels, [])
        finally:
            painter.end()
        self.assertTrue(all(image.pixelColor(x, y).alpha() == 0
                            for y in range(IMAGE_HEIGHT) for x in range(IMAGE_WIDTH)))
        vars(target)["_chart_metrics"].assert_not_called()

    def test_no_points_and_unknown_market_status_show_loading_not_a_blank_chart(self):
        target = types.SimpleNamespace(minute_points=[], _font=self.font, _market_status=lambda: None)
        image = self.image()
        painter = RecordingPainter(image)
        try:
            draw_chart(target, painter, QRectF(10, 10, 164, 80))
            self.assertIn("加载中...", painter.labels)
        finally:
            painter.end()
        self.assertTrue(any(image.pixelColor(x, y).alpha() > 0
                            for y in range(IMAGE_HEIGHT) for x in range(IMAGE_WIDTH)))

    def dot_pixels(self, stale, instant):
        image = self.image()
        painter = RecordingPainter(image)
        target = types.SimpleNamespace(minute_points=[("0930", 12)], _minute_stale=stale,
                                       _chart_x=lambda rect, metrics, index: rect.center().x(),
                                       _chart_y=lambda rect, metrics, price: rect.center().y())
        with mock.patch.object(render.time, "monotonic", return_value=instant):
            try:
                draw_dot(target, painter, QRectF(10, 10, 164, 80), {"n": 1, "color": QColor("red")})
            finally:
                painter.end()
        return image.constBits().asstring(image.sizeInBytes())

    def _dot_center_y(self, target, rect, metrics):
        image = self.image()
        painter = RecordingPainter(image)
        try:
            draw_dot(target, painter, rect, metrics)
        finally:
            painter.end()
        return painter.ellipses[-1][0].y()

    def test_live_dot_follows_current_quote_when_minute_tail_is_stale(self):
        """红点应跟随当前行情，而不是停在滞后的分时末点。"""
        rect = QRectF(10, 10, 164, 80)
        metrics = {"n": 2, "color": QColor("red")}
        target = types.SimpleNamespace(
            minute_points=[("0930", 12), ("0931", 12)],
            quote={"price": "15.0"},
            _price_is_fallback=False,
            _minute_stale=False,
            _chart_x=lambda rect_, metrics_, index: rect_.right(),
            _chart_y=lambda rect_, metrics_, price: rect_.bottom() - float(price),
        )
        self.assertAlmostEqual(self._dot_center_y(target, rect, metrics), rect.bottom() - 15.0)

    def test_live_dot_reads_property_backed_quote(self):
        class PropertyQuoteHost:
            minute_points = [("0930", 12), ("0931", 12)]
            _price_is_fallback = False
            _minute_stale = False

            @property
            def quote(self):
                return {"price": "15.0"}

            def _chart_x(self, rect, metrics, index):
                return rect.right()

            def _chart_y(self, rect, metrics, price):
                return rect.bottom() - float(price)

        rect = QRectF(10, 10, 164, 80)
        self.assertAlmostEqual(
            self._dot_center_y(PropertyQuoteHost(), rect, {"n": 2, "color": QColor("red")}),
            rect.bottom() - 15.0,
        )

    def test_cached_quote_does_not_move_live_dot(self):
        """首屏缓存价不是真实当前价，红点必须回退到分时末点。"""
        rect = QRectF(10, 10, 164, 80)
        target = types.SimpleNamespace(
            minute_points=[("0930", 12), ("0931", 12)],
            quote={"price": "15.0"},
            _price_is_fallback=True,
            _minute_stale=False,
            _chart_x=lambda rect_, metrics_, index: rect_.right(),
            _chart_y=lambda rect_, metrics_, price: rect_.bottom() - float(price),
        )
        self.assertAlmostEqual(
            self._dot_center_y(target, rect, {"n": 2, "color": QColor("red")}),
            rect.bottom() - 12.0,
        )

    def test_invalid_current_quote_falls_back_to_minute_tail(self):
        """非法当前价不能把红点变成错误坐标，必须回退到分时末点。"""
        rect = QRectF(10, 10, 164, 80)
        for price in ("", "nan", "inf", "0", "-1"):
            target = types.SimpleNamespace(
                minute_points=[("0930", 12), ("0931", 12)],
                quote={"price": price},
                _price_is_fallback=False,
                _minute_stale=False,
                _chart_x=lambda rect_, metrics_, index: rect_.right(),
                _chart_y=lambda rect_, metrics_, value: rect_.bottom() - float(value),
            )
            with self.subTest(price=price):
                self.assertAlmostEqual(
                    self._dot_center_y(target, rect, {"n": 2, "color": QColor("red")}),
                    rect.bottom() - 12.0,
                )

    def test_stale_dot_is_frozen_while_live_dot_breathes(self):
        period = render.CHART_DOT_BREATH_PERIOD
        first, second = period * 10, period * 10.5
        self.assertEqual(self.dot_pixels(True, first), self.dot_pixels(True, second))
        self.assertNotEqual(self.dot_pixels(False, first), self.dot_pixels(False, second))


class PrivacyAndDiagnosticFailureEvidence(SFCase):
    """直接观察脱敏与诊断失败边界，避免坏数据被当成正常状态外发。"""

    def test_secret_query_names_decode_repeatedly_and_keep_plain_names_public(self):
        for name in ("key", "KEY", "token", "api_key", "%6bey", "%256bey"):
            with self.subTest(name=name):
                self.assertTrue(sf_privacy.secret_query_name(name))
        for name in ("price", "headline", "plain_value"):
            with self.subTest(name=name):
                self.assertFalse(sf_privacy.secret_query_name(name))

    def test_encode_preserves_scalar_types_and_marks_non_finite_numbers(self):
        truncated = []
        self.assertEqual(sf_diag.encode(True, (), 0, truncated, "probe.bool"), (True, True))
        self.assertEqual(sf_diag.encode(7, (), 0, truncated, "probe.int"), (True, 7))
        self.assertEqual(sf_diag.encode(1.25, (), 0, truncated, "probe.float"), (True, 1.25))
        ok, value = sf_diag.encode(float("nan"), (), 0, truncated, "probe.nan")
        self.assertTrue(ok)
        self.assertIsNone(value)
        self.assertIn("probe.nan", truncated[0])

    def test_encode_decodes_bytes_and_rejects_runtime_objects(self):
        truncated = []
        ok, text = sf_diag.encode(b"bad\\xff-data", (), 0, truncated, "probe.bytes")
        self.assertTrue(ok)
        self.assertIn("bad", text)
        ok, value = sf_diag.encode(object(), (), 0, truncated, "probe.object")
        self.assertFalse(ok)
        self.assertIsNone(value)

    def test_encode_marks_depth_limit_and_drops_non_data_list_members(self):
        truncated = []
        ok, value = sf_diag.encode({"deep": {"value": 1}}, (), sf_diag.MAX_DEPTH,
                                   truncated, "probe.dict")
        self.assertTrue(ok)
        self.assertIsNone(value)
        self.assertIn("probe.dict", truncated[0])
        ok, values = sf_diag.encode([1, object(), None], (), 0, truncated, "probe.list")
        self.assertTrue(ok)
        self.assertEqual(values, [1, None])
        self.assertTrue(any("probe.list" in item for item in truncated))

    def test_scrubbed_dictionary_keys_remain_distinct_and_secrets_are_counted(self):
        ok, value = sf_diag.encode(
            {"/Users/alice/cache": 1, "/Users/bob/cache": 2, "api_token": "hidden"},
            (), 0, [], "probe.mapping")
        self.assertTrue(ok)
        self.assertEqual(value["_secret_keys_dropped"], 1)
        self.assertEqual(sorted(v for k, v in value.items() if not k.startswith("_")), [1, 2])
        self.assertEqual(len(value), 3)
        self.assertNotIn("alice", str(value))
        self.assertNotIn("bob", str(value))
        self.assertNotIn("hidden", str(value))

    def test_encode_limits_sequences_and_records_the_original_size(self):
        truncated = []
        ok, values = sf_diag.encode(tuple(range(sf_diag.MAX_ITEMS + 1)), (), 0,
                                    truncated, "probe.sequence")
        self.assertTrue(ok)
        self.assertEqual(len(values), sf_diag.MAX_ITEMS)
        self.assertTrue(any("probe.sequence" in item for item in truncated))

    def test_collect_reports_module_failure_and_scrubs_issue_text(self):
        with mock.patch.dict(sys.modules, {"sf_probe_failure": types.ModuleType("sf_probe_failure")}), \
                mock.patch.object(sf_diag, "_module_names", return_value=["sf_probe_failure"]), \
                mock.patch.object(sf_diag, "collect_module",
                                   side_effect=RuntimeError("cannot read /Users/fake token=secret")), \
                mock.patch.object(sf_diag, "identity_needles", return_value=()):
            body = sf_diag.collect(None)
        self.assertTrue(any("module sf_probe_failure" in item for item in body["issues"]))
        issue_text = " ".join(body["issues"])
        self.assertNotIn("/Users/fake", issue_text)
        self.assertNotIn("secret", issue_text)

    def test_collect_truncates_issue_ledger_with_an_overflow_marker(self):
        module_names = ["sf_probe_failure_%d" % index for index in range(sf_diag.MAX_ISSUES + 2)]
        with mock.patch.dict(sys.modules, {name: types.ModuleType(name) for name in module_names}), \
                mock.patch.object(sf_diag, "_module_names", return_value=module_names), \
                mock.patch.object(sf_diag, "collect_module",
                                   side_effect=RuntimeError("synthetic module failure")), \
                mock.patch.object(sf_diag, "identity_needles", return_value=()):
            body = sf_diag.collect(None)
        self.assertEqual(len(body["issues"]), sf_diag.MAX_ISSUES + 1)
        self.assertIn("未点名", body["issues"][-1],
                      "超过上限也必须留下还有多少失败未展示的证据")

    def test_collect_truncates_truncated_ledger_with_an_overflow_marker(self):
        module = types.ModuleType("sf_diag_overflow")
        vars(module)["_last_error"] = "x" * (sf_diag.MAX_STR_LEN + 20)
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__, None)
        names = [module.__name__] * (sf_diag.MAX_ISSUES + 2)
        with mock.patch.object(sf_diag, "_module_names", return_value=names), \
                mock.patch.object(sf_diag, "identity_needles", return_value=()):
            body = sf_diag.collect(None)
        self.assertEqual(len(body["truncated"]), sf_diag.MAX_ISSUES + 1)
        self.assertIn("截断留痕未展开", body["truncated"][-1])


class LoggingNonNativeFailureEvidence(SFCase):
    """日志文件、启动锚点与系统日志不可用时仍须留下可观察结果。"""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.track_patch(mock.patch.object(logs, "LOG_PATH", str(self.root / "debug.log")))
        self.track_patch(mock.patch.object(logs, "_LOG_MUTED", False))
        self.track_patch(mock.patch.object(logs, "_INTERNAL_FAULTS", {}))
        self.track_patch(mock.patch.object(logs, "_LAST_FAILURES", {}))
        self.track_patch(mock.patch.object(logs, "_FEATURES", {"targets": True}))

    def test_file_write_failure_is_counted_without_raising(self):
        with mock.patch.object(logs.os, "makedirs", side_effect=OSError("read-only")):
            logs.log_line("synthetic disk failure")
        self.assertEqual(logs.internal_faults().get("file_write"), 1)
        self.assertFalse((self.root / "debug.log").exists())

    def test_muted_last_failure_write_does_not_create_an_artifact(self):
        logs.set_log_muted(True)
        self.addCleanup(logs.set_log_muted, False)
        logs._write_last_failures({"synthetic": {"n": 1}}, str(self.root / "last.json"))  # discipline-ok(R5): verify private disk sink honors public mute switch
        self.assertFalse((self.root / "last.json").exists())

    def test_feature_snapshot_failure_returns_a_safe_empty_snapshot(self):
        with mock.patch.object(logs, "_FEATURES", None):
            self.assertEqual(logs.feature_snapshot(), {})

    def test_startup_banner_failure_is_reported_and_does_not_escape(self):
        with mock.patch.object(logs, "log_line", side_effect=RuntimeError("synthetic startup failure")):
            self.assertFalse(logs.log_startup_banner("synthetic"))
        self.assertEqual(logs.internal_faults().get("startup_banner"), 1)

    def test_flush_last_failures_reports_empty_and_then_persists_a_snapshot(self):
        self.assertFalse(logs.flush_last_failures_now())
        logs._LAST_FAILURES["synthetic.site"] = {"n": 2, "at": "2030-01-08T10:00:00", "exc": "bad"}  # discipline-ok(R5): isolated ledger has no public insertion API
        with mock.patch.object(logs, "_write_last_failures") as writer:
            self.assertTrue(logs.flush_last_failures_now())
        writer.assert_called_once()
        self.assertEqual(writer.call_args.args[0]["synthetic.site"]["n"], 2)

    def test_log_line_scrubs_synthetic_credentials_before_file_write(self):
        logs.log_line("failure token=do-not-export https://u:p@example.invalid/x", "ERROR")
        text = (self.root / "debug.log").read_text(encoding="utf-8")
        self.assertNotIn("do-not-export", text)
        self.assertNotIn("u:p@", text)
        self.assertIn("ERROR", text)


if __name__ == "__main__":
    unittest.main()
