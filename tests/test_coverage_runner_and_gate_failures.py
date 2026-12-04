"""Execute gate verdict paths using tiny deterministic suites, never discovery.

The runner must preserve failure/rerun semantics and prioritize user-data
pollution. Mutant gate tests also prove that self-tests actually reject broken
collectors, instead of only exercising their normal successful result.
"""
from __future__ import annotations

import io
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

try:
    from _base import SFCase
except ImportError:  # pragma: no cover
    from tests._base import SFCase

import bundle_closure_check as closure
import shell_cjk_scan as shell_gate
import test_runner as runner

snapshot_user_data = runner._snapshot_user_data  # discipline-ok(R5): the private snapshot collector itself is the behavior under test
diff_user_data = runner._diff_user_data  # discipline-ok(R5): the private mutation verdict itself is the behavior under test
ensure_gui_session = runner._ensure_gui_session  # discipline-ok(R5): test the runner's session-owned Qt lifetime boundary


def invoke(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(*args)
    return rc, out.getvalue() + err.getvalue()


class FeedbackUserDataProtection(SFCase):
    def test_icon_modification_is_reported(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(runner, "_support_dir", return_value=directory):
            before = snapshot_user_data()
            icon = pathlib.Path(directory) / "icon.png"
            icon.write_bytes(b"icon")
            created = snapshot_user_data()
            self.assertTrue(any("icon.png" in item for item in diff_user_data(before, created)))
            os.utime(icon, ns=(icon.stat().st_atime_ns, icon.stat().st_mtime_ns + 1))
            self.assertTrue(any("icon.png" in item for item in diff_user_data(created, snapshot_user_data())))

    def test_gui_session_is_held_by_the_runner_and_survives_fixture_window_closure(self):
        from PyQt6.QtWidgets import QApplication, QWidget

        app = ensure_gui_session()
        self.assertIs(app, QApplication.instance())
        self.assertIs(runner._GUI_APP, app)  # discipline-ok(R5): session ownership itself is the invariant under test
        self.assertFalse(app.quitOnLastWindowClosed())
        window = self.track_widget(QWidget())
        window.show()
        window.close()
        QApplication.processEvents()
        self.assertIs(ensure_gui_session(), app)
        with mock.patch.object(QApplication, "instance", return_value=object()):
            with self.assertRaises(RuntimeError):
                ensure_gui_session()
        self.assertIs(runner._GUI_APP, app)  # discipline-ok(R5): invalid Qt owners must not replace the retained session

    def test_feedback_creation_change_and_deletion_are_detected(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(runner, "_support_dir", return_value=directory):
            before = snapshot_user_data()
            path = pathlib.Path(directory) / "feedback" / "objects" / "sealed.zip"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"sealed")
            created = snapshot_user_data()
            self.assertTrue(any("feedback/objects/sealed.zip" in item for item in diff_user_data(before, created)))
            path.write_bytes(b"changed and larger")
            changed = snapshot_user_data()
            self.assertTrue(any("feedback/objects/sealed.zip" in item for item in diff_user_data(created, changed)))
            path.unlink()
            removed = snapshot_user_data()
            self.assertTrue(any("feedback/objects/sealed.zip" in item for item in diff_user_data(changed, removed)))

    def test_feedback_links_are_not_followed_and_unreadable_state_is_not_a_clean_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(runner, "_support_dir", return_value=directory):
            root = pathlib.Path(directory)
            outside = root / "outside"
            outside.mkdir()
            (outside / "not-feedback.txt").write_text("outside")
            (root / "feedback").symlink_to(outside, target_is_directory=True)
            snapshot = snapshot_user_data()
            self.assertIn("feedback/", snapshot)
            self.assertNotIn("feedback/not-feedback.txt", snapshot)
            with mock.patch.object(runner.os, "lstat", side_effect=PermissionError("unreadable")):
                with self.assertRaises(PermissionError):
                    snapshot_user_data()


class PerCaseTimeout(SFCase):
    def test_default_timeout_is_preserved_without_a_marker(self):
        case = unittest.FunctionTestCase(lambda: None)
        self.assertEqual(runner.timeout_for(case, 60.0), 60.0)

    def test_explicit_method_timeout_overrides_only_that_case(self):
        class LongCase(SFCase):
            @runner.test_timeout(180.0)
            def test_real_install_mutations(self):
                pass

        case = LongCase("test_real_install_mutations")
        self.assertEqual(runner.timeout_for(case, 60.0), 180.0)

    def test_real_install_mutation_entries_have_the_bounded_budget(self):
        from tests.test_gate_clean_machine import CleanMachineStillTellsTheTruth

        for name in ("test_s6_uses_explicit_available_utf8_locale",
                     "test_s6_rejects_preflight_failure_for_wrong_package",
                     "test_缺真产物时自检档一条都不许落"):
            with self.subTest(name=name):
                self.assertEqual(runner.timeout_for(CleanMachineStillTellsTheTruth(name), 60.0),
                                 180.0)

    def test_global_timeout_disable_overrides_marked_case(self):
        class LongCase(SFCase):
            @runner.test_timeout(180.0)
            def test_real_install_mutations(self):
                pass

        self.assertEqual(runner.timeout_for(LongCase("test_real_install_mutations"), 0.0), 0.0)

    def test_result_programs_the_explicit_timeout_for_marked_case(self):
        class LongCase(SFCase):
            @runner.test_timeout(180.0)
            def test_real_install_mutations(self):
                pass

        case = LongCase("test_real_install_mutations")
        result = runner._Result(io.StringIO(), True, 0, sf_timeout=60.0)  # discipline-ok(R5): 直接验证 runner 的实际 timeout 安装接线。
        with mock.patch.object(runner.faulthandler, "dump_traceback_later") as schedule:
            result.startTest(case)
            result.stopTest(case)
        schedule.assert_called_once_with(180.0, exit=True)

    def test_result_keeps_timeout_disabled_when_global_switch_is_zero(self):
        class LongCase(SFCase):
            @runner.test_timeout(180.0)
            def test_real_install_mutations(self):
                pass

        result = runner._Result(io.StringIO(), True, 0, sf_timeout=0.0)  # discipline-ok(R5): 直接验证全局关闭时 runner 不安装任何局部定时器。
        with mock.patch.object(runner.faulthandler, "dump_traceback_later") as schedule, \
                mock.patch.object(runner.faulthandler, "cancel_dump_traceback_later") as cancel:
            case = LongCase("test_real_install_mutations")
            result.startTest(case)
            result.stopTest(case)
        schedule.assert_not_called()
        cancel.assert_not_called()

    def test_non_finite_method_timeout_is_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runner.test_timeout(value)

    def test_non_positive_method_timeout_is_rejected(self):
        with self.assertRaises(ValueError):
            runner.test_timeout(0)


class RunnerExecutionContracts(SFCase):
    def run_suite(self, functions, *, rerun=True, random_order=False,
                  snapshots=None, ui_violation=False, modules=None):
        suite = unittest.TestSuite([
            unittest.TestSuite([unittest.FunctionTestCase(fn)]) for fn in functions])
        loader = mock.Mock()
        loader.discover.return_value = suite
        loader.loadTestsFromNames.return_value = suite
        # 嵌套跑 runner.main 时必须清掉车道输出：本用例在车道里运行时会继承外层的
        # SF_LANE_RESULT_OUT，不清就会用这里的假结果覆盖真车道结果（2026-11-30 三轮实测）。
        env = {"SF_TEST_TIMEOUT": "0", "SF_RANDOM_ORDER": "1" if random_order else "0",
               "SF_RANDOM_SEED": "123456", "SF_RERUN_FAILED": "1" if rerun else "0",
               "SF_LANE_RESULT_OUT": "", "SF_TEST_DURATIONS_OUT": ""}
        snapshots = snapshots or [{}, {}]
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(sys, "path", list(sys.path)), \
             mock.patch.object(runner, "install_ui_dialog_guard") as guard, \
             mock.patch.object(runner, "_preimport_project_modules"), \
             mock.patch.object(runner.unittest, "TestLoader", return_value=loader), \
             mock.patch.object(runner, "_snapshot_user_data", side_effect=snapshots), \
             mock.patch.object(runner, "_report_ui_dialog_violations", return_value=ui_violation):
            args = [] if modules is None else [part for name in modules for part in ("--module", name)]
            rc, out = invoke(runner.main, args)
        guard.assert_called_once_with()
        if modules is None:
            loader.discover.assert_called_once()
            loader.loadTestsFromNames.assert_not_called()
        else:
            loader.discover.assert_not_called()
            loader.loadTestsFromNames.assert_called_once_with(
                list(dict.fromkeys(name.removeprefix("tests.") for name in modules)))
        return rc, out

    def test_selected_modules_use_guarded_runner_without_full_discovery(self):
        visits = []
        rc, out = self.run_suite([lambda: visits.append("ran")],
                                 modules=["tests.test_daily_workflow", "test_daily_workflow"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(visits, ["ran"])
        self.assertIn("定向模块", out)

    def test_selected_module_failure_is_not_hidden_when_retry_disabled(self):
        def failing():
            raise AssertionError("selected failure")

        rc, out = self.run_suite([failing], modules=["test_sample"], rerun=False)
        self.assertEqual(rc, 1, out)
        self.assertIn("selected failure", out)

    def test_selected_modules_preserve_ui_and_user_data_guards(self):
        rc, _ = self.run_suite([lambda: None], modules=["test_sample"], ui_violation=True)
        self.assertEqual(rc, 1)
        rc, _ = self.run_suite([lambda: None], modules=["test_sample"],
                               snapshots=[{"config.json": (1, 1)}, {"config.json": (1, 2)}])
        self.assertEqual(rc, 2)

    def test_empty_suites_cannot_pass_in_full_or_selected_mode(self):
        for modules in (None, ["test_sample"]):
            with self.subTest(modules=modules):
                rc, out = self.run_suite([], modules=modules)
                self.assertEqual(rc, 2)
                self.assertIn("零用例", out)

    def test_invalid_module_or_cli_flags_are_rejected_before_preimport(self):
        for args in (["--module", "os"], ["--module", "../test_x"],
                     ["--module", "test_x.test_case"], ["--unknown"],
                     ["--self-test", "--module", "test_sample"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), \
                    mock.patch.object(runner, "_preimport_project_modules") as preimport:
                with self.assertRaises(SystemExit) as error:
                    runner.main(args)
                self.assertEqual(error.exception.code, 2)
                preimport.assert_not_called()

    def test_focused_paths_exist_before_tests_and_environment_is_restored(self):
        original = dict(os.environ)
        observed = {}

        def inspect_paths(modules):
            self.assertEqual(modules, ["test_sample"])
            for name in ("SF_CONFIG_PATH", "SF_LAST_QUOTE_PATH", "SF_UNIVERSE_PATH",
                         "SF_LOG_PATH", "SF_SINGLE_SOCK"):
                path = pathlib.Path(os.environ[name])
                self.assertTrue(path.parent.is_dir())
                self.assertFalse(path.exists())
                observed[name] = path
            self.assertEqual(os.environ["SF_UNIVERSE_DISABLE"], "1")
            self.assertEqual(os.environ["SF_SEED_FIRST_SCREEN"], "0")
            return 7

        with mock.patch.object(runner, "run_tests", side_effect=inspect_paths):
            rc = runner.main(["--module", "test_sample"])
        self.assertEqual(rc, 7)
        self.assertEqual(dict(os.environ), original)
        self.assertTrue(observed)
        self.assertFalse(next(iter(observed.values())).parent.exists())

    def test_focused_environment_restores_paths_even_on_exception(self):
        original = dict(os.environ)
        with mock.patch.object(runner, "run_tests", side_effect=RuntimeError("injected")), \
                self.assertRaises(RuntimeError):
            runner.main(["--module", "test_sample"])
        self.assertEqual(dict(os.environ), original)

    def test_focused_environment_removes_previously_absent_variables(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with runner.focused_environment():
                self.assertIn("SF_CONFIG_PATH", os.environ)
                self.assertIn("SF_UNIVERSE_DISABLE", os.environ)
            self.assertEqual(dict(os.environ), {})

    def test_clean_suite_is_green(self):
        visits = []
        rc, out = self.run_suite([lambda: visits.append("ran")])
        self.assertEqual(rc, 0, out)
        self.assertEqual(visits, ["ran"])
        self.assertIn("flaky 0", out)

    def test_persistent_failure_is_retried_once_and_stays_red(self):
        visits = []

        def failing():
            visits.append("ran")
            raise AssertionError("persistent failure")

        rc, out = self.run_suite([failing])
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(visits), 2)
        self.assertIn("persistent failure", out)
        self.assertIn("flaky 0", out)

    def test_error_is_retried_once_and_remains_red(self):
        visits = []

        def error():
            visits.append("ran")
            raise RuntimeError("persistent error")

        rc, out = self.run_suite([error])
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(visits), 2)

    def test_subtest_retry_runs_parent_and_keeps_changed_failure_red(self):
        visits = []

        class Sample(SFCase):
            def runTest(self):
                visits.append(1)
                for number in (1, 2):
                    with self.subTest(number=number):
                        self.assertNotEqual(number, len(visits))

        sample = Sample()
        loader = mock.Mock()
        loader.discover.return_value = unittest.TestSuite([unittest.TestSuite([sample])])
        with mock.patch.dict(os.environ, {"SF_TEST_TIMEOUT": "0", "SF_RERUN_FAILED": "1", "SF_RANDOM_ORDER": "0",
                                             "SF_LANE_RESULT_OUT": "", "SF_TEST_DURATIONS_OUT": ""}), \
                mock.patch.object(sys, "path", list(sys.path)), \
                mock.patch.object(runner, "install_ui_dialog_guard"), \
                mock.patch.object(runner, "_preimport_project_modules"), \
                mock.patch.object(runner.unittest, "TestLoader", return_value=loader), \
                mock.patch.object(runner, "_snapshot_user_data", return_value={}), \
                mock.patch.object(runner, "_report_ui_dialog_violations", return_value=False):
            rc, out = invoke(runner.main, [])
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(visits), 2)
        self.assertNotIn("subtests cannot be run directly", out)
        self.assertNotIn("[flaky]", out)

    def test_retry_setup_error_or_skip_cannot_turn_failure_green(self):
        for mode in ("error", "skip"):
            with self.subTest(mode=mode):
                visits = []

                class Sample(SFCase):
                    def setUp(self):
                        visits.append(1)
                        if len(visits) > 1:
                            if mode == "skip":
                                self.skipTest("retry skipped")
                            raise RuntimeError("retry setup failed")

                    def runTest(self):
                        self.fail("original failure")

                loader = mock.Mock()
                loader.discover.return_value = unittest.TestSuite([unittest.TestSuite([Sample()])])
                with mock.patch.dict(os.environ, {"SF_TEST_TIMEOUT": "0", "SF_RERUN_FAILED": "1", "SF_RANDOM_ORDER": "0",
                                             "SF_LANE_RESULT_OUT": "", "SF_TEST_DURATIONS_OUT": ""}), \
                        mock.patch.object(sys, "path", list(sys.path)), \
                        mock.patch.object(runner, "install_ui_dialog_guard"), \
                        mock.patch.object(runner, "_preimport_project_modules"), \
                        mock.patch.object(runner.unittest, "TestLoader", return_value=loader), \
                        mock.patch.object(runner, "_snapshot_user_data", return_value={}), \
                        mock.patch.object(runner, "_report_ui_dialog_violations", return_value=False):
                    rc, out = invoke(runner.main, [])
                self.assertEqual(rc, 1, out)
                self.assertEqual(len(visits), 2)
                self.assertNotIn("[flaky]", out)

    def test_failed_first_attempt_successful_retry_is_explicitly_flaky(self):
        visits = []

        def intermittent():
            visits.append("ran")
            if len(visits) == 1:
                raise AssertionError("first attempt")

        rc, out = self.run_suite([intermittent])
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(visits), 2)
        self.assertIn("[flaky]", out)
        self.assertIn("flaky 1", out)

    def test_disabled_rerun_does_not_hide_failure(self):
        visits = []

        def failing():
            visits.append("ran")
            raise AssertionError("failure")

        rc, out = self.run_suite([failing], rerun=False)
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(visits), 1)
        self.assertNotIn("[flaky]", out)

    def test_random_order_preserves_module_suites_and_disables_retry(self):
        visits = []

        def failing():
            visits.append("fail")
            raise AssertionError("ordered failure")

        rc, out = self.run_suite([failing, lambda: visits.append("good")], random_order=True)
        self.assertEqual(rc, 1, out)
        self.assertCountEqual(visits, ["fail", "good"])
        self.assertIn("seed=123456", out)
        self.assertNotIn("[flaky]", out)

    def test_user_data_pollution_wins_even_when_suite_fails(self):
        def failing():
            raise AssertionError("test red")

        rc, out = self.run_suite([failing], rerun=False,
                                snapshots=[{"config.json": (10, 100)},
                                           {"config.json": (10, 101)}])
        self.assertEqual(rc, 2, out)
        self.assertIn("config.json", out)
        self.assertIn("mtime", out)

    def test_ui_violation_is_red_even_when_tests_pass(self):
        rc, out = self.run_suite([lambda: None], ui_violation=True)
        self.assertEqual(rc, 1, out)

    def test_self_test_dispatch_never_discovers_cases(self):
        with mock.patch.object(runner, "self_test", return_value=7), \
             mock.patch.object(runner.unittest, "TestLoader") as loader:
            rc, _out = invoke(runner.main, ["--self-test"])
        self.assertEqual(rc, 7)
        loader.assert_not_called()


class GateSelfTestsHaveTeeth(SFCase):
    def test_shell_self_test_passes_without_repo_mutation(self):
        rc, out = invoke(shell_gate.self_test)
        self.assertEqual(rc, 0, out)
        self.assertIn("0 项失败", out)

    def test_shell_self_test_rejects_always_clean_token_collector(self):
        with mock.patch.object(shell_gate, "find_hits", return_value=[]):
            rc, out = invoke(shell_gate.self_test)
        self.assertEqual(rc, 1, out)
        self.assertIn("期望", out)

    def test_shell_self_test_rejects_scope_and_clean_file_false_positives(self):
        with mock.patch.object(shell_gate, "scan", return_value=[("bad.sh", 1, "$V", "line")]):
            rc, out = invoke(shell_gate.self_test)
        self.assertEqual(rc, 1, out)
        self.assertIn("空目录", out)
        self.assertIn("花括号", out)

    def test_bundle_self_test_rejects_empty_import_collection(self):
        with mock.patch.object(closure, "collect_imports", return_value=(set(), "not-a-list")):
            rc, out = invoke(closure.self_test)
        self.assertEqual(rc, 1, out)
        self.assertIn("收集", out)
        self.assertIn("列表", out)

    def test_bundle_self_test_rejects_broken_missing_and_allow_list_judgement(self):
        with mock.patch.object(closure, "judge_missing",
                               side_effect=[([], ["json"]), (["nacl"], ["nacl"])]):
            rc, out = invoke(closure.self_test)
        self.assertEqual(rc, 1, out)
        self.assertIn("_cffi_backend", out)
        self.assertIn("ALLOW_MISSING", out)

    def test_bundle_optional_layer_reports_missing_fixture(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = invoke(closure.self_test, pathlib.Path(td) / "Missing.app")
        self.assertEqual(rc, 0, out)
        self.assertIn("本轮没有验", out)

    def test_bundle_optional_layer_rejects_incomplete_or_fabricated_archive(self):
        with tempfile.TemporaryDirectory() as td:
            app = pathlib.Path(td) / "Fake.app"
            app.mkdir()
            with mock.patch.object(closure, "bundle_available",
                                   return_value={"definitely_not_packaged_xyz"}), \
                 mock.patch.object(closure, "check", return_value={"checked": 1, "missing": ["lost"]}):
                rc, out = invoke(closure.self_test, app)
        self.assertEqual(rc, 1, out)
        self.assertIn("包内确实存在", out)
        self.assertIn("lost", out)
        self.assertIn("凭空", out)


if __name__ == "__main__":
    unittest.main()
