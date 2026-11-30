"""Exit resource convergence and target-calendar branches on explicit hosts.

No FloatWindow is allocated. Real event-blocked workers prove shutdown wakes
and joins its threads; errors in individual cleanup steps must not abort later
cleanup, persistence or release of the glass surface.
"""
from __future__ import annotations

import datetime
import pathlib
import plistlib
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from _base import SFCase
except ImportError:  # pragma: no cover
    from tests._base import SFCase

import stock_float_window as window
from stock_float_window import FloatWindow as FloatWindowUnderTest

shutdown = FloatWindowUnderTest._shutdown_threads  # discipline-ok(R5): unified exit lifecycle entry
persist_exit = FloatWindowUnderTest._persist_on_exit  # discipline-ok(R5): exit persistence boundary
arm_clear = FloatWindowUnderTest._arm_clear_timer  # discipline-ok(R5): calendar-driven timer entry
sync_panel = FloatWindowUnderTest._sync_target_panel  # discipline-ok(R5): visible target state synchronization
WINDOW_X, WINDOW_Y, WINDOW_HEIGHT = 100, 200, 224
MIN_TIMER_MS = 1
BJ = datetime.timezone(datetime.timedelta(hours=8))
nap = FloatWindowUnderTest._nap  # discipline-ok(R5): quote-loop sleep fallback boundary
prefetch = FloatWindowUnderTest._prefetch_calendar  # discipline-ok(R5): startup calendar orchestration
adopt = FloatWindowUnderTest._adopt_targets_for  # discipline-ok(R5): stock-switch target adoption
minimize = window.FloatWindow.minimize_to_dock
flash_tick = FloatWindowUnderTest._flash_tick  # discipline-ok(R5): animation timer delivery boundary
running_bundle_id = window._running_bundle_id  # discipline-ok(R5): installed identity read boundary


def host(**state):
    return types.SimpleNamespace(**state)


class DestroyedEditor:
    @property
    def _wake(self):
        raise RuntimeError("editor C++ object deleted")


class ShutdownFailures(SFCase):
    def setUp(self):
        super().setUp()
        self.pool = mock.Mock()
        self.track_patch(mock.patch.object(window, "_NET_POOL", self.pool))
        self.disconnect = mock.Mock()
        self.app = host(applicationStateChanged=host(disconnect=self.disconnect))
        self.track_patch(mock.patch.object(window.QApplication, "instance", return_value=self.app))

    def target(self, **changes):
        state = dict(running=True, _threads_stopped=False,
                     _check_updates_after_resume=lambda: None,
                     _update_retry_timer=host(stop=mock.Mock()),
                     _update_periodic_timer=host(stop=mock.Mock()),
                     _update_cancel=threading.Event(), _wake=threading.Event(),
                     _resched=threading.Event(), _editor=None,
                     _quote_thread=None, _minute_thread=None)
        state.update(changes)
        return host(**state)

    def test_real_event_blocked_workers_wake_and_join_before_shutdown_returns(self):
        target = self.target()
        observed = []
        started = [threading.Event(), threading.Event()]
        workers = []
        for index, name in enumerate(("_wake", "_resched")):
            event = vars(target)[name]

            def work(event=event, ready=started[index]):
                ready.set()
                event.wait()
                observed.append(target.running)

            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            workers.append(worker)
        try:
            self.assertTrue(all(event.wait(2) for event in started))
            vars(target).update(_quote_thread=workers[0], _minute_thread=workers[1])
            shutdown(target)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(observed, [False, False])
            self.assertTrue(vars(target)["_update_cancel"].is_set())
            self.pool.close_all.assert_called_once_with()
        finally:
            for name in ("_wake", "_resched"):
                vars(target)[name].set()
            for worker in workers:
                worker.join(timeout=2)

    def test_disconnect_error_does_not_skip_cancel_wakeup_or_pool_cleanup(self):
        self.disconnect.side_effect = RuntimeError("signal deleted")
        target = self.target()
        shutdown(target)
        self.assertFalse(target.running)
        self.assertTrue(vars(target)["_wake"].is_set())
        self.assertTrue(vars(target)["_update_cancel"].is_set())
        self.pool.close_all.assert_called_once_with()

    def test_failed_update_timer_and_cancel_do_not_block_other_cleanup(self):
        target = self.target(_update_retry_timer=host(stop=mock.Mock(side_effect=RuntimeError("timer gone"))),
                             _update_cancel=host(set=mock.Mock(side_effect=RuntimeError("cancel gone"))))
        shutdown(target)
        vars(target)["_update_periodic_timer"].stop.assert_called_once_with()
        self.assertTrue(vars(target)["_resched"].is_set())
        self.pool.close_all.assert_called_once_with()

    def test_deleted_editor_is_cleared_without_losing_other_threads(self):
        target = self.target(_editor=DestroyedEditor())
        shutdown(target)
        self.assertIsNone(vars(target)["_editor"])
        self.assertTrue(vars(target)["_wake"].is_set())
        self.pool.close_all.assert_called_once_with()

    def test_one_wakeup_failure_does_not_skip_other_wakeup(self):
        target = self.target(_wake=host(set=mock.Mock(side_effect=RuntimeError("event lost"))))
        shutdown(target)
        self.assertTrue(vars(target)["_resched"].is_set())
        self.pool.close_all.assert_called_once_with()

    def test_join_failure_does_not_skip_other_join_or_pool(self):
        quote = host(is_alive=lambda: True, join=mock.Mock(side_effect=RuntimeError("join failed")))
        minute = host(is_alive=lambda: True, join=mock.Mock())
        target = self.target(_quote_thread=quote, _minute_thread=minute)
        shutdown(target)
        minute.join.assert_called_once_with(timeout=1.5)
        self.pool.close_all.assert_called_once_with()

    def test_failed_search_status_read_still_releases_pool(self):
        search = host(isRunning=mock.Mock(side_effect=RuntimeError("QThread deleted")))
        target = self.target(_editor=host(_wake=threading.Event(), _search_thread=search))
        shutdown(target)
        self.pool.close_all.assert_called_once_with()
        self.assertFalse(target.running)

    def test_repeated_shutdown_performs_no_duplicate_cleanup(self):
        target = self.target()
        shutdown(target)
        shutdown(target)
        self.disconnect.assert_called_once()
        self.pool.close_all.assert_called_once_with()
        vars(target)["_update_retry_timer"].stop.assert_called_once_with()


class ExitPersistenceFailures(SFCase):
    def setUp(self):
        super().setUp()
        self.save, self.swallowed, self.log = mock.Mock(return_value=True), mock.Mock(), mock.Mock()
        self.track_patch(mock.patch.object(window, "save_config", self.save))
        self.track_patch(mock.patch.object(window, "log_swallow", self.swallowed))
        self.track_patch(mock.patch.object(window, "log_line", self.log))
        self.events = []
        self.camera = mock.Mock(side_effect=lambda *a: self.events.append("camera"))
        self.runtime = host(shutdown=mock.Mock(side_effect=lambda: self.events.append("runtime")))
        self.surface = host(orderOut_=mock.Mock(side_effect=lambda sender: self.events.append("glass")),
                            close=mock.Mock(side_effect=AssertionError("native surfaces must not close")))
        self.timer = host(stop=mock.Mock(side_effect=lambda: self.events.append("timer")))
        self.child_timer = host(stop=mock.Mock())
        self.target = host(running=True, code="sh600519", x=lambda: WINDOW_X, y=lambda: WINDOW_Y,
                           height=lambda: WINDOW_HEIGHT, _exit_persisted=False, _bg_cfg="glass",
                           _bg_effect=True, _glass_window=self.surface, _runtime=self.runtime,
                           _stock_transition=host(stop=mock.Mock()),
                           _close_update_flow_box=mock.Mock(), _stop_face_guard=self.camera,
                           timer=self.timer, findChildren=lambda cls: [self.child_timer])

    def assert_final(self):
        self.assertFalse(self.target.running)
        self.assertFalse(vars(self.target)["_bg_effect"])
        self.assertIsNone(vars(self.target)["_glass_window"])
        self.save.assert_called_once_with("sh600519", WINDOW_X, WINDOW_Y, WINDOW_HEIGHT, "glass")
        self.runtime.shutdown.assert_called_once_with()
        self.surface.close.assert_not_called()

    def test_update_dialog_cleanup_failure_does_not_abort_camera_persistence_or_glass(self):
        vars(self.target)["_close_update_flow_box"].side_effect = RuntimeError("native dialog deleted")
        persist_exit(self.target)
        self.camera.assert_called_once_with("exit")
        self.assert_final()
        self.assertIn("_persist_on_exit", self.swallowed.call_args.args[0])

    def test_camera_cleanup_failure_does_not_abort_other_exit_cleanup(self):
        self.camera.side_effect = RuntimeError("camera cleanup failed")
        persist_exit(self.target)
        self.assert_final()
        self.assertIn("_persist_on_exit", self.swallowed.call_args.args[0])

    def test_timer_failure_does_not_skip_dynamically_discovered_child_timers(self):
        self.timer.stop.side_effect = RuntimeError("timer already deleted")
        persist_exit(self.target)
        self.child_timer.stop.assert_called_once_with()
        self.assert_final()

    def test_child_timer_failure_does_not_skip_remaining_children(self):
        broken = host(stop=mock.Mock(side_effect=RuntimeError("child deleted")))
        self.target.findChildren = lambda cls: [broken, self.child_timer]
        persist_exit(self.target)
        self.child_timer.stop.assert_called_once_with()
        self.assert_final()

    def test_child_enumeration_failure_does_not_abort_camera_or_persistence(self):
        self.target.findChildren = mock.Mock(side_effect=RuntimeError("QWidget deleted"))
        persist_exit(self.target)
        self.assert_final()

    def test_save_failure_is_reported_and_runtime_and_glass_still_release(self):
        self.save.return_value = False
        persist_exit(self.target)
        self.assert_final()
        self.assertTrue(any("config save failed" in call.args[0] for call in self.log.call_args_list))

    def test_save_exception_is_reported_and_does_not_abort_glass_cleanup(self):
        self.save.side_effect = OSError("disk failed")
        persist_exit(self.target)
        self.assert_final()
        self.assertTrue(any("exit persist error" in call.args[0] for call in self.log.call_args_list))

    def test_glass_orderout_exception_still_resets_effect_and_reference(self):
        self.surface.orderOut_.side_effect = RuntimeError("surface already gone")
        persist_exit(self.target)
        self.assert_final()

    def test_idempotent_exit_does_not_save_or_release_twice(self):
        persist_exit(self.target)
        persist_exit(self.target)
        self.assert_final()
        self.camera.assert_called_once_with("exit")


class TargetCalendarBranchCases(SFCase):
    def setUp(self):
        super().setUp()
        self.instant = datetime.datetime(2030, 1, 8, 15, 0, 29, 999800, tzinfo=BJ)
        self.track_patch(mock.patch.object(window, "_beijing_now", return_value=self.instant))
        self.confirmed = mock.Mock(return_value=True)
        self.expired = mock.Mock(return_value=False)
        self.track_patch(mock.patch.object(window, "is_trading_day_confirmed", self.confirmed))
        self.track_patch(mock.patch.object(window, "expired", self.expired))

    def target(self, alerts, enabled=True):
        return host(_targets_enabled=lambda: enabled, _safe_alerts=lambda: alerts,
                    _clear_timer=host(stop=mock.Mock(), start=mock.Mock()), _clear_expired=mock.Mock())

    def test_submillisecond_future_deadline_is_clamped_to_positive_timer(self):
        target = self.target([{"session_date": "2030-01-08"}])
        arm_clear(target)
        timer = vars(target)["_clear_timer"]
        timer.stop.assert_called_once_with()
        timer.start.assert_called_once_with(MIN_TIMER_MS)

    def test_unconfirmed_calendar_keeps_alert_without_arming_or_clearing(self):
        self.confirmed.return_value = None
        target = self.target([{"session_date": "2030-01-08"}])
        arm_clear(target)
        vars(target)["_clear_timer"].start.assert_not_called()
        vars(target)["_clear_expired"].assert_not_called()

    def test_invalid_or_missing_dates_do_not_create_an_incorrect_timer(self):
        target = self.target([{}, {"session_date": "broken"}])
        arm_clear(target)
        vars(target)["_clear_timer"].start.assert_not_called()

    def test_past_expired_alert_requests_cleanup_instead_of_zero_interval(self):
        self.expired.return_value = True
        target = self.target([{"session_date": "2030-01-07"}])
        arm_clear(target)
        vars(target)["_clear_expired"].assert_called_once_with()
        vars(target)["_clear_timer"].start.assert_not_called()

    def test_disabled_or_empty_targets_never_arm_clear_timer(self):
        for target in (self.target([], enabled=True), self.target([{}], enabled=False)):
            arm_clear(target)
            vars(target)["_clear_timer"].start.assert_not_called()

    def test_visible_panel_receives_real_live_alert_state_and_hidden_panel_does_not(self):
        alerts = [{"target": 10, "state": "hit"}]
        shown = {"alerts": None}
        panel = host(isVisible=lambda: True, sync_alerts=lambda value: shown.update(alerts=value))
        target = host(_targets_enabled=lambda: True, _target_panel=panel, _safe_alerts=lambda: alerts)
        sync_panel(target)
        self.assertEqual(shown["alerts"], alerts)
        shown["alerts"] = None
        panel.isVisible = lambda: False
        sync_panel(target)
        self.assertIsNone(shown["alerts"])


class WindowOrchestrationFallbacks(SFCase):
    """Exercise real handlers without allocating a production window or workers."""

    def test_optional_dock_cleanup_failures_do_not_leave_the_main_window_visible(self):
        for failing in ("panel", "bubble", "glass", "flash"):
            with self.subTest(failing=failing), mock.patch.object(window, "show_dock") as show:
                actions = {name: mock.Mock() for name in ("panel", "bubble", "glass", "flash")}
                actions[failing].side_effect = RuntimeError("native object deleted")
                pending = host(stop=mock.Mock())
                target = host(
                    _close_editor_safely=mock.Mock(), _close_target_panel=actions["panel"],
                    _hide_target_bubble=actions["bubble"], _hide_dock_timer=pending,
                    _hover_btn="bell", _press_btn="min", _press_btn_actioned=True,
                    _runtime=host(enter_dock=mock.Mock()), hide=mock.Mock(),
                    _resched_loops=mock.Mock(), _glass_window=host(orderOut_=actions["glass"]),
                    top_timer=host(stop=mock.Mock()), _sync_dot_timer=mock.Mock(),
                    _update_nap_policy=mock.Mock(), _flash_drop_timer=host(stop=actions["flash"]),
                    _anim_driver=host(flash_drop_on=True, flash_drop_count=1),
                    timer=host(interval=lambda: 50, setInterval=mock.Mock()),
                    _sync_face_guard=mock.Mock(), _dock_motion=mock.Mock(return_value=None))
                minimize(target)
                target.hide.assert_called_once_with()
                vars(target)["_runtime"].enter_dock.assert_called_once_with()
                vars(target)["_resched_loops"].assert_called_once_with()
                pending.stop.assert_called_once_with()
                self.assertIsNone(vars(target)["_hide_dock_timer"])
                self.assertIsNone(vars(target)["_hover_btn"])
                self.assertIsNone(vars(target)["_press_btn"])
                self.assertFalse(vars(target)["_press_btn_actioned"])
                for action in actions.values():
                    action.assert_called_once()
                target.top_timer.stop.assert_called_once_with()
                vars(target)["_sync_dot_timer"].assert_called_once_with()
                vars(target)["_update_nap_policy"].assert_called_once_with(False)
                target.timer.setInterval.assert_called_once_with(int(window.POLL_INTERVAL_MINIMIZED * 1000))
                show.assert_called_once_with()
                vars(target)["_sync_face_guard"].assert_called_once_with("minimize", stop_wait=False)

    def test_trading_nap_short_circuits_boundary_and_schedule_calculations(self):
        schedule = host(last=10.0, tick_seconds=0.25, nap_seconds=mock.Mock())
        with mock.patch.object(window, "seconds_to_session_change") as boundary:
            self.assertEqual(nap(None, schedule, 10.0, 0.1), 0.25)
        boundary.assert_not_called()
        schedule.nap_seconds.assert_not_called()

    def test_boundary_failure_still_delegates_to_the_sleep_scheduler(self):
        schedule = host(last=10.0, tick_seconds=0.25, nap_seconds=mock.Mock(return_value=0.25))
        with mock.patch.object(window, "seconds_to_session_change", side_effect=RuntimeError("calendar unavailable")):
            self.assertEqual(nap(None, schedule, 11.0, 3600.0), 0.25)
        schedule.nap_seconds.assert_called_once_with(11.0, 3600.0, 0.0)

    def test_schedule_failure_uses_configured_tick_or_legacy_default(self):
        for tick in (None, 0.25):
            with self.subTest(tick=tick):
                schedule = host(last=None, nap_seconds=mock.Mock(side_effect=RuntimeError("bad schedule")))
                if tick is not None:
                    schedule.tick_seconds = tick
                with mock.patch.object(window, "seconds_to_session_change", return_value=2.0):
                    self.assertEqual(nap(None, schedule, 11.0, 3600.0), tick or 0.1)
                schedule.nap_seconds.assert_called_once_with(11.0, 3600.0, 2.0)

    def test_calendar_prefetch_filters_builtin_year_and_handles_december_rollover(self):
        for year, month, months in (
                (2026, 11, []), (2026, 12, ["2027-01"]),
                (2027, 12, ["2027-12", "2028-01"])):
            with self.subTest(year=year, month=month):
                now = datetime.datetime(year, month, 15, tzinfo=BJ)
                status = {ym: "loading" for ym in months}
                with mock.patch.object(window, "_beijing_now", return_value=now), \
                     mock.patch.object(window, "prefetch_months_async") as warm, \
                     mock.patch.object(window, "calendar_sync_status", return_value=status) as sync:
                    self.assertEqual(prefetch(None), status)
                warm.assert_called_once_with(months)
                sync.assert_called_once_with(months)

    def test_calendar_prefetch_or_status_failure_returns_empty_status_and_logs(self):
        for failed in ("prefetch_months_async", "calendar_sync_status"):
            with self.subTest(failed=failed), \
                 mock.patch.object(window, "_beijing_now", return_value=datetime.datetime(2027, 1, 8, tzinfo=BJ)), \
                 mock.patch.object(window, "prefetch_months_async"), \
                 mock.patch.object(window, "calendar_sync_status"), \
                 mock.patch.object(window, failed, side_effect=RuntimeError("calendar offline")), \
                 mock.patch.object(window, "log_line") as log:
                self.assertEqual(prefetch(None), {})
                self.assertIn("calendar offline", log.call_args.args[0])

    def test_failed_target_adoption_clears_the_previous_stocks_alerts(self):
        for failed in ("load_alerts", "_persist_alerts", "_arm_clear_timer"):
            with self.subTest(failed=failed):
                target = host(_targets_enabled=lambda: True, _alerts=[{"target": 99}],
                              _persist_alerts=mock.Mock(return_value=True),
                              _after_save_config=mock.Mock(), _arm_clear_timer=mock.Mock())
                with mock.patch.object(window, "load_alerts", return_value=[{"target": 10}]) as load, \
                     mock.patch.object(window, "expired", return_value=failed == "_persist_alerts"), \
                     mock.patch.object(window, "log_line") as log:
                    collaborator = load if failed == "load_alerts" else vars(target)[failed]
                    collaborator.side_effect = RuntimeError("adoption unavailable")
                    adopt(target, "sz000001")
                self.assertEqual(vars(target)["_alerts"], [])
                self.assertEqual(log.call_args.args[1], "WARNING")
                self.assertIn("sz000001", log.call_args.args[0])
                if failed == "load_alerts":
                    vars(target)["_persist_alerts"].assert_not_called()
                    vars(target)["_arm_clear_timer"].assert_not_called()

    def test_failed_expired_target_save_keeps_only_live_targets_and_reports_failure(self):
        live, old = {"target": 10}, {"target": 20}
        target = host(_targets_enabled=lambda: True, _alerts=[{"target": 99}],
                      _persist_alerts=mock.Mock(return_value=False),
                      _after_save_config=mock.Mock(), _arm_clear_timer=mock.Mock())
        with mock.patch.object(window, "load_alerts", return_value=[live, old]), \
             mock.patch.object(window, "expired", side_effect=lambda alert, now: alert is old):
            adopt(target, "sz000001")
        self.assertEqual(vars(target)["_alerts"], [live])
        vars(target)["_persist_alerts"].assert_called_once_with([live], expected=[live, old])
        vars(target)["_after_save_config"].assert_called_once_with(False)
        vars(target)["_arm_clear_timer"].assert_called_once_with()

    def test_flash_expiry_still_stops_timer_when_repaint_fails_and_logs(self):
        target = host(_anim_driver=host(flash_tick=mock.Mock(return_value=(False, False))),
                      _flash_timer=host(stop=mock.Mock()),
                      _repaint_now=mock.Mock(side_effect=RuntimeError("paint unavailable")))
        with mock.patch.object(window.time, "monotonic", return_value=42.0), \
             mock.patch.object(window, "log_line") as log:
            flash_tick(target)
        vars(target)["_anim_driver"].flash_tick.assert_called_once_with(42.0)
        vars(target)["_flash_timer"].stop.assert_called_once_with()
        self.assertIn("paint unavailable", log.call_args.args[0])


class RunningBundleIdentityFailures(SFCase):
    def test_installed_identity_is_read_from_real_plist_not_source_constants(self):
        with tempfile.TemporaryDirectory() as directory:
            contents = pathlib.Path(directory) / "Fixture.app" / "Contents"
            executable = contents / "MacOS" / "Fixture"
            executable.parent.mkdir(parents=True)
            plist = contents / "Info.plist"
            with mock.patch.object(window.sys, "executable", str(executable)):
                for bundle_id in ("com.fixture.installed", "com.fixture.legacy"):
                    with self.subTest(bundle_id=bundle_id):
                        plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
                        self.assertEqual(running_bundle_id(), bundle_id)
                plist.write_bytes(plistlib.dumps({"CFBundleName": "Fixture"}))
                self.assertEqual(running_bundle_id(), "")
                plist.unlink()
                self.assertEqual(running_bundle_id(), "")

    def test_corrupt_installed_plist_returns_empty_identity_with_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            contents = pathlib.Path(directory)
            executable = contents / "MacOS" / "Fixture"
            executable.parent.mkdir()
            (contents / "Info.plist").write_bytes(b"not a plist")
            with mock.patch.object(window.sys, "executable", str(executable)), \
                 mock.patch.object(window, "log_line") as log:
                self.assertEqual(running_bundle_id(), "")
            self.assertEqual(log.call_args.args[1], "WARNING")
            self.assertIn("bundle id unreadable", log.call_args.args[0])


diagnostics_ready = FloatWindowUnderTest._on_diagnostics_ready  # discipline-ok(R5): completion callback boundary
finish_diagnostics = FloatWindowUnderTest._finish_diagnostics_export  # discipline-ok(R5): synchronous controller handoff
apply_now = FloatWindowUnderTest._apply_stock_now  # discipline-ok(R5): stock-switch reset boundary
start_flash = FloatWindowUnderTest._start_price_flash  # discipline-ok(R5): timer orchestration boundary
drop_tick = FloatWindowUnderTest._drop_flash_tick  # discipline-ok(R5): timer failure recovery boundary
watch_screen = FloatWindowUnderTest._watch_screen_geometry  # discipline-ok(R5): OS signal subscription boundary
arm_session = FloatWindowUnderTest._arm_session_timer  # discipline-ok(R5): calendar-to-timer boundary
session_boundary = FloatWindowUnderTest._on_session_boundary  # discipline-ok(R5): session recovery boundary
animations_suspended = FloatWindowUnderTest._animations_suspended  # discipline-ok(R5): visibility failure boundary
quit_after_threads = FloatWindowUnderTest._quit_after_threads  # discipline-ok(R5): bounded background cleanup boundary
maybe_drop = FloatWindowUnderTest._maybe_trigger_drop_flash  # discipline-ok(R5): optional alert dispatch boundary
dot_should_run = FloatWindowUnderTest._dot_should_run  # discipline-ok(R5): repaint eligibility failure boundary
dot_armed = FloatWindowUnderTest._dot_armed  # discipline-ok(R5): trading eligibility failure boundary


class DiagnosticsCompletionCases(SFCase):
    def setUp(self):
        super().setUp()
        self.reveal, self.tooltip, self.swallowed = mock.Mock(), mock.Mock(), mock.Mock()
        self.track_patch(mock.patch("subprocess.Popen", self.reveal))
        self.track_patch(mock.patch.object(window.QToolTip, "showText", self.tooltip))
        self.track_patch(mock.patch.object(window, "log_swallow", self.swallowed))
        self.track_patch(mock.patch.object(window, "log_line"))
        self.point = window.QPoint(400, 300)
        self.target = host(running=True, _diagnostics_exporting=True,
                           _diagnostics_thread=object(), width=lambda: 240,
                           mapToGlobal=mock.Mock(return_value=self.point))

    def assert_completed(self):
        self.assertFalse(vars(self.target)["_diagnostics_exporting"])
        self.assertIsNone(vars(self.target)["_diagnostics_thread"])

    def test_success_reveals_exact_archive_and_displays_completion(self):
        output = "/fixture/diagnostics.zip"
        diagnostics_ready(self.target, (output, None))
        self.assert_completed()
        self.reveal.assert_called_once_with(["/usr/bin/open", "-R", output])
        self.tooltip.assert_called_once_with(self.point, "诊断信息已导出：%s" % output, self.target)
        self.target.mapToGlobal.assert_called_once_with(window.QPoint(120, 10))
        self.swallowed.assert_not_called()

    def test_reveal_failure_still_displays_export_success_and_logs_os_error(self):
        error = OSError("Finder unavailable")
        self.reveal.side_effect = error
        diagnostics_ready(self.target, ("/fixture/report.zip", None))
        self.assert_completed()
        self.tooltip.assert_called_once_with(self.point, "诊断信息已导出：/fixture/report.zip", self.target)
        self.swallowed.assert_called_once_with("stock_float_window.reveal_diagnostics", error)

    def test_export_failure_does_not_launch_finder(self):
        diagnostics_ready(self.target, (None, "archive failed"))
        self.assert_completed()
        self.reveal.assert_not_called()
        self.tooltip.assert_called_once_with(self.point, "诊断信息导出失败，请查看日志", self.target)

    def test_late_completion_after_shutdown_clears_worker_without_ui(self):
        self.target.running = False
        diagnostics_ready(self.target, ("/fixture/report.zip", None))
        self.assert_completed()
        self.reveal.assert_not_called()
        self.tooltip.assert_not_called()

    def test_sync_finish_passes_archive_ownership_and_signal_callback(self):
        emit, finish = mock.Mock(), mock.Mock()
        target = host(_diagnostics_controller=host(finish_sync=finish),
                      diagnostics_ready=host(emit=emit))
        finish_diagnostics(target, "archive.zip", "temporary.zip", "requested.zip")
        finish.assert_called_once_with("archive.zip", "temporary.zip", "requested.zip", emit)


class FlashRecoveryCases(SFCase):
    def target(self):
        driver = window.AnimDriver()
        target = host(_anim_driver=driver, _minimized=False, isVisible=lambda: True,
                      _flash_timer=host(start=mock.Mock(), stop=mock.Mock()),
                      _flash_drop_timer=host(stop=mock.Mock()),
                      update=mock.Mock(), _repaint_now=mock.Mock())
        vars(target)["_animations_suspended"] = lambda: animations_suspended(target)
        return target, driver

    def test_price_flash_starts_real_driver_and_stops_at_deadline(self):
        target, driver = self.target()
        with mock.patch.object(window.time, "monotonic", return_value=1000.0):
            start_flash(target)
        self.assertTrue(driver.price_flash_on)
        self.assertEqual(driver.price_flash_until, 1000.0 + window.FLASH_DUR)
        vars(target)["_flash_timer"].start.assert_called_once_with()
        target.update.assert_called_once_with()
        with mock.patch.object(window.time, "monotonic", return_value=driver.price_flash_until):
            flash_tick(target)
        self.assertFalse(driver.price_flash_on)
        vars(target)["_flash_timer"].stop.assert_called_once_with()
        vars(target)["_repaint_now"].assert_called_once_with()

    def test_hidden_price_flash_does_not_arm_driver_or_timer(self):
        target, driver = self.target()
        target.isVisible = lambda: False
        start_flash(target)
        self.assertEqual(driver.price_flash_until, 0.0)
        vars(target)["_flash_timer"].start.assert_not_called()
        target.update.assert_not_called()

    def test_visibility_error_fails_open_and_allows_price_flash(self):
        target, driver = self.target()
        target.isVisible = mock.Mock(side_effect=RuntimeError("widget deleted"))
        with mock.patch.object(window.time, "monotonic", return_value=1000.0):
            start_flash(target)
        self.assertTrue(driver.price_flash_on)
        vars(target)["_flash_timer"].start.assert_called_once_with()

    def test_drop_flash_runs_to_completion_then_stops_and_repaints(self):
        target, driver = self.target()
        driver.start_drop_flash()
        for _ in range(window.FLASH_DROP_PHASES - 1):
            drop_tick(target)
        vars(target)["_flash_drop_timer"].stop.assert_not_called()
        drop_tick(target)
        self.assertFalse(driver.flash_drop_on)
        self.assertEqual(driver.flash_drop_count, window.FLASH_DROP_PHASES)
        vars(target)["_flash_drop_timer"].stop.assert_called_once_with()
        self.assertEqual(vars(target)["_repaint_now"].call_count, window.FLASH_DROP_PHASES)

    def test_drop_feature_disabled_does_not_consume_cooldown_or_start_animation(self):
        target = host(_anim_driver=host(check_drop_flash=mock.Mock()),
                      _start_drop_flash=mock.Mock())
        with mock.patch.object(window, "feature_enabled", return_value=False):
            maybe_drop(target, -5.0)
        vars(target)["_anim_driver"].check_drop_flash.assert_not_called()
        vars(target)["_start_drop_flash"].assert_not_called()

    def test_failed_drop_dispatch_is_logged_without_aborting_quote_handler(self):
        failure = RuntimeError("animation timer deleted")
        driver = window.AnimDriver()
        target = host(_anim_driver=driver, _start_drop_flash=mock.Mock(side_effect=failure))
        with mock.patch.object(window, "feature_enabled", return_value=True), \
             mock.patch.object(window.time, "monotonic", return_value=1000.0), \
             mock.patch.object(window, "log_line") as log:
            maybe_drop(target, -100.0)
        vars(target)["_start_drop_flash"].assert_called_once_with()
        self.assertTrue(driver.flash_drop_last)
        log.assert_called_once_with("drop flash check error: %r" % (failure,))

    def test_short_chart_stops_dot_but_geometry_or_calendar_errors_fail_open(self):
        target = host(_minimized=False, isVisible=lambda: True, _chart_expanded=True,
                      minute_points=[10.0], _minute_stale=False,
                      height=lambda: window.CHART_TOP,
                      _is_trading_time=mock.Mock(side_effect=RuntimeError("calendar offline")))
        self.assertFalse(dot_should_run(target))
        target.height = mock.Mock(side_effect=RuntimeError("geometry unavailable"))
        self.assertTrue(dot_should_run(target))
        self.assertTrue(dot_armed(target))

    def test_drop_repaint_exception_stops_timer_and_clears_highlight(self):
        target, driver = self.target()
        driver.start_drop_flash()
        # Start on the next phase so the failing repaint would otherwise leave it lit.
        driver.flash_drop_on = False
        failure = RuntimeError("paint unavailable")
        vars(target)["_repaint_now"].side_effect = failure
        with mock.patch.object(window, "log_line") as log:
            drop_tick(target)
        self.assertFalse(driver.flash_drop_on)
        vars(target)["_flash_drop_timer"].stop.assert_called_once_with()
        log.assert_called_once_with("drop flash tick error: %r" % (failure,))
        vars(target)["_repaint_now"].side_effect = None
        driver.start_drop_flash()
        drop_tick(target)
        self.assertEqual(driver.flash_drop_count, 1)
        self.assertEqual(vars(target)["_repaint_now"].call_count, 2)


class StockSwitchCleanupCases(SFCase):
    def test_optional_cleanup_failures_do_not_keep_old_stock_data_or_skip_fetch(self):
        driver = window.AnimDriver()
        driver.start_price_flash(1000.0)
        driver.start_drop_flash()
        driver.start_rainbow(1000.0)
        driver.anim_from_price, driver.anim_to_price = 90.0, 99.0
        driver.anim_from_pct, driver.anim_to_pct = 1.0, 2.0
        def broken():
            return mock.Mock(side_effect=RuntimeError("timer deleted"))

        target = host(code="sh600519", _anim_driver=driver,
                      _flash_timer=host(stop=broken()), _rainbow_timer=host(stop=broken()),
                      _flash_drop_timer=host(stop=broken()), _close_target_panel=broken(),
                      _adopt_targets_for=mock.Mock(), quote=object(), minute_points=[90.0],
                      _real_price=99.0, _price_is_fallback=False, _minute_day="old",
                      _minute_stale=True, _minute_last_ok_at=100.0, _minute_fail=5,
                      _width_content_key="old", _width_dirty=False, _line_ver=7,
                      _disp_price=99.0, _disp_pct=2.0, _pct_unknown=True,
                      _anim_timer=host(stop=mock.Mock()), _roll_pending={"old": 1},
                      _roll_prev={"old": 1}, _roll_anim={"old": 1},
                      _after_save_config=mock.Mock(), _bg_cfg="glass",
                      x=lambda: WINDOW_X, y=lambda: WINDOW_Y, height=lambda: WINDOW_HEIGHT,
                      update=mock.Mock(), _force_fetch=mock.Mock())
        with mock.patch.object(window, "save_config", return_value=False) as save:
            self.assertTrue(apply_now(target, "sz000001"))
        self.assertEqual(target.code, "sz000001")
        self.assertIsNone(target.quote)
        self.assertEqual(target.minute_points, [])
        state = vars(target)
        for name in ("_real_price", "_minute_last_ok_at", "_minute_fail"):
            self.assertEqual(state[name], 0)
        for name in ("_disp_price", "_disp_pct", "_width_content_key"):
            self.assertIsNone(state[name])
        for name in ("_roll_pending", "_roll_prev", "_roll_anim", "_target_retry_quotes"):
            self.assertEqual(state[name], {})
        self.assertTrue(state["_price_is_fallback"])
        self.assertFalse(state["_minute_stale"])
        self.assertFalse(state["_pct_unknown"])
        self.assertTrue(state["_width_dirty"])
        self.assertEqual(state["_line_ver"], 8)
        self.assertEqual((driver.anim_from_price, driver.anim_to_price,
                          driver.anim_from_pct, driver.anim_to_pct), (0.0, 0.0, 0.0, 0.0))
        self.assertFalse(driver.price_flash_on)
        self.assertFalse(driver.flash_drop_on)
        self.assertFalse(driver.rainbow_active(1000.0))
        state["_adopt_targets_for"].assert_called_once_with("sz000001")
        state["_anim_timer"].stop.assert_called_once_with()
        save.assert_called_once_with("sz000001", WINDOW_X, WINDOW_Y, WINDOW_HEIGHT, "glass")
        state["_after_save_config"].assert_called_once_with(False)
        target.update.assert_called_once_with()
        state["_force_fetch"].assert_called_once_with()
        for name in ("_flash_timer", "_rainbow_timer", "_flash_drop_timer"):
            state[name].stop.assert_called_once_with()
        state["_close_target_panel"].assert_called_once_with()


class ScreenAndSessionRecoveryCases(SFCase):
    def test_missing_screen_is_ignored_and_failed_signal_does_not_skip_other_binding(self):
        callback = mock.Mock()
        target = host(_on_screen_changed=callback)
        watch_screen(target, None)
        class Signal:
            def __init__(self, failing):
                self.failing = failing
                self.callbacks = []

            def connect(self, slot):
                if self.failing:
                    raise RuntimeError("screen deleted")
                self.callbacks.append(slot)

            def emit(self):
                for slot in self.callbacks:
                    slot()

        for failing in ("geometryChanged", "availableGeometryChanged"):
            with self.subTest(failing=failing):
                callback.reset_mock()
                signals = {name: Signal(name == failing)
                           for name in ("geometryChanged", "availableGeometryChanged")}
                watch_screen(target, host(**signals))
                for name, signal in signals.items():
                    self.assertEqual(len(signal.callbacks), 0 if name == failing else 1)
                    signal.emit()
                callback.assert_called_once_with()

    def test_calendar_failure_arms_minimum_retry_instead_of_losing_session_timer(self):
        timer = host(start=mock.Mock())
        with mock.patch.object(window, "seconds_to_session_change", side_effect=RuntimeError("calendar unavailable")):
            arm_session(host(_session_timer=timer))
        timer.start.assert_called_once_with(200)

    def test_deleted_session_timer_does_not_escape_handler(self):
        failure = RuntimeError("timer deleted")
        timer = host(start=mock.Mock(side_effect=failure))
        with mock.patch.object(window, "seconds_to_session_change", return_value=60.0):
            self.assertIsNone(arm_session(host(_session_timer=timer)))
        timer.start.assert_called_once_with(60000)

    def test_session_failure_still_resynchronizes_dot_and_rearms_boundary(self):
        failure = RuntimeError("nap unavailable")
        target = host(_is_trading_time=lambda: False, _minute_stale=True,
                      _update_nap_policy=mock.Mock(side_effect=failure),
                      _sync_dot_timer=mock.Mock(), _arm_session_timer=mock.Mock())
        with mock.patch.object(window, "log_swallow") as swallowed:
            session_boundary(target)
        swallowed.assert_called_once_with("stock_float_window._on_session_boundary", failure)
        vars(target)["_sync_dot_timer"].assert_called_once_with()
        vars(target)["_arm_session_timer"].assert_called_once_with()

    def test_failed_bounded_wait_does_not_skip_other_workers_or_quit_request(self):
        broken = host(wait=mock.Mock(side_effect=RuntimeError("QThread deleted")))
        healthy = host(wait=mock.Mock())
        with mock.patch.object(window.QApplication, "quit", side_effect=RuntimeError("app deleted")) as quit_app:
            self.assertIsNone(quit_after_threads(None, [broken, healthy]))
        broken.wait.assert_called_once_with(2000)
        healthy.wait.assert_called_once_with(2000)
        quit_app.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
