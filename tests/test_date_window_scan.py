"""日期字面量与当前时间回看窗口扫描器的行为测试。"""
from __future__ import annotations

import ast
import contextlib
import io
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests._base import SFCase

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import date_window_scan as scanner


class TestDateWindowScan(SFCase):
    def test_historical_date_and_now_timedelta_are_reported_with_lines_and_basis(self):
        source = """\
from datetime import datetime, timedelta

start = datetime(2024, 2, 18)
cutoff = datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "sample.py")

        self.assertIsNone(result["error"])
        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["file"], "sample.py")
        self.assertEqual(candidate["date_line"], 3)
        self.assertEqual(candidate["window_line"], 4)
        self.assertIn("historical date literal", candidate["basis"])
        self.assertIn("current-time call", candidate["basis"])
        self.assertIn("timedelta", candidate["basis"])

    def test_current_time_alias_assignment_is_reported(self):
        for assignment in ("now = datetime.now()", "today = datetime.today()"):
            with self.subTest(assignment=assignment):
                source = f"""\\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
{assignment}
cutoff = {assignment.split()[0]} - timedelta(days=30)
"""

                result = scanner.scan_source(source, "alias.py")

                self.assertEqual(result["candidate_count"], 1)
                self.assertIn("current-time call", result["candidates"][0]["basis"])


    def test_current_time_alias_is_scoped_to_the_same_function(self):
        source = """\
from datetime import datetime, timedelta

def clock():
    now = datetime.now()
    return now

def window():
    cutoff = now - timedelta(days=30)
    return cutoff

historical = datetime(2024, 2, 18)
"""

        result = scanner.scan_source(source, "scope.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_unrelated_variable_is_not_treated_as_current_time_alias(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
now = 30
cutoff = now - timedelta(days=30)
"""

        result = scanner.scan_source(source, "unrelated.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_nested_python_files_are_scanned_but_hidden_and_environment_dirs_are_skipped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            nested = root / "nested"
            hidden = root / ".hidden"
            environment = root / ".venv"
            nested.mkdir()
            hidden.mkdir()
            environment.mkdir()
            source = (
                "from datetime import datetime, timedelta\n"
                "value = datetime(2024, 1, 1)\n"
                "cutoff = datetime.now() - timedelta(days=3)\n"
            )
            (nested / "included.py").write_text(source, encoding="utf-8")
            (hidden / "ignored.py").write_text(source, encoding="utf-8")
            (environment / "ignored.py").write_text(source, encoding="utf-8")

            result = scanner.scan_paths([root])

        self.assertEqual(result["files_scanned"], 1)
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["results"][0]["file"], "nested/included.py")

    def test_empty_and_missing_paths_are_reported_as_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            empty = pathlib.Path(temporary).resolve() / "empty"
            empty.mkdir()
            missing = pathlib.Path(temporary).resolve() / "missing"

            empty_result = scanner.scan_paths([empty])
            missing_result = scanner.scan_paths([missing])
            empty_output = io.StringIO()
            missing_output = io.StringIO()
            with contextlib.redirect_stdout(empty_output):
                empty_exit_code = scanner.report([empty])
            with contextlib.redirect_stdout(missing_output):
                missing_exit_code = scanner.report([missing])

        self.assertEqual(empty_result["files_scanned"], 0)
        self.assertTrue(empty_result["input_error_count"])
        self.assertTrue(missing_result["input_error_count"])
        self.assertNotEqual(empty_exit_code, 0)
        self.assertNotEqual(missing_exit_code, 0)
        self.assertIn("没有可扫描", empty_output.getvalue())
        self.assertIn("输入不存在", missing_output.getvalue())

    def test_read_error_is_reported_as_nonzero(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = pathlib.Path(temporary).resolve() / "unreadable.py"
            path.write_text("value = 1\n", encoding="utf-8")
            with mock.patch.object(pathlib.Path, "read_text", side_effect=OSError("permission denied")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    exit_code = scanner.report([path])

        text = output.getvalue()
        self.assertNotEqual(exit_code, 0)
        self.assertIn("输入错误", text)

    def test_aliases_follow_assignment_order(self):
        prefix = "from datetime import datetime, timedelta\nhistorical = datetime(2024, 1, 1)\n"
        cases = [
            ("window = timedelta(days=3)\ncutoff = datetime.now() - window\n", 1),
            ("now = datetime.now().replace(hour=0)\ncutoff = now - timedelta(days=3)\n", 1),
            ("now = datetime.now()\nnow = 0\ncutoff = now - timedelta(days=3)\n", 0),
            ("cutoff = now - timedelta(days=3)\nnow = datetime.now()\n", 0),
            ("window = timedelta(days=3)\nwindow = None\ncutoff = datetime.now() - window\n", 0),
            ("def a():\n    window = timedelta(days=3)\ndef b():\n    cutoff = datetime.now() - window\n", 0),
        ]
        for code, expected in cases:
            with self.subTest(code=code):
                self.assertEqual(scanner.scan_source(prefix + code)["candidate_count"], expected)

    def test_hidden_ancestor_does_not_hide_scan_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve() / ".qoder" / "tree"
            root.mkdir(parents=True)
            (root / "ok.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(scanner.scan_paths([root])["files_scanned"], 1)

    def test_each_input_must_be_scannable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            good = root / "good.py"
            good.write_text("x = 1\n", encoding="utf-8")
            empty = root / "empty"
            empty.mkdir()
            other = root / "other.txt"
            other.write_text("x", encoding="utf-8")
            result = scanner.scan_paths([good, empty, other])
            self.assertEqual(result["files_scanned"], 1)
            self.assertEqual(result["input_error_count"], 2)

    def test_symlinks_are_rejected_without_reading_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.py").write_text("secret = 1\n", encoding="utf-8")
            scan = root / "scan"
            scan.mkdir()
            (scan / "link.py").symlink_to(outside / "secret.py")
            (scan / "linked_dir").symlink_to(outside, target_is_directory=True)
            (scan / "ok.py").write_text("x = 1\n", encoding="utf-8")
            result = scanner.scan_paths([scan, scan / "linked_dir" / "secret.py"])
            self.assertEqual(result["files_scanned"], 1)
            self.assertGreaterEqual(result["input_error_count"], 3)

    def test_macos_tmp_alias_root_is_scanned_without_allowing_inner_symlinks(self):
        self.assertFalse(scanner._has_symlink_component(pathlib.Path("/tmp")))  # discipline-ok(R5): 验证 macOS 系统入口不被当成用户软链
        self.assertFalse(scanner._has_symlink_component(pathlib.Path("/var")))  # discipline-ok(R5): 验证第二个系统入口同样豁免
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = pathlib.Path(temporary)
            sample = root / "sample.py"
            inner_link = root / "linked.py"
            sample.write_text("value = 1\n", encoding="utf-8")
            inner_link.symlink_to(sample)

            result = scanner.scan_paths([root])

        self.assertEqual(result["files_scanned"], 1)
        self.assertTrue(any("拒绝符号链接：linked.py" == error
                            for error in result["input_errors"]))

    def test_user_symlink_under_tmp_is_not_mistaken_for_system_alias(self):
        with tempfile.TemporaryDirectory(dir="/private/tmp") as temporary:
            root = pathlib.Path(temporary)
            target = root / "target"
            target.mkdir()
            payload = target / "payload.py"
            payload.write_text("value = 1\n", encoding="utf-8")
            link = pathlib.Path("/tmp") / f"{root.name}-user-link"
            link.symlink_to(target, target_is_directory=True)
            try:
                self.assertTrue(scanner._has_symlink_component(link))  # discipline-ok(R5): 词法 /tmp 下的用户链接不能复用系统别名豁免
                self.assertTrue(scanner._has_symlink_component(link / "payload.py"))  # discipline-ok(R5): 链接子路径同样必须拒绝
            finally:
                link.unlink()

    def test_traversal_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            with mock.patch("os.scandir", side_effect=PermissionError("private details")):
                result = scanner.scan_paths([root])
            self.assertGreater(result["input_error_count"], 0)
            self.assertNotIn("private details", str(result["input_errors"]))

    def test_parse_error_does_not_expose_source(self):
        result = scanner.scan_source("super_secret = 'unfinished\n", "broken.py")
        self.assertNotIn("super_secret", str(result["error"]))
        self.assertNotIn("unfinished", str(result["error"]))

    def test_date_in_comment_alone_is_not_reported(self):
        source = """\
# 2024-02-18 is only a comment
value = datetime.now()
"""

        result = scanner.scan_source(source, "comments.py")

        self.assertEqual(result["date_literals"], [])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["candidate_count"], 0)

    def test_callable_and_attribute_filename_edges_are_handled(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
cutoff = (lambda: datetime.now())() - timedelta(days=3)
"""

        result = scanner.scan_source(source, "/private/secret.py")

        self.assertEqual(result["file"], "secret.py")
        self.assertEqual(result["candidate_count"], 1)

    def test_unsupported_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            fifo = pathlib.Path(temporary) / "unsupported.fifo"
            os.mkfifo(fifo)
            with mock.patch.object(scanner, "_has_symlink_component", return_value=False):
                result = scanner.scan_paths([fifo])

        self.assertEqual(result["files_scanned"], 0)
        self.assertIn("不支持的输入类型", result["input_errors"][0])

    def test_fixed_clock_date_text_is_kept_as_controlled_context(self):
        source = """\
from datetime import datetime, timedelta
from tests._base import fixed_clock

with fixed_clock(datetime(2026, 2, 18)):
    historical = "2024-02-18"
    cutoff = datetime.now() - timedelta(days=3)
"""

        result = scanner.scan_source(source, "fixed_text.py")

        self.assertEqual(result["candidate_count"], 1)
        self.assertTrue(result["candidates"][0]["fixed_clock_context"])
        self.assertEqual(result["date_literals"][0]["date"], "2024-02-18")

    def test_symlink_loop_helper_and_missing_path_edges(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            loop = root / "loop"
            loop.symlink_to(loop, target_is_directory=True)
            with mock.patch.object(pathlib.Path, "resolve", side_effect=RuntimeError("loop")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    exit_code = scanner.main([str(loop / "nested.py")])
            self.assertNotEqual(exit_code, 0)
            self.assertIn("输入错误", output.getvalue())
            self.assertEqual(scanner.scan_paths([root / "missing.py"])["input_error_count"], 1)

    def test_scan_skips_hidden_files_and_directories_and_tracks_duplicate_real_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            (root / ".hidden.py").write_text("x = 1\n", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "ignored.py").write_text("x = 1\n", encoding="utf-8")
            sample = root / "sample.py"
            sample.write_text("x = 1\n", encoding="utf-8")

            result = scanner.scan_paths([root])

        self.assertEqual(result["files_scanned"], 1)
        self.assertEqual(result["results"][0]["file"], "sample.py")

    def test_docstring_and_date_text_branches_are_safe(self):
        source = '''"""2024-02-18 in a docstring."""
from datetime import datetime, timedelta
value = "2024-02-18"
invalid = "2024-99-99"
cutoff = datetime.now() - timedelta(days=3)
'''

        result = scanner.scan_source(source, "text_branches.py")

        self.assertEqual(result["date_literals"][0]["date"], "2024-02-18")

    def test_scan_paths_read_errors_and_empty_directory_are_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            empty = root / "empty"
            empty.mkdir()
            sample = root / "sample.py"
            sample.write_text("x = 1\n", encoding="utf-8")
            with mock.patch.object(pathlib.Path, "read_text", side_effect=OSError("read failed")):
                result = scanner.scan_paths([sample])
            self.assertEqual(result["input_error_count"], 1)
            self.assertEqual(scanner.scan_paths([empty])["input_error_count"], 1)

    def test_invalid_constructor_values_are_ignored(self):
        source = """\
from datetime import datetime

bad_type = datetime("2024", 2, 18)
bad_bool = datetime(True, 2, 18)
bad_arity = datetime(2024, 2)
"""

        result = scanner.scan_source(source, "invalid_dates.py")

        self.assertEqual(result["date_literals"], [])

    def test_time_window_alias_and_duplicate_windows_are_deduplicated(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
window = timedelta(days=3)
first = datetime.now() - window
second = datetime.now() - window
"""

        result = scanner.scan_source(source, "duplicate_windows.py")

        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual({item["window_line"] for item in result["candidates"]}, {5, 6})

    def test_fixed_clock_context_is_marked_not_treated_as_a_defect(self):
        source = """\
from datetime import datetime, timedelta
from tests._base import fixed_clock

with fixed_clock(datetime(2026, 2, 18, 10, 0)):
    cutoff = datetime.now() - timedelta(days=7)
"""

        result = scanner.scan_source(source, "fixed_clock.py")

        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertTrue(candidate["fixed_clock_context"])
        self.assertEqual(candidate["classification"], "candidate; fixed_clock context")
        self.assertIn("fixed_clock context detected", candidate["basis"])


    def test_fixed_clock_alias_is_recognized_as_controlled_context(self):
        source = """\
from datetime import datetime, timedelta
from tests._base import fixed_clock as clock

with clock(datetime(2026, 2, 18, 10, 0)):
    historical = datetime(2024, 2, 18)
    cutoff = datetime.now() - timedelta(days=7)
"""

        result = scanner.scan_source(source, "fixed_clock_alias.py")

        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertTrue(candidate["fixed_clock_context"])
        self.assertEqual(candidate["classification"], "candidate; fixed_clock context")

    def test_symlink_loop_is_reported_as_input_error_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            loop = root / "loop"
            loop.symlink_to(loop, target_is_directory=True)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = scanner.main([str(loop / "nested.py")])

        self.assertNotEqual(exit_code, 0)
        self.assertIn("输入错误", output.getvalue())

    def test_empty_source_collection_is_reported_as_nonzero_input_error(self):
        result = scanner.scan_sources([])

        self.assertEqual(result["files_scanned"], 0)
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["parse_error_count"], 0)
        self.assertEqual(result["input_error_count"], 1)
        self.assertEqual(result["candidates"], [])

    def test_syntax_error_is_returned_and_not_counted_as_pass(self):
        result = scanner.scan_source("cutoff = datetime.now(\n", "broken.py")

        self.assertIsNotNone(result["error"])
        self.assertTrue(result["error"].startswith("SyntaxError:"))
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(scanner.scan_sources([("broken.py", "cutoff = datetime.now(\n")])["parse_error_count"], 1)

    def test_report_prints_candidate_count_and_parse_errors(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = scanner.report(
                [
                    ("sample.py", ("from datetime import datetime, timedelta\n"
                                   "date = datetime(2024, 1, 1)\n"
                                   "cutoff = datetime.now() - timedelta(days=3)\n")),
                    ("broken.py", "value = (\n"),
                ]
            )

        text = output.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertIn("候选数量：1", text)
        self.assertIn("解析错误：1", text)
        self.assertIn("sample.py:2", text)
        self.assertIn("broken.py", text)
    def test_structured_results_use_relative_paths_and_date_values_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            nested = root / "nested"
            nested.mkdir()
            path = nested / "sample.py"
            path.write_text(
                "from datetime import datetime, timedelta\n"
                "historical = datetime(2024, 2, 18)\n"
                "cutoff = datetime.now() - timedelta(days=3)\n",
                encoding="utf-8",
            )

            result = scanner.scan_paths([root])
            rendered = str(result)

        self.assertEqual(result["results"][0]["file"], "nested/sample.py")
        self.assertEqual(result["results"][0]["date_literals"][0]["date"], "2024-02-18")
        self.assertNotIn("text", result["results"][0]["date_literals"][0])
        self.assertNotIn(str(root), rendered)
        self.assertNotIn("datetime(2024, 2, 18)", rendered)

    def test_invalid_utf8_is_an_input_error_and_report_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            path = root / "invalid.py"
            path.write_bytes(b"value = '\xff'\n")

            result = scanner.scan_paths([root])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = scanner.report([root])

        self.assertNotEqual(exit_code, 0)
        self.assertEqual(result["files_scanned"], 0)
        self.assertEqual(result["input_error_count"], 1)
        self.assertIn("UTF-8", output.getvalue())
        self.assertNotIn(str(root), output.getvalue())

    def test_normalized_duplicate_paths_are_scanned_once_and_display_relative(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            path = root / "sample.py"
            path.write_text("value = 1\n", encoding="utf-8")

            result = scanner.scan_paths([path, root / "." / "sample.py"])

        self.assertEqual(result["files_scanned"], 1)
        self.assertEqual(result["results"][0]["file"], "sample.py")

    def test_cli_main_invokes_report_and_returns_its_status(self):
        with mock.patch.object(scanner, "report", return_value=7) as report:
            self.assertEqual(scanner.main(["sample.py"]), 7)
        self.assertEqual(report.call_args.args[0], [pathlib.Path("sample.py")])

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            directory = root / "directory"
            directory.mkdir()
            unsupported = root / "unsupported.txt"
            unsupported.write_text("text", encoding="utf-8")

            result = scanner.scan_paths([directory, unsupported])

        self.assertGreaterEqual(result["input_error_count"], 2)

        for imported_name in ("time", "monotonic", "perf_counter"):
            with self.subTest(imported_name=imported_name):
                source = f"""\\
from datetime import datetime, timedelta
from time import {imported_name} as clock

class Sample:
    cutoff = clock() - timedelta(seconds=3)
    historical = datetime(2024, 2, 18)
"""

                result = scanner.scan_source(source, "class_scope.py")

                self.assertEqual(result["candidate_count"], 1)
                self.assertIn("current-time call", result["candidates"][0]["basis"])

    def test_input_errors_do_not_expose_absolute_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            missing = root / "missing.py"
            result = scanner.scan_paths([missing])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = scanner.report([missing])

        self.assertNotEqual(exit_code, 0)
        self.assertNotIn(str(root), str(result))
        self.assertNotIn(str(root), output.getvalue())
        self.assertIn("missing.py", output.getvalue())

    def test_report_rejects_mixed_path_and_source_inputs_safely(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = scanner.report([
                pathlib.Path("sample.py"),
                ("other.py", "value = 1\n"),
            ])

        text = output.getvalue()
        self.assertNotEqual(exit_code, 0)
        self.assertIn("输入错误", text)
        self.assertNotIn("sample.py", text)
        self.assertNotIn("other.py", text)
    def test_lambda_scope_does_not_crash_docstring_detection(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
make_cutoff = lambda: datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "lambda_scope.py")

        self.assertEqual(result["candidate_count"], 0)
        self.assertIsNone(result["error"])

    def test_date_and_window_must_share_the_same_minimal_scope(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)

def recent_cutoff():
    return datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "separate_scopes.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_fixed_clock_context_is_limited_to_the_containing_scope(self):
        source = """\
from datetime import datetime, timedelta
from tests._base import fixed_clock

def real_window():
    historical = datetime(2024, 2, 18)
    return datetime.now() - timedelta(days=7)

def controlled_window():
    with fixed_clock(datetime(2026, 2, 18, 10, 0)):
        historical = datetime(2024, 2, 18)
        return datetime.now() - timedelta(days=7)
"""

        result = scanner.scan_source(source, "scoped_fixed_clock.py")

        self.assertEqual(result["candidate_count"], 2)
        by_line = {candidate["window_line"]: candidate for candidate in result["candidates"]}
        self.assertFalse(by_line[6]["fixed_clock_context"])
        self.assertTrue(by_line[11]["fixed_clock_context"])

    def test_arbitrary_now_and_today_attributes_are_not_system_clocks(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
cutoff = foo.now() - timedelta(days=30)
other = fixture.today() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "arbitrary_clock.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_datetime_and_date_import_aliases_are_resolved(self):
        source = """\
from datetime import date as CalendarDate, datetime as ClockDate, timedelta as Span

historical = CalendarDate(2024, 2, 18)
cutoff = ClockDate.today() - Span(days=30)
"""

        result = scanner.scan_source(source, "datetime_aliases.py")

        self.assertEqual(result["candidate_count"], 1)
        self.assertIn("current-time call", result["candidates"][0]["basis"])
        self.assertIn("timedelta", result["candidates"][0]["basis"])

    def test_bare_numeric_lookbacks_are_not_windows(self):
        source = """\
from datetime import datetime

historical = datetime(2024, 2, 18)
cutoff = datetime.now() - 30
window = 30
other = datetime.now() - window
"""

        result = scanner.scan_source(source, "numeric_lookback.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_cli_defaults_and_explicit_paths_return_zero(self):
        with mock.patch.object(scanner, "report", return_value=0) as report:
            self.assertEqual(scanner.main([]), 0)
            self.assertEqual(scanner.main(["tools", "tests"]), 0)
        self.assertEqual(report.call_count, 2)
        self.assertEqual(report.call_args_list[0].args[0], list(scanner.DEFAULT_PATHS))

    def test_scan_paths_with_no_inputs_reports_error(self):
        result = scanner.scan_paths([])

        self.assertEqual(result["input_error_count"], 1)
        self.assertIn("没有可扫描", result["input_errors"][0])

    def test_scan_sources_preserves_source_level_parse_errors(self):
        result = scanner.scan_sources([("broken.py", "value = (\n")])

        self.assertEqual(result["files_scanned"], 1)
        self.assertEqual(result["parse_error_count"], 1)
        self.assertEqual(result["candidates"], [])

    def test_overflowing_date_constructor_is_ignored_without_crashing(self):
        source = """\
from datetime import datetime, timedelta

historical = datetime(100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000, 1, 1)
cutoff = datetime.now() - timedelta(days=3)
"""

        result = scanner.scan_source(source, "overflow.py")

        self.assertIsNone(result["error"])
        self.assertEqual(result["date_literals"], [])
        self.assertEqual(result["candidate_count"], 0)

    def test_scan_input_error_edges_are_reported_without_private_access(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            unsupported = root / "unsupported.txt"
            unsupported.write_text("text", encoding="utf-8")
            missing = root / "missing.py"
            result = scanner.scan_paths([unsupported, missing])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = scanner.report([unsupported, missing])

        self.assertNotEqual(exit_code, 0)
        self.assertGreaterEqual(result["input_error_count"], 2)
        self.assertIn("输入错误", output.getvalue())

        source = """\
from datetime import datetime, timedelta
from tests._base import fixed_clock

def test_scanner_fixture():
    with fixed_clock(datetime(2026, 2, 18, 10, 0)):
        historical = datetime(2024, 2, 18)
        cutoff = datetime.now() - timedelta(days=7)
"""

        result = scanner.scan_source(source, "test_fixture.py")

        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertTrue(candidate["fixed_clock_context"])
        self.assertEqual(candidate["classification"], "candidate; fixed_clock context")

    def test_module_datetime_and_time_aliases_are_detected(self):
        source = """\
import datetime as calendar
import time as timer

historical = calendar.datetime(2024, 2, 18)
cutoff = timer.monotonic() - calendar.timedelta(days=3)
"""

        result = scanner.scan_source(source, "module_aliases.py")

        self.assertEqual(result["candidate_count"], 1)
        self.assertIn("current-time call", result["candidates"][0]["basis"])

    def test_attribute_fixed_clock_date_is_controlled(self):
        source = """\
import tests._base as base

base.fixed_clock("2024-02-18")
historical = "2024-02-18"
cutoff = datetime.now() - timedelta(days=3)
"""

        result = scanner.scan_source(source, "attribute_fixed_clock.py")

        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["date_literals"], [])

    def test_duplicate_input_roots_are_deduplicated_after_collection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            sample = root / "sample.py"
            sample.write_text("x = 1\n", encoding="utf-8")
            result = scanner.scan_paths([root, sample])

        self.assertEqual(result["files_scanned"], 1)

    def test_empty_file_collection_is_reported_when_collector_returns_none(self):
        with mock.patch.object(scanner, "_python_files", return_value=([], [])):  # discipline-ok(R5): exercise collector-empty safety branch
            result = scanner.scan_paths([pathlib.Path("unused")])

        self.assertEqual(result["input_error_count"], 1)
        self.assertIn("没有可扫描", result["input_errors"][0])


    def test_same_real_file_from_two_roots_is_scanned_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary).resolve()
            sample = root / "sample.py"
            sample.write_text("x = 1\n", encoding="utf-8")
            alias_root = root / "alias"
            alias_root.symlink_to(root, target_is_directory=True)
            with mock.patch.object(scanner, "_has_symlink_component", return_value=False):
                result = scanner.scan_paths([root, alias_root])

        self.assertEqual(result["files_scanned"], 1)

    def test_module_entrypoint_runs_as_a_subprocess(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        completed = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "date_window_scan.py"), "--help"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0)
        self.assertIn("只读找出", completed.stdout)

    def test_module_entrypoint_executes_main_exit_path(self):
        old_argv = sys.argv[:]
        try:
            sys.argv = [str(ROOT / "tools" / "date_window_scan.py"), "--help"]
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(ROOT / "tools" / "date_window_scan.py"), run_name="__main__")
        finally:
            sys.argv = old_argv
        self.assertEqual(raised.exception.code, 0)
    def test_safe_relative_path_falls_back_for_external_path_and_parent_chain_gap(self):
        base = pathlib.Path("/private/base")
        external = pathlib.Path("/private/external/sample.py")
        self.assertEqual(scanner._safe_relative_path(external, base), "sample.py")  # discipline-ok(R5): 验证绝对路径脱敏回退
        scope = ast.parse("def f():\n    return now + 1\n").body[0]
        name = scope.body[0].value.left
        self.assertIsInstance(name, ast.Name)
        container = scanner._window_container(scope, id(name))  # discipline-ok(R5): 检查非比较表达式不触发跨作用域关联
        self.assertIsNone(container)
        with mock.patch.object(scanner, "_walk_scope", side_effect=(iter(()), iter((name,)))):
            self.assertIsNone(scanner._window_container(scope, id(name)))  # discipline-ok(R5): 覆盖断裂父链防御返回

        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            left = base / "left" / "same.py"
            right = base / "right" / "same.py"
            left.parent.mkdir()
            right.parent.mkdir()
            left.write_text("x = 1\n", encoding="utf-8")
            right.write_text("x = 1\n", encoding="utf-8")

            labels = scanner._display_path_map([left, right], [])  # discipline-ok(R5): 覆盖无输入根的安全标签冲突分支

        self.assertNotEqual(labels[left], labels[right])
        self.assertNotIn(str(base), labels[left])
        self.assertNotIn(str(base), labels[right])

    def test_window_without_parent_chain_does_not_create_cross_scope_candidate(self):
        module_dates = {"START": [{"line": 1, "date": "2024-02-18", "kind": "constructor"}]}
        scope = ast.parse("def f():\n    return START < now\n").body[0]
        window = {"node_id": -1, "line": 2, "basis": ["current-time call"], "fixed_clock_context": False}

        self.assertEqual(scanner._module_date_loads_near_window(scope, module_dates, [window]), [])  # discipline-ok(R5): 构造缺失节点验证防御分支

    def test_multiple_same_named_root_labels_are_disambiguated(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            first = base / "one" / "src"
            second = base / "two" / "src"
            first.mkdir(parents=True)
            second.mkdir(parents=True)
            left = first / "a.py"
            right = second / "a.py"
            left.write_text("x = 1\n", encoding="utf-8")
            right.write_text("x = 1\n", encoding="utf-8")

            labels = scanner._display_path_map([left, right], [first, second])  # discipline-ok(R5): 覆盖同名输入根的标签分支

        self.assertNotEqual(labels[left], labels[right])
        self.assertTrue(labels[left].startswith("src-"))
        self.assertTrue(labels[right].startswith("src-"))

    def test_datetime_module_alias_detects_constructor_and_window(self):
        source = """\
import datetime as dt

historical = dt.datetime(2024, 2, 18)
cutoff = dt.datetime.now() - dt.timedelta(days=30)
"""

        result = scanner.scan_source(source, "module_datetime_alias.py")

        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["date_line"], 3)
        self.assertEqual(candidate["window_line"], 4)

    def test_module_date_load_must_share_the_window_expression(self):
        source = """\\
from datetime import datetime, timedelta

START = datetime(2024, 2, 18)


def recent_window():
    log(START)
    return datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "unrelated_module_date.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_module_date_log_in_same_return_does_not_create_candidate(self):
        source = """\\
from datetime import datetime, timedelta

START = datetime(2024, 2, 18)


def recent_window():
    return log(START), datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "same_statement_log.py")

        self.assertEqual(result["candidate_count"], 0)

    def test_function_window_reports_loaded_module_date_as_low_confidence(self):
        source = """\\
from datetime import datetime, timedelta

START = datetime(2024, 2, 18)


def recent_window():
    return START < datetime.now() - timedelta(days=30)
"""

        result = scanner.scan_source(source, "module_constant.py")

        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["date_line"], 4)
        self.assertEqual(candidate["window_line"], 8)
        self.assertIn("low confidence", candidate["basis"])
        self.assertEqual(candidate["classification"], "candidate; low confidence cross-scope")

    def test_explicit_same_basename_inputs_get_distinct_relative_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            first = base / "first" / "sample.py"
            second = base / "second" / "sample.py"
            first.parent.mkdir()
            second.parent.mkdir()
            source = """\\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
cutoff = datetime.now() - timedelta(days=3)
"""
            first.write_text(source, encoding="utf-8")
            second.write_text(source, encoding="utf-8")

            result = scanner.scan_paths([first, second])

        self.assertEqual(
            {item["file"] for item in result["results"]},
            {"first/sample.py", "second/sample.py"},
        )
        self.assertEqual(
            {candidate["file"] for candidate in result["candidates"]},
            {"first/sample.py", "second/sample.py"},
        )

    def test_same_named_explicit_parent_dirs_remain_distinguishable(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            first = base / "first" / "common" / "sample.py"
            second = base / "second" / "common" / "sample.py"
            first.parent.mkdir(parents=True)
            second.parent.mkdir(parents=True)
            first.write_text("value = 1\n", encoding="utf-8")
            second.write_text("value = 2\n", encoding="utf-8")

            result = scanner.scan_paths([first, second])

        labels = [item["file"] for item in result["results"]]
        self.assertEqual(len(set(labels)), 2)
        self.assertNotIn(str(base), str(result))

    def test_mixed_directory_and_explicit_file_inputs_keep_labels_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            directory = base / "directory"
            directory.mkdir()
            inside = directory / "sample.py"
            outside = base / "other" / "sample.py"
            outside.parent.mkdir()
            source = """\\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
cutoff = datetime.now() - timedelta(days=3)
"""
            inside.write_text(source, encoding="utf-8")
            outside.write_text(source, encoding="utf-8")

            result = scanner.scan_paths([directory, outside])

        self.assertEqual(
            {item["file"] for item in result["results"]},
            {"sample.py", "other/sample.py"},
        )
        self.assertEqual(
            {candidate["file"] for candidate in result["candidates"]},
            {"sample.py", "other/sample.py"},
        )

    def test_multiple_scan_roots_keep_root_labels_for_duplicate_filenames(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = pathlib.Path(temporary).resolve()
            tools_root = base / "tools"
            tests_root = base / "tests"
            tools_root.mkdir()
            tests_root.mkdir()
            source = """\\
from datetime import datetime, timedelta

historical = datetime(2024, 2, 18)
cutoff = datetime.now() - timedelta(days=3)
"""
            (tools_root / "sample.py").write_text(source, encoding="utf-8")
            (tests_root / "sample.py").write_text(source, encoding="utf-8")

            result = scanner.scan_paths([tools_root, tests_root])

        self.assertEqual(
            {item["file"] for item in result["results"]},
            {"tools/sample.py", "tests/sample.py"},
        )
        self.assertEqual(
            {candidate["file"] for candidate in result["candidates"]},
            {"tools/sample.py", "tests/sample.py"},
        )


if __name__ == "__main__":
    unittest.main()
