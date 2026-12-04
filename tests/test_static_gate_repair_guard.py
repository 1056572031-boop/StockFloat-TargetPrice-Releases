# -*- coding: utf-8 -*-
"""静态闸门的新守卫：PyQt6 存根修复失败时，闸门必须失败（改动覆盖率门禁要求）。

背景：PyQt6 6.12.0 的 QtGui.pyi / QtDBus.pyi 有 19 处非法 PEP 570 写法，mypy 遇到
即 exit=2 终止。`run_mypy()` 因此在调用 mypy 之前先跑 tools/repair_pyqt6_stubs.py。
这里钉住两条不变式：
  1. 修复脚本失败 → 抛 RuntimeError（绝不让类型层"跑不起来"被当成通过）；
  2. mypy 探测（import mypy.version）本身的失败另有专门报错，不能被这条掩盖。
"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import static_gate as SG  # noqa: E402
from tests._base import SFCase  # noqa: E402


def _cp(code: int, out: str = "", err: str = ""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class HolidayCalendarReminder(SFCase):
    def test_reminder_warns_without_changing_gate_exit_code(self):
        with mock.patch("sf_calendar.holiday_table_reminder",
                        return_value="请补 2028 年的 A 股休市表"), \
                mock.patch.object(SG, "collect", return_value=({}, {}, "")), \
                mock.patch.object(SG, "load_baseline", return_value={"counts": {}, "total": 0}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(SG.main([]), 0)
        self.assertIn("WARNING: 请补 2028 年的 A 股休市表", output.getvalue())

    def test_reminder_failure_is_non_blocking(self):
        with mock.patch("sf_calendar.holiday_table_reminder", side_effect=OSError("clock")), \
                mock.patch.object(SG, "collect", return_value=({}, {}, "")), \
                mock.patch.object(SG, "load_baseline", return_value={"counts": {}, "total": 0}):
            self.assertEqual(SG.main([]), 0)


class RepairGuardTest(SFCase):
    def test_ruff_hard_excludes_qoder_worktrees(self):
        """并行工作树是外部现场，不能被主树静态门禁扫描。"""
        calls = []

        def fake_run(cmd, cwd=None):
            calls.append(list(cmd))
            return _cp(0)

        with mock.patch.object(SG, "_run", side_effect=fake_run):
            SG.run_ruff_hard()

        command = calls[0]
        self.assertIn("--exclude", command)
        pairs = list(zip(command, command[1:]))
        self.assertIn(("--exclude", ".qoder"), pairs)

        calls = []

        def fake_run(cmd, cwd=None):
            calls.append(list(cmd))
            joined = " ".join(str(c) for c in cmd)
            if "import mypy.version" in joined:       # 前置探测：mypy 可导入
                return _cp(0)
            if "repair_pyqt6_stubs.py" in joined:     # 修复脚本：模拟失败
                return _cp(3, err="boom: stub still invalid")
            raise AssertionError("mypy 不应在修复失败后继续执行")

        with mock.patch.object(SG, "_run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as ctx:
                SG.run_mypy()

        msg = str(ctx.exception)
        self.assertIn("存根修复", msg)
        self.assertIn("boom", msg)
        # 顺序不变式：先探测 mypy，再修存根，失败即止
        self.assertTrue(any("import mypy.version" in " ".join(c) for c in calls))
        self.assertTrue(any("repair_pyqt6_stubs.py" in " ".join(c) for c in calls))

    def test_repair_failure_aborts_the_gate(self):
        calls = []

        def fake_run(cmd, cwd=None):
            calls.append(list(cmd))
            joined = " ".join(str(c) for c in cmd)
            if "import mypy.version" in joined:       # 前置探测：mypy 可导入
                return _cp(0)
            if "repair_pyqt6_stubs.py" in joined:     # 修复脚本：模拟失败
                return _cp(3, err="boom: stub still invalid")
            raise AssertionError("mypy 不应在修复失败后继续执行")

        with mock.patch.object(SG, "_run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as ctx:
                SG.run_mypy()

        msg = str(ctx.exception)
        self.assertIn("存根修复", msg)
        self.assertIn("boom", msg)
        # 顺序不变式：先探测 mypy，再修存根，失败即止
        self.assertTrue(any("import mypy.version" in " ".join(c) for c in calls))
        self.assertTrue(any("repair_pyqt6_stubs.py" in " ".join(c) for c in calls))

    @staticmethod
    def _relative_paths(paths):
        return {path.relative_to(SG.ROOT).as_posix() for path in paths}

    def _expected_mypy_paths(self):
        tool_files = {
            path for path in (SG.ROOT / "tools").glob("*.py")
            if path.name not in SG.PRODUCT_SKIP
        }
        service_files = set((SG.ROOT / "services").rglob("*.py"))
        return self._relative_paths(
            set(SG.product_files()) | tool_files | service_files
        )

    def _assert_exact_mypy_scope(self, paths):
        self.assertSetEqual(self._relative_paths(paths), self._expected_mypy_paths())

    def test_mypy_scope_exactly_matches_product_tools_and_services(self):
        """mypy 输入必须等于产品根、tools/ 与 services/ 文件的完整并集。"""
        self._assert_exact_mypy_scope(SG.mypy_files())

    def test_mypy_scope_service_expectation_is_independent_of_static_tool_files(self):
        """服务文件期望集合不能与生产枚举 helper 共享，否则漏扫无法被发现。"""
        service_files = set((SG.ROOT / "services").rglob("*.py"))
        self.assertTrue(service_files)
        with mock.patch.object(SG, "static_tool_files", return_value=[]):
            with self.assertRaises(AssertionError):
                self._assert_exact_mypy_scope(SG.mypy_files())

    def test_mypy_scope_rejects_a_missing_tool_or_service_file(self):
        """集合守卫必须拒绝漏掉任何一个 tools/ 或 services/ 文件。"""
        actual = SG.mypy_files()
        for directory in ("tools", "services"):
            omitted = next(
                path for path in actual
                if path.relative_to(SG.ROOT).parts[0] == directory
            )
            with self.subTest(directory=directory, omitted=omitted.name):
                with self.assertRaises(AssertionError):
                    self._assert_exact_mypy_scope(
                        [path for path in actual if path != omitted]
                    )

    def test_mypy_scope_explicitly_excludes_non_target_directories(self):
        """mypy 范围不应意外吸收测试、缓存或构建产物目录。"""
        relative_paths = self._relative_paths(SG.mypy_files())
        for directory in ("tests", "backups", "build", "dist", "node_modules", ".venv", ".qoder"):
            with self.subTest(directory=directory):
                self.assertFalse(any(path.split("/", 1)[0] == directory
                                     for path in relative_paths))

    def test_static_gate_docstring_matches_mypy_scope(self):
        """文档必须准确说明完整 mypy 作用域及显式排除目录。"""
        import inspect

        doc = inspect.getdoc(SG) or ""
        self.assertRegex(doc, r"(?s:mypy.*产品根模块.*tools/.*services/|"
                         r"mypy.*产品根模块.*services/.*tools/)")
        self.assertNotRegex(doc, r"不跑[^。\n]*(?:tools/|services/)")
        for directory in ("tests/", "backups/", "build/", "dist/", "node_modules/", ".venv/", ".qoder/"):
            with self.subTest(directory=directory):
                self.assertIn(directory, doc)

    def test_mypy_files_docstring_matches_exact_input_scope(self):
        """mypy_files 文档必须准确说明产品、工具、服务输入及排除范围。"""
        import inspect

        doc = inspect.getdoc(SG.mypy_files) or ""
        self.assertRegex(doc, r"产品根模块、tools/\*\.py、services/\*\*/\*\.py")
        self.assertIn("tests/ 不在该调用中", doc)
        for directory in ("backups/", "build/", "dist/", "node_modules/", ".venv/"):
            with self.subTest(directory=directory):
                self.assertIn(directory, doc)

    def test_mypy_uses_explicit_package_bases_for_tools_package(self):
        calls = []

        def fake_run(cmd, cwd=None):
            calls.append(list(cmd))
            joined = " ".join(str(c) for c in cmd)
            if "import mypy.version" in joined:
                return _cp(0)
            if "repair_pyqt6_stubs.py" in joined:
                return _cp(0)
            if "-m mypy" in joined:
                self.assertIn("--explicit-package-bases", cmd)
                return _cp(0)
            raise AssertionError("unexpected static gate command")

        with mock.patch.object(SG, "_run", side_effect=fake_run):
            SG.run_mypy()


if __name__ == "__main__":
    unittest.main()
