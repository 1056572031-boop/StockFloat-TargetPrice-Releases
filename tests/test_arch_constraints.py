# -*- coding: utf-8 -*-
"""架构级约束关卡（AGENTS.md 第 6 节第 2 条指定的落点）。

这里放的是"守的不是某个功能、而是整仓书写纪律"的用例。之所以允许它读源码/AST
（平时禁止源码串断言），是因为**守的东西只能用这种方式守**：

  本文件未定义名关卡 —— 防的是"某功能从写下起一次也没执行过"。
  产品里有 206 处 `except …: pass`（2026-09-24 盘点），NameError 会被静默吞掉。
  真实事故：`stock_float_window._raise_tool_window` 裸调未导入的 `_objc_deps`，
  工具窗层级提升潜伏几十个版本从未生效（v1.4.29 复核发现并修复）。
"""
import ast
import importlib.util
import json
import os
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


def _load_architecture_increment_gate():
    spec = importlib.util.spec_from_file_location(
        "architecture_increment_gate", ROOT / "tools" / "architecture_increment_gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

import undefined_name_scan as U     # noqa: E402

try:
    from _base import SFCase                     # noqa: E402
except ImportError:                              # 以包形式被 discover 导入时
    from tests._base import SFCase               # noqa: E402


def _product_files():
    return sorted(p for p in ROOT.glob("*.py") if p.name not in U.PRODUCT_SKIP)


def _helper_files():
    """tools/ 与 tests/ 下的一级 .py（不含 tools/archive/，那是历史专项脚本）。

    为什么单独列：这两个目录**从来没进过扫描范围**（2026-09-24 实测），
    而出过"核验器说假话""探针把累计值当单场景"这类事故的恰好是 tools/。
    不扫它们，等于给最容易自欺的那一层留了盲区。
    """
    return sorted(list((ROOT / "tools").glob("*.py"))
                  + list((ROOT / "tests").glob("*.py")))


class TestNoUndefinedNamesInProductModules(unittest.TestCase):
    """产品模块里不允许出现"本文件从没绑定过"的名字。"""

    def test_scan_finds_nothing(self):
        bad = []
        for path in _product_files():
            r = U.analyze(path.name, path.read_text(encoding="utf-8", errors="replace"))
            if r["error"]:
                bad.append("%s 解析失败：%s" % (r["file"], r["error"]))
            for h in r["hits"]:
                bad.append("%s:%d 用了未定义的名字 %s" % (r["file"], h["line"], h["name"]))
        self.assertEqual(
            bad, [],
            "未定义名会被同文件里的 `except Exception: pass` 静默吞掉，"
            "功能就永久失效而没人知道（历史上真发生过）：\n  " + "\n  ".join(bad))

    def test_tools_and_tests_have_no_undefined_names(self):
        """盲区补齐：tools/ 与 tests/ 同样不许有未定义名。

        这两处的 .py 大多在**给人报结论**（核验器、探针、发布工具），本身写错名字
        时症状是"报了一切正常"，比产品里少一个功能更难发现。
        """
        files = _helper_files()
        self.assertGreater(len(files), 50,
                           "只取到 %d 个 tools/tests 文件，扫描范围疑似失效" % len(files))
        bad = []
        for path in files:
            r = U.analyze(path.name, path.read_text(encoding="utf-8", errors="replace"))
            if r["error"]:
                bad.append("%s 解析失败：%s" % (r["file"], r["error"]))
            for h in r["hits"]:
                bad.append("%s:%d 用了未定义的名字 %s" % (r["file"], h["line"], h["name"]))
        self.assertEqual(bad, [], "tools/tests 出现未定义名：\n  " + "\n  ".join(bad))

    def test_scanner_itself_still_detects_a_planted_name(self):
        """变异自检：种一个未定义名，扫描器必须报出来。

        没有这条，上面的关卡哪天退化成"永远通过"也不会有人发现 —— 本工程为
        "一个永不失败的检查"吃过好几次亏（见 tools/verify_dmg_pyz.py 的同类教训）。
        """
        src = (
            "import os\n\n\n"
            "def guarded():\n"
            "    try:\n"
            "        return definitely_not_defined_xyz(1)\n"
            "    except Exception:\n"
            "        pass\n\n\n"
            "def ok():\n"
            "    return os.sep\n"
        )
        r = U.analyze("planted.py", src)
        names = [h["name"] for h in r["hits"]]
        self.assertIn("definitely_not_defined_xyz", names,
                      "扫描器没抓到故意种的未定义名 → 关卡已失效")
        self.assertNotIn("os", names, "把已导入的名字误报成未定义，会淹没真信号")

    def test_scanner_understands_common_binding_forms(self):
        """常见绑定形式不能误报（误报多了，真信号就没人看了）。"""
        src = (
            "import a.b as ab\n"
            "from typing import List\n"
            "CONST = 1\n"
            "PAIR: tuple = (1, 2)\n"
            "def f(x, *args, k=2, **kw):\n"
            "    for i in range(3):\n"
            "        with open('p') as fh:\n"
            "            data = [y * i for y in ab.values()]\n"
            "    try:\n"
            "        pass\n"
            "    except ValueError as e:\n"
            "        data = str(e)\n"
            "    global GLOBAL_WRITTEN\n"
            "    lambda z: z + CONST\n"
            "    return data, kw, List, fh, GLOBAL_WRITTEN\n"
        )
        r = U.analyze("forms.py", src)
        self.assertEqual([h["name"] for h in r["hits"]], [],
                         "误报清单：%s" % r["hits"])


class TestArchitectureContractRegistration(SFCase):
    """架构规则必须有机器可读登记，避免新增功能只靠口头约定。

    这是形状契约而非产品行为断言：状态所有权和诊断出口需要在新增功能进入
    主窗口前被明确登记；用 AST 检查登记的公开入口，避免启动 Qt/线程产生副作用。
    """

    @property
    def contract(self):
        if os.environ.get("SF_PUBLIC_REGRESSION") == "1":
            self.skipTest("公开快照不含内部 docs/agents/architecture_contract.json；架构契约登记仅在私有源树核验")
        path = ROOT / "docs" / "agents" / "architecture_contract.json"
        self.assertTrue(path.is_file(),
                        "新增功能的状态所有权与诊断出口必须登记在 architecture_contract.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_architecture_contract_file_is_present(self):
        self.assertIsInstance(self.contract, dict)

    def test_contract_declares_the_four_required_rules(self):
        rules = self.contract.get("rules")
        self.assertEqual(
            set(rules or {}),
            {"integration", "state_ownership", "window_budget", "diagnostics", "increment_gate"},
            "架构登记必须覆盖接入、状态所有权、主窗口预算、诊断接口四类规则",
        )

    def test_each_state_entry_has_one_owner_and_diagnostic_port(self):
        states = self.contract.get("state_owners")
        self.assertIsInstance(states, list)
        self.assertGreater(len(states), 0, "至少登记一个现有控制器状态，防止契约空表假绿")
        for entry in states:
            with self.subTest(entry=entry):
                self.assertIsInstance(entry, dict)
                for field in ("name", "owner", "write_scope", "diagnostic_port", "shutdown"):
                    self.assertIsInstance(entry.get(field), str)
                    self.assertTrue(entry[field].strip(), "状态登记字段不能为空：%s" % field)

    def test_window_lifecycle_state_is_registered(self):
        states = {entry["name"]: entry for entry in self.contract["state_owners"]}
        lifecycle = states.get("window_lifecycle_state")
        self.assertIsNotNone(
            lifecycle,
            "WindowLifecycleController 的运行/退出状态必须登记 owner、诊断出口和清理责任",
        )
        self.assertEqual(lifecycle["owner"], "sf_window_lifecycle.py:WindowLifecycleController")
        self.assertEqual(lifecycle["diagnostic_port"], "sf_window_lifecycle.py:diagnostics")
        self.assertEqual(
            lifecycle["write_scope"],
            "窗口 running、quitting 和 threads_stopped 状态；由生命周期控制器和退出接线按幂等顺序写入",
        )
        self.assertEqual(
            lifecycle["shutdown"],
            "quit() 主路径先标记 quitting，停止部分后台控制器后设置 threads_stopped，再设置 running=False；随后唤醒并等待行情/分时线程。aboutToQuit 可直接进入线程收口；重复进入跳过线程收口主体",
        )

    def test_diagnostic_capture_reads_quote_runtime_controller(self):
        """诊断应通过主窗公开端口读取线程 owner 的只读出口。"""
        capture = (ROOT / "sf_diagnostic_capture.py").read_text(encoding="utf-8")
        window = (ROOT / "stock_float_window.py").read_text(encoding="utf-8")
        self.assertIn("window.quote_runtime_diagnostics()", capture)
        self.assertNotIn("window._quote_runtime", capture)
        self.assertIn("def quote_runtime_diagnostics(self):", window)
        self.assertIn("return self._quote_runtime.diagnostics()", window)
        self.assertNotIn('getattr(window, "_quote_thread"', capture)
        self.assertNotIn('getattr(window, "_minute_thread"', capture)

    def test_diagnostic_capture_preserves_false_thread_fallback(self):
        """线程 owner 诊断异常时，字段仍应保持旧实现的 False 兜底。"""
        source = (ROOT / "sf_diagnostic_capture.py").read_text(encoding="utf-8")
        self.assertIn(
            '"quote_thread_alive": _field("quote_thread_alive", lambda: bool(',
            source,
        )
        self.assertIn(
            '"minute_thread_alive": _field("minute_thread_alive", lambda: bool(',
            source,
        )
        self.assertIn(
            '.get("quote_alive", False)), False)',
            source,
        )
        self.assertIn(
            '.get("minute_alive", False)), False)',
            source,
        )

    def test_glass_stability_observes_the_full_window(self):
        """稳态判据必须完整观察六拍，避免漏掉晚到的异步补正。"""
        source = (ROOT / "tests" / "_glass_child.py").read_text(encoding="utf-8")
        self.assertIn("steady_observations = 6", source)
        self.assertIn("for _ in range(steady_observations):", source)
        self.assertIn('_marker("steady_state_observations", steady_observations)', source)
        self.assertNotIn("if stable_passes >= 3:\n                break", source)

    def test_diagnostic_ports_are_real_public_definitions(self):
        for entry in self.contract["state_owners"]:
            module_name, separator, symbol = entry["diagnostic_port"].partition(":")
            with self.subTest(port=entry["diagnostic_port"]):
                self.assertTrue(separator, "诊断出口必须写成 module.py:symbol")
                source = (ROOT / module_name).read_text(encoding="utf-8")
                tree = ast.parse(source, filename=module_name)
                names = {
                    node.name for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                }
                self.assertIn(symbol, names,
                              "登记的诊断出口不存在：%s" % entry["diagnostic_port"])

    def test_window_budget_has_explicit_allowed_and_reviewed_changes(self):
        budget = self.contract["rules"]["window_budget"]
        self.assertEqual(set(budget), {"allowed", "requires_review", "forbidden"})
        for category in budget.values():
            self.assertIsInstance(category, list)
            self.assertTrue(category, "主窗口预算类别不能为空")

    def test_increment_gate_rejects_new_architecture_violations(self):
        gate = _load_architecture_increment_gate()
        findings = gate.scan_repo(ROOT, "HEAD")
        self.assertEqual(
            findings, [],
            "当前相对 HEAD 的新增代码违反架构接入规则：\n  "
            + "\n  ".join(
                "%s:%d %s %s" % (item.path, item.line, item.rule, item.message)
                for item in findings
            ),
        )


class TestProductModulesStillParse(unittest.TestCase):
    """关卡的前提：产品模块都能被 AST 解析（解析失败会被静默跳过 = 漏网）。"""

    def test_all_parse(self):
        skipped = []
        for path in _product_files():
            try:
                ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError as exc:
                skipped.append("%s: %s" % (path.name, exc))
        self.assertEqual(skipped, [], "有产品模块解析失败，扫描关卡对它无效")


class TestGapClockClosesOnlyOnConfirmedHealth(SFCase):
    """空窗计时器只许在"这一拍体检全过"那条早退路上结表。

    为什么必须用位置断言（AGENTS §6 第 2 条要求写清"守的是什么、为什么不能用行为断言"）：
    要守的事实是**结表这件事发生在哪条支路**。写成行为断言就得把 `_force_top` 的纠正
    分支整条跑起来（setLevel_ / CATransaction / orderFront / 逐个属性写），那等于为了
    测一个位置，把被测逻辑连同原生窗口协议一起搬进测试里重抄一遍；而"把 `_note_gap_closed()`
    挪到纠正分支"这种改法在行为上依然能让所有可调用判据全绿 —— 实测种过这一处，
    tests/test_diagnostics_payload.py 当时一条都没红。
    时长被提前结掉的后果不是数字小一点，而是**方向相反**：一场始终没修好的空窗会被
    记成"某次纠正之后恢复了"，而用户看到的是一直只剩背景。
    """

    def test_single_close_site_inside_the_healthy_early_return(self):
        src = (pathlib.Path(__file__).resolve().parents[1] / "sf_glass.py").read_text(
            encoding="utf-8")
        lines = src.splitlines()
        closes = [i for i, line in enumerate(lines) if "_note_gap_closed()" in line]
        self.assertEqual(len(closes), 1,
                         "结表点必须只有一处，当前 %d 处：%s" % (
                             len(closes), [lines[i].strip() for i in closes]))
        window = "\n".join(lines[max(0, closes[0] - 8):closes[0]])
        self.assertIn("if not space_changed and fault is None:", window,
                      "唯一的结表点不在「体检全过」那条早退路上；"
                      "纠正动作之后不许结表，那时还没证明用户看得见内容")
        after = lines[closes[0] + 1].strip() if closes[0] + 1 < len(lines) else ""
        self.assertTrue(after.startswith("return"),
                        "结表之后必须立刻退出这一拍：继续往下走就是去做纠正动作，"
                        "而那一刻的健康状态还没有被证明过")

    def test_open_site_is_inside_the_rate_limited_retop_log(self):
        """起表必须长在 `_log_retop` 里 —— 那才是"检出一条失效"的唯一入口。

        写在别处（例如每次 `orderFront`）会把「我动了手」当成「出事了」，计时器于是
        永远在开合之间抖动，量不出任何一场真实的空窗。
        """
        src = (pathlib.Path(__file__).resolve().parents[1] / "sf_glass.py").read_text(
            encoding="utf-8")
        lines = src.splitlines()
        opens = [i for i, line in enumerate(lines) if "_note_gap_open(" in line
                 and not line.strip().startswith("def ")]
        self.assertEqual(len(opens), 1, "起表点必须只有一处")
        # 从起表那一行**往上找最近的 def**，而不是取固定行数的窗口：
        # `_log_retop` 的 docstring 有二十几行，窗口一窄就会看漏（本条判据第一次就
        # 是这样误红的 —— 锁位置的工具自己得先站得住）。
        enclosing = next((lines[j].strip() for j in range(opens[0] - 1, -1, -1)
                          if lines[j].lstrip().startswith("def ")), "")
        self.assertIn("def _log_retop", enclosing,
                      "起表没跟着留痕走：那条失效不会有时长记录")


class TestNoNewSilentSwallowOnHotPaths(unittest.TestCase):
    """棘轮：热路径/功能入口上"纯 `except …: pass`"的数量只许降、不许升。

    为什么不是"全部清零"：2026-09-24 盘点产品里有 206 处静默兜异常，其中不少是
    **刻意**的（关窗时 orderOut、`queue.Empty` 这类正常控制流、绘制安全网已有自己的
    日志）。v1.4.30 已给 28 处"失败=用户看得见功能没了"的站点接上
    `sf_logging.log_swallow`（日志里固定带 SWALLOWED 前缀，一句 grep 就能问
    "现在还有没有功能在静默失效"）。本关卡守的是**别再新增盲区**。

    下界怎么降：把某个函数里的 `pass` 换成 `log_swallow(...)` 后，同步把
    BASELINE 调小；只降不升。
    """

    HOT = ("mouse", "key", "paint", "wheel", "enter", "leave", "context", "drop",
           "_anim_tick", "_poll", "_dot_tick", "_flash", "_rainbow", "_force_top",
           "_reassert_top", "_sync_glass", "_set_glass", "_glass_mask",
           "_snap_to_edge", "_toggle_chart", "_open_", "_close_", "_apply_quote",
           "_show_", "_start_", "_raise_", "_place_panel", "_move_near",
           "_restore_window", "_minimize", "_quit", "_save_", "_after_save",
           "_editor", "_panel", "_update_target", "_auto_width", "_fetch_")
    BASELINE = 21

    def _count(self):
        n = 0
        detail = []
        for path in _product_files():
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not fn.name.startswith(self.HOT):
                    continue
                for node in ast.walk(fn):
                    if isinstance(node, ast.ExceptHandler) and len(node.body) == 1 \
                            and isinstance(node.body[0], ast.Pass):
                        n += 1
                        detail.append("%s:%d %s()" % (path.name, node.lineno, fn.name))
        return n, detail

    def test_hot_path_silence_does_not_grow(self):
        n, detail = self._count()
        self.assertLessEqual(
            n, self.BASELINE,
            "热路径新增静默兜异常（会把 NameError 一起吞掉，功能可永久静默失效）。"
            "请改用 sf_logging.log_swallow(模块.函数, exc)：\n  "
            + "\n  ".join(detail))

    def test_log_swallow_is_greppable(self):
        """日志前缀是这条链路的**唯一用法**：grep SWALLOWED 就能问"还有没有功能在静默失效"。"""
        import sf_logging
        import tempfile
        tmp = pathlib.Path(tempfile.mkdtemp()) / "swallow.log"
        old = sf_logging.LOG_PATH
        try:
            sf_logging.LOG_PATH = str(tmp)
            sf_logging.reset_log_throttle()
            sf_logging.log_swallow("mod.func", NameError("name '_objc_deps' is not defined"))
        finally:
            sf_logging.LOG_PATH = old
        text = tmp.read_text(encoding="utf-8")
        self.assertIn("SWALLOWED mod.func", text)
        self.assertIn("_objc_deps", text)


class TestNoNewSilentSwallowAnywhere(unittest.TestCase):
    """棘轮：**全量**（含非热路径）"纯 `except …: pass`"只降不升。

    为什么在热路径白名单之外还要再加一条：热路径那份 HOT 前缀清单只盖住了
    49 处里的 21 处，剩下的都在它管不到的地方。而"新增盲区"恰恰是从这些
    没人盯的函数里长出来的 —— 本仓为 `_objc_deps`（工具窗抬层）、`bottom_rows`
    （底部宽度自适应）各潜伏了几十个版本，症状都是"功能一次也没生效过"。

    基线 179 = 2026-09-24 用 AST 实测的产品模块总数（`len(body)==1 and Pass`）。
    这不表示 179 处都合理：清理类（关窗 orderOut）、正常控制流（queue.Empty）、
    已有专用日志/计数器的可以留着，但**新增一条就得先说清为什么**。
    下界怎么降：换成 `sf_logging.log_swallow(模块.函数, exc)` 后同步调小 BASELINE。

    178 → 179 这一条是谁、为什么（v1.4.33 加 last_failures 摘要时）：
    本关卡上线当天就逮到新增日志设施自己写了 3 处纯静默兜异常 —— 已按规矩改成
    `sf_logging.internal_faults()` 计数器留痕，只剩 `sf_logging._note_internal_failure`
    自己的那一处：它是"日志子系统本身坏了"时的最后兜底，除了忽略别无可为
    （计数都写不进去，说明解释器正在退出）。这条债务刻意记账在这里，而不是偷偷吸收。
    """

    # 按文件记，不给全仓总数（复核第 9 项改的）：
    # 只有一个总数基线时，stock_float_window 那 76 处会替所有文件挡额度 ——
    # 在 target_panel 新加一处静默兜异常，总数上完全看不出来。
    BASELINE = {
        "sf_bootstrap.py": 2, "sf_calendar.py": 2, "sf_config.py": 2,
        "sf_editor.py": 7, "sf_glass.py": 8, "sf_icons.py": 3,
        "sf_logging.py": 17, "sf_network.py": 7, "sf_notify.py": 3,
        "sf_quote.py": 7, "sf_runtime.py": 0, "sf_system_alert.py": 4,
        "sf_temp_sweep.py": 1, "sf_ui_render.py": 5, "sf_universe.py": 3,
        "sf_update.py": 2, "stock_float_window.py": 75, "target_panel.py": 5,
    }

    def _count(self):
        """返回 ({文件名: 纯 except…pass 条数}, 明细行)。"""
        per = {}
        detail = []
        for path in _product_files():
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            n = 0
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and len(node.body) == 1 \
                        and isinstance(node.body[0], ast.Pass):
                    n += 1
                    detail.append("%s:%d" % (path.name, node.lineno))
            per[path.name] = n
        return per, sorted(detail)

    def test_total_silence_does_not_grow(self):
        per, detail = self._count()
        worse = []
        for fname, n in sorted(per.items()):
            cap = self.BASELINE.get(fname, 0)
            if n > cap:
                worse.append("%s：基线 %d，实际 %d（新增 %d 处）"
                             % (fname, cap, n, n - cap))
        self.assertEqual(
            worse, [],
            "产品模块新增静默兜异常（按文件判，只降不升）。\n  "
            + "\n  ".join(worse)
            + "\n新增站点：" + ", ".join(detail[-12:])
            + "\n要么改成 sf_logging.log_swallow(模块.函数, exc)，要么在提交说明里"
              "写清为什么这里静默是安全的，再同步调整 BASELINE。")

    def test_baseline_is_not_comfortably_stale(self):
        """基线离实际太远时要提醒收紧：留着大额度 = 下次新增没人报警。"""
        per, _ = self._count()
        slack = sum(cap - per.get(f, 0) for f, cap in self.BASELINE.items())
        self.assertLessEqual(
            slack, 10,
            "基线比实测宽 %d 处（各文件额度攒出来的余量）—— 请把 BASELINE 调到"
            "实测值，否则后面新增 10 处以内都不会红。" % slack)

class TestReleaseFlowWiring(SFCase):
    """Formal release entry points must consume frozen safety identities."""

    @staticmethod
    def _source():
        return (ROOT / "build_release.sh").read_text(encoding="utf-8")

    def test_snapshot_receipt_output_and_state_consumption_share_derived_paths(self):
        source = self._source()
        self.assertIn('RELEASE_EVIDENCE_DIR="$(dirname "$RELEASE_STATE")"', source)
        self.assertIn('SNAPSHOT_RECEIPT="$RELEASE_EVIDENCE_DIR/public-snapshot-receipt-v${VERSION}.json"', source)
        snapshot = source.index("tools/public_release.py --regress-snapshot")
        consume = source.index("tools/release_state.py prepare-source")
        snapshot_call = source[snapshot:source.index("|| {", snapshot)]
        consume_call = source[consume:source.index("\n", consume) + 260]
        self.assertIn('--snapshot-anchor "${RELEASE_ANCHOR:-$PROJ/build/release-anchor.json}"', snapshot_call)
        self.assertIn('--evidence-out "${SNAPSHOT_RECEIPT:-$PROJ/build/public-snapshot-receipt-v${VERSION}.json}"', snapshot_call)
        self.assertIn('--snapshot-receipt "${SNAPSHOT_RECEIPT:-$PROJ/build/public-snapshot-receipt-v${VERSION}.json}"', consume_call)

    def test_publish_prepared_validates_frozen_candidate_without_rebuilding_or_rebinding(self):
        source = self._source()
        prepared_validation = source.index('tools/release_state.py validate-frozen')
        prepared_publish = source.index('tools/release_state.py begin-publish')
        self.assertIn('--stage candidate_ready', source[prepared_validation:prepared_validation + 260])
        self.assertIn('--prepared', source[prepared_publish:prepared_publish + 260])
        candidate_calls = [index for index in range(len(source))
                           if source.startswith('tools/release_state.py candidate --state', index)]
        self.assertGreaterEqual(len(candidate_calls), 2)
        self.assertIn('if [ "$USE_PREPARED" -eq 0 ]', source[candidate_calls[-1] - 100:prepared_publish])

    def test_build_release_holds_the_same_anchor_session_lock_as_resume(self):
        source = self._source()
        self.assertIn('tools/release_session.py hold-lock', source)
        self.assertIn('SESSION_LOCK_PID=', source)
        resume = (ROOT / "tools/release_resume.py").read_text(encoding="utf-8")
        self.assertIn('release_anchor.acquire_session_lock(args.root, state["anchor_id"])', resume)

    def test_real_ota_entry_has_local_binding_preflight_and_unknown_is_not_allowed(self):
        source = self._source()
        preflight = source.index('tools/release_state.py ota-preflight')
        publisher = source.index('tools/publish_update_release.py --assets')
        self.assertLess(preflight, publisher)
        self.assertIn('--state "$RELEASE_STATE"', source[preflight:publisher])
        resume = (ROOT / "tools/release_resume.py").read_text(encoding="utf-8")
        self.assertIn('import ota_protocol', resume)
        self.assertIn('ota_protocol.OtaReceiptStore', resume)

    def test_irreversible_stage_order_remains_six_zero_to_eight(self):
        source = self._source()
        positions = [source.index(marker) for marker in (
            'step_begin "6 公开资产、更新包上传并切换线上清单"',
            'step_begin "6.1 公开下载入口部署与读回"',
            'step_begin "6.2 对外安装说明"',
            'step_begin "7 推送当前分支到远端"',
            'step_begin "7.1 桌面分发目录对账"',
            'step_begin "8 最终启动复验"',
        )]
        self.assertEqual(positions, sorted(positions))


class TestReleaseChainCallsTheGate(SFCase):
    """发版链必须真的调用回归关卡，而且必须排在**不可逆动作之前**（v1.4.59 补，S7-②）。

    为什么这里允许读源码文本（AGENTS §6 第 2 条平时禁止）：守的对象是两个 bash 脚本的
    **调用与顺序**，不是任何 Python 可调用行为。把它写成行为断言只能真去跑一次发版
    （覆盖桌面 DMG、替换 /Applications、切线上 OTA 指针），代价不可接受。
    因此断言只挑**命令 token**（不挑注释措辞），改脚本里的措辞不会误报；而它挑的是
    顺序这一件真事：30 轮走查实测 build_release.sh 从头到尾没调用过 run_tests.sh，
    所有核验都排在打包之后 —— 排错位置的关卡等于没有关卡。
    """

    @staticmethod
    def _text(name):
        return (ROOT / name).read_text(encoding="utf-8")

    def test_build_release_checks_stamp_before_any_irreversible_step(self):
        s = self._text("build_release.sh")
        gate = s.find("gate_stamp.py check")
        self.assertGreater(gate, 0, "build_release.sh 不再核验关卡时间戳")
        for marker, what in (("hdiutil create", "生成 DMG"),
                             ('cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"', "替换 /Applications"),
                             ("publish_update_release.py", "切换线上 OTA 清单")):
            pos = s.find(marker)
            self.assertGreater(pos, 0, "找不到 %s，脚本结构变了，这条断言需要重新设计" % what)
            self.assertLess(gate, pos, "关卡核验排在 %s 之后 —— 那已经撤不回了" % what)

    def test_version_read_handles_interpreter_path_with_spaces(self):
        import subprocess
        import tempfile

        source = self._text("build_release.sh")
        version_line = next(line for line in source.splitlines() if line.startswith('VERSION='))
        with tempfile.TemporaryDirectory(prefix="release path ") as directory:
            interpreter = pathlib.Path(directory) / "python stub"
            interpreter.write_text("#!/bin/sh\nprintf '%s\\n' fixture-version\n")
            interpreter.chmod(0o755)
            result = subprocess.run(
                ["/bin/bash", "-c", 'set -e\n' + version_line + '\nprintf "%s" "$VERSION"'],
                env={"VENV_PY": str(interpreter), "PATH": os.environ.get("PATH", "")},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "fixture-version")

    def test_release_state_anchor_is_created_after_quality_baseline_and_before_preflight_snapshot(self):
        source = self._text("build_release.sh")
        quality = source.find('tools/quality_evidence.py validate "$QUALITY_RECORD"')
        baseline = source.find('if [ -z "${SF_RELEASE_BASELINE:-}" ]')
        preflight = source.find('PRECHECK_DIR="$(mktemp')
        snapshot = source.find('tools/public_release.py --regress-snapshot')
        init_state = source.find('tools/release_state.py prepare-open --root')
        self.assertGreater(quality, 0)
        self.assertGreater(baseline, quality)
        self.assertGreater(init_state, baseline,
                           "immutable anchor/state 必须在质量记录和发布基线校验之后创建")
        self.assertLess(init_state, preflight,
                        "anchor/state 必须早于前置核验，失败证据才能绑定本轮 anchor")
        self.assertLess(init_state, snapshot,
                        "anchor/state 必须早于公开快照回归")
        qualify = source.find('tools/release_state.py prepare-source')
        self.assertGreater(qualify, snapshot,
                           "source_open 创建后，正式资格切换仍应留在公开快照和本地 gate 之后")
        qualify_call = source[qualify:source.find("\n", qualify) + 300]
        self.assertIn("--snapshot-receipt", qualify_call,
                      "source_qualified 必须传入由公开快照生成的 receipt；不能只靠 state 推进")
        snapshot_call = source[snapshot:source.find("|| {", snapshot)]
        self.assertIn('--snapshot-anchor "${RELEASE_ANCHOR:-$PROJ/build/release-anchor.json}"', snapshot_call)
        self.assertIn('--evidence-out "${SNAPSHOT_RECEIPT:-$PROJ/build/public-snapshot-receipt-v${VERSION}.json}"', snapshot_call)

    def test_public_snapshot_failure_keeps_precreated_source_open_state(self):
        source = self._text("build_release.sh")
        init_state = source.find('tools/release_state.py init --root')
        if init_state < 0:
            init_state = source.find('tools/release_state.py prepare-open --root')
        snapshot = source.find('tools/public_release.py --regress-snapshot')
        self.assertGreater(init_state, 0)
        self.assertGreater(snapshot, init_state)
        failure = source.find("公开快照回归未通过", snapshot)
        self.assertGreater(failure, snapshot)
        self.assertIn("发布 anchor/state 初始化失败", source[init_state:snapshot])
        self.assertIn("公开快照回归未通过", source[snapshot:failure + 250])

        source = self._text("build_release.sh")
        self.assertIn('RELEASE_STATE="${SF_RELEASE_STATE:-$PROJ/build/release-state-v${VERSION}.json}"', source)
        self.assertIn('--state "$RELEASE_STATE"', source)
        self.assertIn('tools/release_state.py prepare-open --root "$PROJ" --state "$RELEASE_STATE"', source)

    def test_snapshot_regression_sits_between_preflight_and_the_stamp_gate(self):
        """公开快照回归排在前置核验之后、回归关卡之前，并且早于所有不可逆动作。

        v1.4.111 的公开 CI 在发布之后才红（测试读了快照里没有的 AGENTS.md），发布无法撤回，
        只能再发一版。把同一口径的回归提前到不可逆动作之前，红了就不移动任何产物。
        """
        s = self._text("build_release.sh")
        preflight_failed = s.find("发版前置核验未通过")
        call = s.find("tools/public_release.py --regress-snapshot")
        stamp = s.find("gate_stamp.py check")
        self.assertGreater(preflight_failed, 0)
        self.assertGreater(call, preflight_failed, "快照回归必须排在前置核验之后")
        self.assertGreater(stamp, call, "快照回归必须排在回归关卡之前")
        for marker, what in (("hdiutil create", "生成 DMG"),
                             ('cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"', "替换 /Applications"),
                             ("tools/publish_update_release.py --assets", "切换线上 OTA 清单")):
            pos = s.find(marker)
            self.assertGreater(pos, call, "快照回归排在 %s 之后 —— 那已经撤不回了" % what)

    def test_build_release_reuses_publicly_uploaded_zip_for_ota_publish(self):
        """公开发布先上传 ZIP 后，OTA 发布器必须以 resume 模式逐字节复用它。"""
        source = self._text("build_release.sh")
        public = source.find('tools/public_release.py --publish')
        ota = source.find('tools/publish_update_release.py --assets')
        self.assertGreater(public, 0)
        self.assertGreater(ota, public)
        ota_call = source[ota:source.find("\necho", ota)]
        self.assertIn("--resume", ota_call,
                      "公开发布已先上传同名 ZIP，OTA 发布必须使用 --resume 复用并读回校验")

    def test_normal_dmg_build_rechecks_final_image_through_isolated_install(self):
        """普通构建生成的最终 DMG 必须走真实挂载、隔离安装和首启冒烟。"""
        source = self._text("build_release.sh")
        create = source.find("hdiutil create")
        self.assertGreater(create, 0)
        prepared = 'tools/verify_install_paths.py --prepared-dmg "$DMG_OUT"'
        occurrences = []
        start = 0
        while True:
            found = source.find(prepared, start)
            if found < 0:
                break
            occurrences.append(found)
            start = found + 1
        self.assertGreaterEqual(len(occurrences), 2,
                                "最终 DMG 的普通构建路径缺少隔离安装与首启复验")
        self.assertGreater(occurrences[-1], create,
                           "最终 DMG 生成后必须再以 --prepared-dmg 验收")
        self.assertLess(occurrences[-1], source.find("# ---- 5) 候选 OTA 资产", create))

    def test_dmg_finderinfo_is_written_inside_writable_image_before_udzo(self):
        """FinderInfo 必须在可写卷内写入，不能只写在源目录后直接压成 UDZO。"""
        source = self._text("build_release.sh")
        writable = source.find('hdiutil create -ov -volname "Skyrocket_v${VERSION}"')
        convert = source.find("hdiutil convert")
        attach = source.find("hdiutil attach", writable)
        apply_icon = source.find("tools/apply_installer_icon.py", attach)
        detach = source.find('detach_dmg_or_fail "$DMG_RW_MNT"', apply_icon)
        self.assertGreater(writable, 0, "发布链缺少可写 HFS+ 中间镜像")
        self.assertGreater(attach, writable, "可写镜像必须先挂载")
        self.assertGreater(apply_icon, attach, "FinderInfo 必须在挂载后的卷内写入")
        self.assertGreater(detach, apply_icon, "写入后必须先卸载，避免压缩打开的卷")
        self.assertGreater(convert, detach, "最终只读 DMG 必须由写入后的中间镜像转换")
        self.assertIn('-format UDRW', source[writable:writable + 500])
        self.assertIn('-format UDZO', source[convert:convert + 180])
        writable_block = source[attach:convert]
        final_block = source[source.find('DMG_MNT="$PROJ/build/dmg_mount_$STAMP"'):source.find(
            'tools/verify_install_paths.py --prepared-dmg "$DMG_OUT"')]
        self.assertNotIn('hdiutil detach -force "$DMG_RW_MNT" >/dev/null 2>&1 || true',
                         writable_block)
        self.assertNotIn('hdiutil detach -force "$DMG_MNT" >/dev/null 2>&1 || true',
                         final_block)

    def test_dmg_detach_retries_before_refusing_with_the_mountpoint(self):
        """可写或只读卷首次卸载失败时必须重试，二次失败才保留现场并阻断。"""
        source = self._text("build_release.sh")
        helper = source.find("detach_dmg_or_fail()")
        retry = source.find('while [ "$attempt" -lt 2 ]', helper)
        detach = source.find('hdiutil detach -force "$mountpoint"', helper)
        mount_notice = source.find('挂载点保留在 ${mountpoint}', helper)
        writable = source.find('detach_dmg_or_fail "$DMG_RW_MNT"', helper)
        final = source.find('detach_dmg_or_fail "$DMG_MNT"', helper)
        self.assertGreater(helper, 0, "DMG 卸载必须集中处理重试与残留现场")
        self.assertGreater(retry, helper)
        self.assertGreater(detach, retry)
        self.assertGreater(mount_notice, detach)
        self.assertGreater(writable, helper)
        self.assertGreater(final, helper)

    def test_normal_dmg_retry_preserves_existing_output_before_convert(self):
        """同版本重试必须先移走旧 DMG，不能让 hdiutil convert 因目标存在而拒绝。"""
        source = self._text("build_release.sh")
        output = source.find('DMG_OUT="$PROJ/build/${DMG_NAME}-V${VERSION}.dmg"')
        retry = source.find('mv "$DMG_OUT" "$PREV/dmg_out_${STAMP}.dmg"', output)
        convert = source.find('hdiutil convert "$DMG_RW"', output)
        self.assertGreater(output, 0)
        self.assertGreater(retry, output,
                           "正常 DMG 路径必须在已有同名输出时保留可回退副本")
        self.assertLess(retry, convert,
                        "旧 DMG 必须在 hdiutil convert 创建同名输出之前移走")

    def test_light_dmg_fixture_uses_same_writable_roundtrip_as_release_chain(self):
        """轻量 DMG 夹具必须复现发布链的 FinderInfo 跨镜像行为。"""
        source = (ROOT / "tools" / "verify_install_paths.py").read_text(encoding="utf-8")
        writable = source.find('"/usr/bin/hdiutil", "create"')
        convert = source.find('"/usr/bin/hdiutil", "convert"')
        attach = source.find('"/usr/bin/hdiutil", "attach"', writable)
        apply_icon = source.find("AIC.apply_icon", attach)
        hide_extension = source.find("AIC.hide_extension", apply_icon)
        detach = source.find('"/usr/bin/hdiutil", "detach"', hide_extension)
        self.assertGreater(writable, 0)
        self.assertGreater(attach, writable)
        self.assertGreater(apply_icon, attach)
        self.assertGreater(hide_extension, apply_icon)
        self.assertGreater(detach, hide_extension)
        self.assertGreater(convert, detach)

    def test_diag_coverage_gate_gets_the_real_release_baseline(self):
        """3.9 诊断覆盖关必须拿到真实发布基线，不许按版本号推断区间（v1.4.101 之后补）。

        守的还是 shell 调用形状：这条闸门没有「跑一次就知道」的可调用行为（跑一次等于
        发一次版）。实测同一条命令不给基线退 1（点名一个本轮根本没碰的模块）、给上一版
        发布头退 0 —— 推断区间把上一版已发布的改动也算进「本轮」。一道会因输入取错而
        凭空喊红的关，下一轮就会被 `--skip` 掉，所以这里钉三件事：基线被要求、
        要求排在调用之前、传给了 `--baseline`，并且整段仍排在三个不可逆动作之前。
        """
        s = self._text("build_release.sh")
        guard = s.find('if [ -z "${SF_RELEASE_BASELINE:-}" ]')
        call = s.find("diag_coverage_check.py --version")
        self.assertGreater(guard, 0, "3.9 没要求真实发布基线，会拿推断区间下结论")
        self.assertGreater(call, guard, "基线检查必须排在调用闸门之前（先拒绝，再决定跑不跑）")
        self.assertIn("--baseline \"$SF_RELEASE_BASELINE\"", s[call:call + 200],
                      "3.9 拿到基线却没传给闸门，等于白检查")
        for marker, what in (("hdiutil create", "生成 DMG"),
                             ('cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"', "替换 /Applications"),
                             ("tools/publish_update_release.py --assets", "切换线上 OTA 清单")):
            pos = s.find(marker)
            self.assertGreater(pos, call, "找不到 %s，脚本结构变了，这条断言需要重新设计" % what)

    def test_quality_record_is_bound_before_expensive_preflight(self):
        """质量记录缺失必须在公开历史/签名扫描前失败，避免无效重试浪费发布时间。"""
        source = self._text("build_release.sh")
        record_check = source.find('QUALITY_RECORD="${SF_QUALITY_RECORD:-}"')
        validate = source.find('tools/quality_evidence.py validate "$QUALITY_RECORD"')
        precheck = source.find('PRECHECK_DIR="$(mktemp -d')
        irreversible = source.find("publish_update_release.py")
        self.assertGreater(record_check, 0)
        self.assertGreater(validate, record_check)
        self.assertGreater(precheck, validate,
                           "质量记录结构必须在并行公开/签名前置核验前完成")
        self.assertGreater(irreversible, validate)
        self.assertIn("SF_QUALITY_RECORD", source[record_check:validate + 200])

    def test_binary_compatibility_gate_precedes_dmg_install_and_ota(self):
        # The contract is shell command order; testing execution would publish a real release.
        source = self._text("build_release.sh")
        gate = source.find('tools/verify_macos_compat.py "$PROJ/dist/$APP_BUNDLE" --runtime')
        self.assertGreater(gate, 0)
        for marker in ("hdiutil create", 'cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"',
                       "tools/publish_update_release.py --assets"):
            self.assertGreater(source.find(marker), gate)

    def test_card_corner_gate_is_mandatory_before_dmg_install_and_ota(self):
        # Only shell command order can be checked without publishing an actual release.
        source = self._text("build_release.sh")
        command = 'tools/verify_card_corners.py --app "$PROJ/dist/$APP_BUNDLE" --native'
        gate = source.find(command)
        self.assertGreater(gate, 0)
        self.assertIn('|| { echo "!! 卡片圆角门禁未过', source[gate:])
        self.assertNotIn("SKIP_TESTS", source[gate:source.find("# ---- 3.7)", gate)])
        for marker in ("hdiutil create", 'cp -R "$PROJ/dist/$APP_BUNDLE" "$APP_DST"',
                       "tools/publish_update_release.py --assets"):
            self.assertGreater(source.find(marker), gate)

    def test_build_release_skip_flag_prints_warning(self):
        """--skip-tests 必须大声警告，而且不许是唯一的分支。

        静默放行等于把「跑过回归」变成可选项；WARNING 一旦被挪到别处（比如只剩一句
        echo），这个开关就会变成常态通道。所以查的是**先后位置关系**：
        开关被解析 → 关卡分支读到它 → 打 WARNING → 仍保留核验路径 → 才进版本号。
        """
        s = self._text("build_release.sh")
        at = s.find("--skip-tests) SKIP_TESTS=1")
        guard = s.find('if [ "$SKIP_TESTS" -eq 1 ]')
        warn = s.find("WARNING", guard)
        check = s.find("gate_stamp.py check", warn)
        step1 = s.find("# ---- 1) 版本号")
        self.assertGreater(at, 0, "--skip-tests 开关不见了")
        self.assertGreater(guard, at, "跳过开关应当先被解析、再被关卡分支读到")
        self.assertGreater(warn, guard, "--skip-tests 必须大声警告")
        self.assertGreater(check, warn, "跳过分支之外仍要保留核验路径（不许只留放行）")
        self.assertGreater(step1, check, "关卡必须排在打包/发版动作之前")

    def test_run_tests_writes_stamp_only_after_full_green(self):
        s = self._text("run_tests.sh")
        success = s.find('echo "== 全部测试通过')
        write = s.find("gate_stamp.py write")
        self.assertGreater(success, 0, "成功行措辞变了，这条断言需要重新设计")
        self.assertGreater(write, success,
                           "关卡时间戳必须在「整轮全绿」之后才落，写在前面等于自证通过")

    def test_run_tests_writes_stamp_only_when_coverage_gate_ran(self):
        """跳过覆盖率门禁的那两档**不配**落关卡时间戳（v1.4.62 补的口子）。

        为什么读 shell 文本而不是跑行为：这条守的是"落戳的前提条件"，
        要行为验证就得真跑一整轮 run_tests.sh（几分钟）再去看戳，而
        `tests/test_run_tests_guard.py` 有那条 112 秒嵌套跑挂的前车之鉴。
        断言只挑命令 token（`COVERAGE_GATE_RAN`、`gate_stamp.py write`），
        不挑注释措辞 —— 改注释不会误报，去掉条件一定会报。

        2026-10-10 实测的形状：`SF_SKIP_COVERAGE=1` 那一轮根本没跑覆盖率断言，
        旧写法照样落戳，而 `build_release.sh` 第 0 步只看指纹同源就不补跑 ——
        于是一条环境变量静默绕过了覆盖率棘轮（那一轮全仓合并值 83.63%，
        戳上却写着"可用"）。不落戳才对：发版侧会因此自动补跑一整轮完整回归。
        """
        s = self._text("run_tests.sh")
        gate = s.find("tools/coverage_gate.py")
        self.assertGreater(gate, 0, "run_tests.sh 不再调用分档覆盖率门禁，这条判据需要重新设计")
        flag = s.find("COVERAGE_GATE_RAN=1")
        write = s.find("gate_stamp.py write")
        cond = s.find('COVERAGE_GATE_RAN" = "1')
        self.assertGreater(flag, 0, "置位标记不见了 —— 覆盖率分支不再声明自己跑过门禁")
        self.assertGreater(cond, 0, "落戳条件不见了，等于回到无条件落戳")
        self.assertLess(gate, flag, "置位必须排在门禁调用之后（先跑才算跑过）")
        self.assertLess(cond, write, "条件判断必须包住落戳那一行")
        self.assertEqual(s.count("COVERAGE_GATE_RAN=1"), 1,
                         "只许覆盖率分支置 1；多一处就说明某条跳过档也在自认跑过门禁")
        self.assertIn("不落关卡时间戳", s,
                      "跳过档必须打印「不落关卡时间戳」，否则人只会看见没戳而不知为何")

    def test_build_release_deploys_the_download_entry_before_rendering_its_public_command(self):
        """安装说明引用该入口时，部署与线上读回应是发版链的一部分。"""
        source = self._text("build_release.sh")
        ota = source.find("publish_update_release.py")
        deploy = source.find("node deploy-pages.mjs")
        guide = source.find('"$VENV_PY" tools/render_install_guide.py \\')
        self.assertGreater(deploy, ota, "下载入口必须在 OTA 资产出现后才部署")
        self.assertGreater(guide, deploy, "安装说明只能在入口部署并读回后生成")

    def test_build_release_uploads_every_release_asset_before_the_download_entry_readback(self):
        """下载入口的线上读回会逐项核对 DMG、源码 ZIP、校验清单是否已在发行页。

        为什么读 shell 文本（同本类开头那条的理由）：守的是发版链里两步的先后，行为验证只能真发一次版。
        v1.4.109 与 v1.4.110 两次都因为“公开发布”排在“下载入口读回”之后，而在读回处停住、
        靠手工补传再续跑。三个位置必须严格递增：OTA 上传 < 公开发布 < 下载入口部署与读回。
        """
        source = self._text("build_release.sh")
        ota = source.find('"$VENV_PY" tools/publish_update_release.py --assets')
        public = source.find("tools/public_release.py --publish")
        deploy = source.find("node deploy-pages.mjs")
        self.assertGreater(ota, -1, "找不到 OTA 上传调用")
        self.assertGreater(public, -1, "找不到公开发布调用")
        self.assertGreater(deploy, public, "下载入口读回要核对四项发行资产，公开发布必须先于它")

    def test_build_release_pushes_source_after_ota_and_confirms_by_readback(self):
        """发版链第 7 步：推源码必须在 OTA 之后，且以**回读归零**为准。

        为什么读 shell 文本（同本类开头那条的理由）：守的是"推不推、按什么顺序、
        怎么算已同步"这三个链路形状，行为验证只能真跑一次发版。
        只挑命令 token，不挑注释措辞。

        2026-10-10 实测的形状：origin 停在 v1.4.45 而本地 v1.4.61，16 个已发到用户手上的
        版本在 GitHub 上没有源码，而 workflow 只在 push 触发 —— 全仓搜 `git push` 当时
        命中 0 处。三个必须守住的点：
        ① 推的动作要存在（而不是"记得推"这种文档约定）；
        ② 排在 `publish_update_release.py`（切线上 OTA 指针）之后 —— 网络/权限问题
           不该让一次已完成的发版回滚；
        ③ 「已同步」的判据是回读 `rev-list --count origin/<branch>..HEAD` 归零，
           而不是 push 的退出码 —— push 返回 0 却推错分支时，旧写法会报成功。
        """
        s = self._text("build_release.sh")
        push = s.find('git -C "$PROJ" push -q origin "HEAD:refs/heads/$SRC_BRANCH"')
        ota = s.find("publish_update_release.py")
        readback = s.find('rev-list --count "origin/$SRC_BRANCH..HEAD"', push)
        self.assertGreater(push, 0, "build_release.sh 不再推源码 —— 第 7 步被删了")
        self.assertGreater(ota, 0, "找不到 OTA 发布调用，脚本结构变了，这条断言需要重新设计")
        self.assertGreater(push, ota, "推源码必须排在 OTA 之后：推失败不该让已完成的发版回滚")
        self.assertGreater(readback, push, "「已同步」必须以回读归零为准，不能只看 push 退出码")
        self.assertIn('symbolic-ref --quiet --short HEAD', s,
                      "第 7 步必须用明确分支解析，不能回到有歧义的 rev-parse --abbrev-ref HEAD")
        self.assertIn('show-ref --verify --quiet refs/heads/HEAD', s,
                      "第 7 步必须拒绝保留引用 refs/heads/HEAD")
        version_check = 'tools/publish_update_release.py --check-version'
        self.assertEqual(s.count(version_check), 1,
                         "线上版本检查只能在正式发布入口执行一次；本地模式不得访问线上版本")
        formal_start = s.index('if [ "$LOCAL_ONLY" -eq 0 ]; then', s.index('step_begin "正式资格检查与发布状态切换"'))
        formal_end = s.index('\nfi\n\n# BEGIN publish_desktop_dmg', formal_start)
        self.assertIn(version_check, s[formal_start:formal_end],
                      "线上版本检查必须在 LOCAL_ONLY=0 的正式发布块内")
        self.assertLess(s.find(version_check),
                        s.find('publish_desktop_dmg "$DMG_OUT" "$DESKTOP_DMG"'))

    # ---- 2026-11-02 走查 F-J-04 / F-J-08：把发版脚本里的两段抽出来当可执行夹具跑 ----
    # 与 tests/test_coverage_chain_wiring.py::run_release_gate 同一做法：整份 build_release.sh 会覆盖
    # 桌面 DMG、替换 /Applications、切 OTA，不能当单元跑；抽出来的只是“关卡核验”与“推源码”两小段，
    # 解释器/回归脚本/远端全是临时目录里的替身，断言看的是退出码、变量值和远端分支，不看措辞。

    def _release_segment(self, begin, end):
        source = self._text("build_release.sh")
        start = source.index(begin)
        return source[start:source.index(end, start)]

    def _run_gate_block(self, *, runner_writes_stamp, local_only, extra_env=None):
        import subprocess
        import tempfile
        block = self._release_segment("GATE_STAMP_VALID=0\n", "# ---- 1) 版本号")
        with tempfile.TemporaryDirectory(prefix="sf-step0-") as directory:
            work = pathlib.Path(directory)
            stamp = work / "stamp-ok"
            vpy = work / "vpy"
            # 关卡戳/覆盖率回执的两个核验：有 stamp-ok 文件才算可用
            vpy.write_text('#!/bin/sh\ncase "$1" in\n'
                           '  tools/gate_stamp.py|tools/coverage_provenance.py) [ -f "$STAMP" ] && exit 0; exit 1;;\n'
                           'esac\nexit 0\n')
            vpy.chmod(0o700)
            runner = work / "run_tests.sh"
            runner.write_text('#!/bin/sh\n'
                              'printf "%s|%s|%s" "${SF_GUARD_PROBE-unset}" "${SF_LOCK_PROBE-unset}" '
                              '"${SF_LOCK_PROBE_DIR-unset}" > seen-env\n'
                              + ('touch "$STAMP"\n' if runner_writes_stamp else "")
                              + "exit 0\n")
            runner.chmod(0o700)
            script = ("set -euo pipefail\nSKIP_TESTS=0\nLOCAL_ONLY=%d\nVENV_PY=%s\n" % (local_only, vpy)
                      + block + '\nprintf "gate-valid=%s\\n" "$GATE_STAMP_VALID"\n')
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "STAMP": str(stamp)}
            env.update(extra_env or {})
            result = subprocess.run(["/bin/bash", "-c", script], cwd=work, env=env,
                                    capture_output=True, text=True, timeout=30)
            seen = (work / "seen-env").read_text() if (work / "seen-env").exists() else None
            return result, seen

    def test_local_only_rerun_exit_zero_without_a_stamp_aborts_the_release(self):
        """F-J-04：补跑 run_tests.sh 退出码 0 但没落戳（SF_SKIP_COVERAGE 一类）不许被当成关卡已过。"""
        result, _ = self._run_gate_block(runner_writes_stamp=False, local_only=1)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("gate-valid=1", result.stdout)

    def test_publish_prepared_rerun_without_a_stamp_aborts(self):
        result, _ = self._run_gate_block(runner_writes_stamp=False, local_only=0)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("gate-valid=1", result.stdout)

    def test_local_only_rerun_that_leaves_a_valid_stamp_passes(self):
        result, _ = self._run_gate_block(runner_writes_stamp=True, local_only=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("gate-valid=1", result.stdout)

    def test_rerun_does_not_inherit_the_run_tests_probe_switches(self):
        """F-J-04：环境里残留 SF_GUARD_PROBE 等探针开关时，补跑的 run_tests.sh 看到的必须是“未设置”。"""
        for local_only in (0, 1):
            with self.subTest(local_only=local_only):
                result, seen = self._run_gate_block(
                    runner_writes_stamp=True, local_only=local_only,
                    extra_env={"SF_GUARD_PROBE": "1", "SF_LOCK_PROBE": "1", "SF_LOCK_PROBE_DIR": "/nonexistent"})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(seen, "unset|unset|unset")

    def _run_source_sync_block(self, *, detached):
        import subprocess
        import tempfile
        import gate_stamp
        block = self._release_segment('SRC_BRANCH=""',
                                      "# ---- 7.1)")
        with tempfile.TemporaryDirectory(prefix="sf-step7-") as directory:
            root = pathlib.Path(directory).resolve()
            env = gate_stamp.git_env()
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                       GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")

            def git(*args, cwd):
                done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                                      text=True, timeout=30)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                return done.stdout

            remote, work = root / "remote.git", root / "work"
            work.mkdir()
            git("init", "-q", "--bare", "-b", "mainline", str(remote), cwd=root)
            git("init", "-q", "-b", "mainline", cwd=work)
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-q", "--allow-empty", "-m", "base", cwd=work)
            git("remote", "add", "origin", str(remote), cwd=work)
            if detached:
                git("checkout", "-q", "--detach", cwd=work)
            # 日志路径改道：块里写死了 /tmp/sf_push_err.log，测试不往固定路径写文件
            script = ("set -euo pipefail\nPROJ=%s\nSRC_BRANCH=mainline\nSYNC_NOTE=\"\"\n" % work
                      + block.replace("/tmp/sf_push_err.log", str(root / "push-err.log"))
                      + '\nprintf "sync-note=[%s]\\n" "$SYNC_NOTE"\n')
            result = subprocess.run(["/bin/bash", "-c", script], cwd=work, env=env,
                                    capture_output=True, text=True, timeout=30)
            heads = git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=remote).split()
            return result, heads

    def test_source_sync_refuses_to_push_from_a_detached_head(self):
        """F-J-08：detached HEAD 下 --abbrev-ref 是字面 HEAD；旧写法会在远端建出名为 HEAD 的分支并报已同步。"""
        result, heads = self._run_source_sync_block(detached=True)
        self.assertEqual(heads, [], "detached HEAD 不许在远端建任何分支：%r\n%s" % (heads, result.stdout + result.stderr))
        self.assertIn("sync-note=[源码未同步]", result.stdout)

    def test_source_sync_still_pushes_a_named_branch_and_reports_synced(self):
        result, heads = self._run_source_sync_block(detached=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(heads, ["mainline"])
        self.assertIn("sync-note=[]", result.stdout)

    def test_gate_stamp_tool_ships_self_test(self):
        """闸门自带变异自检是仓内规矩（AGENTS §3.1）：没有它，某天判据退化成
        「永远 PASS」也不会有人发现。"""
        import gate_stamp as GS
        self.assertTrue(callable(getattr(GS, "self_test", None)),
                        "tools/gate_stamp.py 的 --self-test 被删了")
        self.assertEqual(GS.self_test(), 0,
                         "关卡时间戳的变异自检没过：它现在可能是一条永不失败的检查")


class TestStableSigningReleaseOrder(SFCase):
    """The irreversible release script cannot be executed as a unit-test fixture."""

    def test_identity_is_required_before_replacing_or_publishing_artifacts(self):
        text = (ROOT / "build_release.sh").read_text()
        preflight = text.index("tools/stable_signing.py preflight")
        move_old = text.index('mv "$PROJ/dist"')
        sign = text.index("tools/stable_signing.py sign")
        check = text.index("tools/stable_signing.py check")
        deliver = text.index("tools/release_feature_check.py")
        self.assertLess(preflight, move_old)
        self.assertLess(move_old, sign)
        self.assertLess(sign, check)
        self.assertLess(check, deliver)


class TestCISupplyChain(SFCase):
    def test_actions_are_pinned_and_dependency_audit_is_wired(self):
        # Remote Actions cannot run locally; lock the workflow's dependency boundary.
        import re
        workflow = (ROOT / ".github/workflows/python-ci.yml").read_text()
        actions = re.findall(r"^\s*- uses:\s+(\S+)", workflow, re.M)
        self.assertGreaterEqual(len(actions), 5)
        for action in actions:
            self.assertRegex(action, r"^actions/[a-z-]+@[0-9a-f]{40}$")
        self.assertIn(".venv/bin/python tools/dependency_audit.py", workflow)

    def test_cloud_regression_triggers_only_on_the_public_branch(self):
        """云端回归只在公开仓的 public-source 上跑，私有仓的开发分支不许再进触发名单。

        守的是**触发条件**而不是运行结果：远程 Actions 在本地跑不了（同类上一条），
        而这份文件被公开快照原样带走、两个仓库共用同一份。私有仓的 macOS 运行器
        按 10 倍费率折算，额度用完又没设消费额时，GitHub 不启动作业、
        只留一条 6 秒的 failure（2026-10-17 实测三连红），既烧额度又说不了任何事。
        谁把开发分支加回名单，这条必须当场红。
        """
        workflow = (ROOT / ".github/workflows/python-ci.yml").read_text()
        triggers = workflow.split("\non:", 1)[1].split("\njobs:", 1)[0]
        push_block = triggers.split("pull_request", 1)[0]
        pr_block = triggers.split("pull_request", 1)[1].split("workflow_dispatch", 1)[0]
        self.assertIn("public-source", push_block)
        self.assertIn("public-source", pr_block)
        self.assertIn("workflow_dispatch", triggers)
        for dev_branch in ("feat/target-price", "main", "master"):
            self.assertNotIn(
                dev_branch, push_block,
                "私有仓分支 %r 回到了 CI 的 push 名单：每次推送都会消耗 macOS 计费分钟，"
                "并在私有仓挂红叉" % dev_branch)


class TestTestWritingDiscipline(SFCase):
    """AGENTS §6 那 9 条书写纪律的自动关卡（v1.4.33 补：此前只有第 9、10 条有）。

    纪律没有关卡就等于没有 —— 存量 3000 多条违规**不批量改造**（AGENTS 明令），
    这里只保证不再变多。实现与判据在 tools/test_discipline_scan.py，
    基线是 tools/test_discipline_baseline.json。
    """

    def test_scanner_self_test_passes(self):
        """变异自检：R1~R7 各种一处违规，必须全部被抓到。

        这条是整道关卡的**可信度来源**：没有它，哪天判据退化成"永远 0 条"
        也不会有人发现（本仓为这类"永不失败的检查"付过太多次学费）。
        """
        import test_discipline_scan as TD
        self.assertEqual(TD.self_test(), 0,
                         "书写纪律扫描器自己不可信，它对存量数字说的都不算数")

    def test_no_new_discipline_violations(self):
        import test_discipline_scan as TD
        counts, errors = TD.scan(TD.ROOT / "tests")
        self.assertEqual(errors, [], "有测试文件解析失败，关卡对它无效：" + str(errors))
        try:
            baseline = TD.load_baseline()
        except (RuntimeError, ValueError) as exc:
            self.fail("基线不可用（**不算通过**）：%s" % exc)
        worse, _better = TD.diff(counts, baseline)
        self.assertEqual(
            worse, [],
            "新增违反 AGENTS §6 测试书写纪律的用例（棘轮只降不升）。\n  "
            + "\n  ".join(worse)
            + "\n各条判据见 tools/test_discipline_scan.py 的 docstring 与 AGENTS.md §6。")



class TestLocalReleaseBoundaries(SFCase):
    # This is a shell control-flow contract. Execute only the publication/final
    # blocks with a failing interpreter, never a real installer or publisher.
    def source(self):
        return (ROOT / "build_release.sh").read_text()

    def run_block(self, block, root, local, interpreter="/usr/bin/false", extra_env=None):
        import os
        import subprocess
        env = dict(os.environ, LOCAL_ONLY=str(local), PROJ=str(root), VERSION="fixture",
                   APP_BUNDLE="Skyrocket.app", DO_INSTALL="1", INSTALL_DIR=str(root / "app"),
                   VENV_PY=interpreter)
        env.update(extra_env or {})
        # 被切出来的段里有分步计时的调用，函数定义在脚本头部，不在切片里：不先加载，
        # 公开模式会在 step_begin 处以 127 提前退出，"必须走到会失败的资产工具"就不再成立。
        timing = self.source().split("# BEGIN step_timing", 1)[1].split("# END step_timing", 1)[0]
        return subprocess.run(["/bin/bash", "-c", "set -eu\n" + timing + "\n" + block], env=env,
                              capture_output=True, text=True, timeout=10)

    def test_release_script_parses_before_any_release_action(self):
        """发版脚本有语法错误时，不能等到真发版才发现。"""
        import subprocess
        result = subprocess.run(["/bin/bash", "-n", str(ROOT / "build_release.sh")],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_install_copy_failure_restores_current_and_legacy_apps(self):
        """复制失败不能留下空的应用程序目录或两个只存在于 build/ 的旧包。"""
        import os
        import subprocess
        import tempfile
        source = self.source()
        start = source.index('# ---- 5.1) 安装到 /Applications（默认行为）----')
        end = source.index('\nif [ "$LOCAL_ONLY" -eq 0 ]; then', start)
        block = source[start:end]
        with tempfile.TemporaryDirectory(prefix="sf_release_restore_") as directory:
            root = pathlib.Path(directory)
            apps = root / "Applications"
            current = apps / "Skyrocket.app"
            legacy = apps / "实时股价-目标价版.app"
            for app, marker in ((current, "current"), (legacy, "legacy")):
                (app / "Contents").mkdir(parents=True)
                (app / "Contents" / "marker").write_text(marker, encoding="utf-8")
            (root / "dist" / "Skyrocket.app").mkdir(parents=True)
            (root / "build").mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_cp = fake_bin / "cp"
            fake_cp.write_text(
                "#!/bin/sh\nmkdir -p \"$3/Contents\"\nprintf partial > \"$3/Contents/marker\"\nexit 1\n",
                encoding="utf-8")
            fake_cp.chmod(0o755)
            env = dict(os.environ, PROJ=str(root), DO_INSTALL="1", LOCAL_ONLY="1",
                       INSTALL_DIR=str(current), APP_BUNDLE="Skyrocket.app", STAMP="fixture",
                       PATH=str(fake_bin) + ":" + os.environ.get("PATH", ""))
            result = subprocess.run(["/bin/bash", "-c", "set -eu\nstep_begin(){ :; }\n" + block],
                                    capture_output=True, text=True, env=env, timeout=20)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((current / "Contents" / "marker").read_text(encoding="utf-8"), "current",
                             "半成品移出后必须把原来的当前名称旧包恢复到安装路径")
            self.assertEqual((legacy / "Contents" / "marker").read_text(encoding="utf-8"), "legacy")
            failed = list((root / "build").glob("_failed_install_*"))
            self.assertEqual(len(failed), 1, "半成品必须移到 build，不能静默丢掉或留在应用程序")
            self.assertEqual((failed[0] / "Contents" / "marker").read_text(encoding="utf-8"), "partial")

    def test_local_install_copy_failure_keeps_backups_when_partial_app_cannot_move(self):
        """半成品若移不动，旧包宁可留在 build 回退区，也不能被嵌进坏目录。"""
        import os
        import subprocess
        import tempfile
        source = self.source()
        start = source.index('# ---- 5.1) 安装到 /Applications（默认行为）----')
        end = source.index('\nif [ "$LOCAL_ONLY" -eq 0 ]; then', start)
        block = source[start:end]
        with tempfile.TemporaryDirectory(prefix="sf_release_stuck_partial_") as directory:
            root = pathlib.Path(directory)
            apps = root / "Applications"
            current = apps / "Skyrocket.app"
            legacy = apps / "实时股价-目标价版.app"
            for app, marker in ((current, "current"), (legacy, "legacy")):
                (app / "Contents").mkdir(parents=True)
                (app / "Contents" / "marker").write_text(marker, encoding="utf-8")
            (root / "dist" / "Skyrocket.app").mkdir(parents=True)
            (root / "build").mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            (fake_bin / "cp").write_text(
                "#!/bin/sh\nmkdir -p \"$3/Contents\"\nprintf partial > \"$3/Contents/marker\"\nexit 1\n",
                encoding="utf-8")
            (fake_bin / "mv").write_text(
                "#!/bin/sh\ncase \"$2\" in *'_failed_install_'*) exit 1 ;; esac\nexec /bin/mv \"$@\"\n",
                encoding="utf-8")
            for tool in (fake_bin / "cp", fake_bin / "mv"):
                tool.chmod(0o755)
            env = dict(os.environ, PROJ=str(root), DO_INSTALL="1", LOCAL_ONLY="1",
                       INSTALL_DIR=str(current), APP_BUNDLE="Skyrocket.app", STAMP="fixture",
                       PATH=str(fake_bin) + ":" + os.environ.get("PATH", ""))
            result = subprocess.run(["/bin/bash", "-c", "set -eu\nstep_begin(){ :; }\n" + block],
                                    capture_output=True, text=False, env=env, timeout=20)
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            self.assertNotEqual(result.returncode, 0, output)
            self.assertEqual((current / "Contents" / "marker").read_text(encoding="utf-8"), "partial")
            self.assertFalse((current / "Skyrocket.app").exists(),
                             "旧包被嵌入坏包目录却仍被误报为恢复")
            rollbacks = list((root / "build").glob("_rollback_*.app"))
            self.assertEqual(len(rollbacks), 2, "两代旧包都应作为可手动恢复的回退副本保留")

    def run_rollback_pruning(self, names):
        """真跑「回退副本回收」那一段：build/ 里放一批同名目录，mv 换成只记参数的桩。

        返回被点名要挪走的目录名（按挪走顺序）。桩不动文件，所以不会碰 /tmp，
        也不会真的回收谁。
        """
        import os
        import subprocess
        import tempfile
        source = self.source()
        start = source.index('stale_rollbacks="$(')
        end = source.index('else\n  echo "== 跳过 /Applications 安装', start)
        block = source[start:end]
        with tempfile.TemporaryDirectory(prefix="sf_release_prune_") as directory:
            root = pathlib.Path(directory)
            (root / "build").mkdir()
            for name in names:
                (root / "build" / name).mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            moved_log = root / "moved.log"
            (fake_bin / "mv").write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$1\" >> \"$MOVED_LOG\"\n", encoding="utf-8")
            (fake_bin / "mv").chmod(0o755)
            env = dict(os.environ, PROJ=str(root), STAMP="fixture", MOVED_LOG=str(moved_log),
                       PATH=str(fake_bin) + ":" + os.environ.get("PATH", ""))
            result = subprocess.run(["/bin/bash", "-c", "set -euo pipefail\n" + block],
                                    capture_output=True, text=False, env=env, timeout=20)
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, output)
            if not moved_log.exists():
                return []
            return [pathlib.Path(line).name for line in
                    moved_log.read_text(encoding="utf-8").splitlines() if line]

    def test_rollback_pruning_keeps_two_newest_across_product_names(self):
        """两代产品名的回退副本一起按时间戳排：只留最新 2 份，其余都被点名回收。

        旧写法的第二个通配对不上改名前那一代的真实文件名（实时股价-目标价版），
        那一代的备份永远清不掉；且按整个文件名排序时产品名前缀会压过时间戳。
        """
        names = ["_rollback_Skyrocket_20261001_100000.app",
                 "_rollback_Skyrocket_20261003_100000.app",
                 "_rollback_Skyrocket_20261005_100000.app",
                 "_rollback_实时股价-目标价版_20260901_100000.app",
                 "_rollback_实时股价-目标价版_20261002_100000.app"]
        moved = self.run_rollback_pruning(names)
        self.assertEqual(moved, ["_rollback_实时股价-目标价版_20260901_100000.app",
                                 "_rollback_Skyrocket_20261001_100000.app",
                                 "_rollback_实时股价-目标价版_20261002_100000.app"])

    def test_rollback_pruning_ignores_directories_without_a_timestamp_suffix(self):
        """手工放进 build/ 的同前缀目录（名字不带时间戳）既不被回收，也不能扰乱真副本的排序。

        没有 15 位时间戳时，排序键会变成名字的末尾几个字母：有的排在最前被先挪走，
        有的排在数字之后被当成"最新"保留，反而把真正的旧副本挤出保留名额。
        """
        names = ["_rollback_manualcopy.app", "_rollback_foo.app",
                 "_rollback_Skyrocket_20261001_100000.app",
                 "_rollback_Skyrocket_20261002_100000.app",
                 "_rollback_Skyrocket_20261003_100000.app"]
        moved = self.run_rollback_pruning(names)
        self.assertEqual(moved, ["_rollback_Skyrocket_20261001_100000.app"])

    def test_rollback_pruning_with_nothing_to_prune_does_not_abort_the_release(self):
        """没有回退副本、或不超过 2 份时整段安静通过（脚本头部是 set -euo pipefail）。"""
        self.assertEqual(self.run_rollback_pruning([]), [])
        self.assertEqual(self.run_rollback_pruning(["_rollback_Skyrocket_20261001_100000.app",
                                                    "_rollback_Skyrocket_20261002_100000.app"]), [])

    def test_local_mode_has_no_publication_side_effects_and_default_still_enters_publish(self):
        import tempfile
        source = self.source()
        start = source.index('if [ "$LOCAL_ONLY" -eq 0 ]; then\n# ---- 6)')
        end = source.index("# ---- 8)", start)
        with tempfile.TemporaryDirectory(prefix="sf_local_release_") as directory:
            root = pathlib.Path(directory)
            notes = root / "release_notes.txt"
            notes.write_text("fixture notes")
            local = self.run_block(source[start:end], root, 1)
            self.assertEqual(local.returncode, 0, local.stderr)
            self.assertEqual(list(root.iterdir()), [notes])
            public = self.run_block(source[start:end], root, 0)
            self.assertNotEqual(public.returncode, 0, "Default publication must reach its failing asset tool")
            self.assertNotIn("command not found", public.stderr,
                             "公开模式不是因为缺函数提前退出，而是真的走到了会失败的资产工具")

    def test_local_mode_still_fails_when_final_startup_check_fails(self):
        import tempfile
        source = self.source()
        block = source[source.index("# ---- 8)"):]
        with tempfile.TemporaryDirectory(prefix="sf_local_smoke_") as directory:
            root = pathlib.Path(directory)
            failed = self.run_block(block, root, 1)
            self.assertNotEqual(failed.returncode, 0)
            self.assertNotIn("本机覆盖完成", failed.stdout)
            passed = self.run_block(block, root, 1, "/usr/bin/true")
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertIn("本机覆盖完成", passed.stdout)

    def precheck_block(self):
        source = self.source()
        start = source.index('PRECHECK_DIR="$(mktemp')
        end = source.index('if [ "$LOCAL_ONLY" -eq 1 ]; then\n  "$VENV_PY" tools/render_install_guide.py --local-only', start)
        return "release_lock() { :; }\n" + source[start:end]

    def run_precheck(self, prepare_only, fail_export=False):
        """真跑前置核验那一段；解释器换成只记参数的桩，看它到底调用了哪些工具。"""
        import tempfile
        with tempfile.TemporaryDirectory(prefix="sf_precheck_") as directory:
            root = pathlib.Path(directory)
            log = root / "calls.log"
            stub = root / "stub.sh"
            stub.write_text(
                '#!/bin/bash\n'
                'echo "$*" >> "$STUB_LOG"\n'
                'if [ "${FAIL_EXPORT:-0}" = 1 ] && [ "$*" = "tools/public_release.py" ]; then\n'
                '  echo "stub: export refused"; exit 1\n'
                'fi\n'
                'exit 0\n')
            stub.chmod(0o755)
            done = self.run_block(self.precheck_block(), root, 0, str(stub), {
                "PREPARE_ONLY": str(prepare_only), "STUB_LOG": str(log), "TMPDIR": str(root),
                "FAIL_EXPORT": "1" if fail_export else "0"})
            calls = log.read_text().splitlines() if log.exists() else []
        return done, calls

    def snapshot_regression_block(self):
        source = self.source()
        start = source.index("# ---- 0-) 公开快照回归")
        return source[start:source.index("# ---- 0) 回归关卡", start)]

    def run_snapshot_regression(self, local=0, use_prepared=0, skip_tests=0, prepare_only=0,
                                fail=False):
        """真跑那一段；解释器换成只记参数的桩，看它到底调用了什么、失败时怎么收场。"""
        import tempfile
        with tempfile.TemporaryDirectory(prefix="sf_snapshot_gate_") as directory:
            root = pathlib.Path(directory)
            log = root / "calls.log"
            stub = root / "stub.sh"
            stub.write_text(
                '#!/bin/bash\n'
                'echo "$*" >> "$STUB_LOG"\n'
                'if [ "${STUB_FAIL:-0}" = 1 ]; then echo "stub: snapshot regression red"; exit 1; fi\n'
                'exit 0\n')
            stub.chmod(0o755)
            done = self.run_block(self.snapshot_regression_block(), root, local, str(stub), {
                "USE_PREPARED": str(use_prepared), "SKIP_TESTS": str(skip_tests),
                "PREPARE_ONLY": str(prepare_only), "STUB_LOG": str(log),
                "STUB_FAIL": "1" if fail else "0"})
            calls = log.read_text().splitlines() if log.exists() else []
        return done, calls

    def test_snapshot_regression_runs_for_prepare_only_and_the_full_release(self):
        for prepare_only in (0, 1):
            with self.subTest(prepare_only=prepare_only):
                done, calls = self.run_snapshot_regression(prepare_only=prepare_only)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(len(calls), 1)
                self.assertIn("tools/public_release.py --regress-snapshot", calls[0])

    def test_snapshot_regression_is_skipped_where_no_public_snapshot_is_built(self):
        # 本机模式不发公开快照；已备候选在 --prepare-only 时跑过，发布阶段只核验不重做；
        # --skip-tests 是“同一份代码重做 DMG/OTA”，回归关卡本身也被跳过，并已大声警告。
        for name, kwargs in (("local", {"local": 1}), ("prepared", {"use_prepared": 1}),
                             ("skip_tests", {"skip_tests": 1})):
            with self.subTest(case=name):
                done, calls = self.run_snapshot_regression(**kwargs)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(calls, [])

    def test_a_red_snapshot_regression_stops_the_release_before_anything_moves(self):
        done, calls = self.run_snapshot_regression(fail=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("tools/public_release.py --regress-snapshot", calls[0])
        self.assertIn("stub: snapshot regression red", done.stdout)
        self.assertIn("公开快照回归未通过", done.stderr)
        self.assertIn("未移动旧产物", done.stderr)

    def test_prepare_only_also_runs_the_read_only_public_export_audit(self):
        # v1.4.105：公开源码审计到发布阶段才拒绝（注释里的示例邮箱），那时候选已冻结，
        # 只能退役整个候选重做。导出审计只读，所以 --prepare-only 与正式发布都要在这里跑。
        for prepare_only in (0, 1):
            with self.subTest(prepare_only=prepare_only):
                done, calls = self.run_precheck(prepare_only)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("tools/public_release.py", calls)
                self.assertFalse([c for c in calls if "--publish" in c],
                                 "前置核验只许只读导出，不许带 --publish")

    def test_prepare_only_stops_when_the_public_export_audit_fails(self):
        for prepare_only in (0, 1):
            with self.subTest(prepare_only=prepare_only):
                done, calls = self.run_precheck(prepare_only, fail_export=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("发版前置核验未通过", done.stderr)
                self.assertIn("stub: export refused", done.stdout)

    def test_final_output_keeps_publication_and_acceptance_separate(self):
        source = self.source()
        self.assertIn("发布动作完成 v${VERSION}，发布后验收待完成", source)
        self.assertNotIn("发版完成 v${VERSION}（发布动作完成", source)

    def test_closing_line_the_script_really_prints_satisfies_the_post_release_checker(self):
        # 真跑收尾段、拿它实际打印的那一行去喂发布后验收的校验器，而不是各抄一份字面量：
        # 4874df1 改了脚本的收尾语、校验器没跟着改，夹具又各自抄着旧句子，于是一路全绿，
        # 直到发布后验收才被拒（隔了约 14 小时）。读脚本文本做字符串断言拦不住这种漂移。
        import tempfile
        from tools import quality_evidence as evidence
        block = self.source()[self.source().index("# ---- 8)"):]
        version = "9.9.9"
        app = pathlib.Path("/Applications/Skyrocket.app")
        env = {"VERSION": version, "SRC_BRANCH": "feat/fixture"}

        def missing(log):
            # 与 post_release_record 同一口径：清单取自 publish_log_markers，逐条要求出现在日志里。
            return [marker for marker in evidence.publish_log_markers(app, version) if marker not in log]

        with tempfile.TemporaryDirectory(prefix="sf_closing_line_") as directory:
            root = pathlib.Path(directory)

            def printed_log(script_block, sync_note):
                done = self.run_block(script_block, root, 0, "/usr/bin/true",
                                      dict(env, SYNC_NOTE=sync_note))
                self.assertEqual(done.returncode, 0, done.stderr)
                closing = [line for line in done.stdout.splitlines() if "完成 v" + version in line]
                self.assertEqual(len(closing), 1, done.stdout)
                others = [m for m in evidence.publish_log_markers(app, version)
                          if "完成 v" + version not in m]
                return "\n".join(others + closing)

            for sync_note in ("", "源码未同步"):
                with self.subTest(sync_note=sync_note):
                    log = printed_log(block, sync_note)
                    self.assertEqual(missing(log), [])
            # 反向对照：脚本把措辞改回旧说法时，这条判据必须当场红，否则它什么都没守。
            drifted = block.replace("发布动作完成 v${VERSION}", "发版完成 v${VERSION}")
            self.assertNotEqual(drifted, block)
            self.assertEqual(missing(printed_log(drifted, "")), ["发布动作完成 v" + version])
            # 「最终启动复验：」也是同一段打印的，同样拿真实输出对，而不是各抄一份。
            self.assertIn("最终启动复验：" + str(app), printed_log(block, ""))

    def test_detached_head_closing_instructions_do_not_suggest_pushing_head(self):
        import tempfile
        block = self.source()[self.source().index("# ---- 8)"):]
        with tempfile.TemporaryDirectory(prefix="sf_closing_detached_") as directory:
            done = self.run_block(block, pathlib.Path(directory), 0, "/usr/bin/true",
                                  {"VERSION": "9.9.9", "SRC_BRANCH": "HEAD",
                                   "SYNC_NOTE": "源码未同步"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("git push origin HEAD", done.stdout)
        self.assertIn("确认目标分支", done.stdout)

    def test_local_only_log_cannot_pass_as_publish_evidence(self):
        # 本机覆盖模式也打印「已安装:」，只差发布那一半。它绝不能当成发布证据：
        # 否则一次本机重装就能生成 post_release.json。
        import tempfile
        from tools import quality_evidence as evidence
        block = self.source()[self.source().index("# ---- 8)"):]
        version = "9.9.9"
        app = pathlib.Path("/Applications/Skyrocket.app")
        with tempfile.TemporaryDirectory(prefix="sf_local_evidence_") as directory:
            done = self.run_block(block, pathlib.Path(directory), 1, "/usr/bin/true",
                                  {"VERSION": version, "SRC_BRANCH": "feat/fixture"})
            self.assertEqual(done.returncode, 0, done.stderr)
            log = done.stdout
            missing = [m for m in evidence.publish_log_markers(app, version) if m not in log]
            # 「已安装:」「版本:」两步不在这段切片里（它们要用真 .app 和 PlistBuddy），
            # 所以这里只钉住本机能判的差：发布资产行与收尾语都不该出现。
            self.assertIn("published_archive=", " ".join(missing))
            self.assertIn("发布动作完成 v" + version, missing)
            self.assertIn("本机覆盖完成 v" + version, log)
            self.assertNotIn("发布动作完成 v" + version, log)

    def test_local_argument_does_not_enable_gate_or_build_skips(self):
        import subprocess
        source = self.source()
        start = source.index("\nDO_INSTALL=1\n")
        end = source.index("\nVENV_PY=", start)
        block = source[start:end] + '\nprintf "%s:%s:%s:%s" "$LOCAL_ONLY" "$SKIP_TESTS" "$DO_BUILD" "$DO_INSTALL"'
        for flags, expected in (([], "0:0:1:1"), (["--local-only"], "1:0:1:1")):
            import os
            env = dict(os.environ, SF_PUBLIC_REGRESSION="0")
            result = subprocess.run(["/bin/bash", "-c", block, "fixture", *flags],
                                    capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, expected)


if __name__ == "__main__":
    unittest.main()


def _ceiling_line_problems(line):
    """真渲染那侧的上限公式该长什么样：必须对绝对上限与产品常量取小。缺任何一侧都算问题。"""
    problems = []
    if line is None:
        return ["找不到上限赋值（公式被挪走或整行删掉）"]
    if "min(" not in line:
        problems.append("上限不是取小 → 判据回到单向跟着常量走")
    if "GAP_CEILING_PX" not in line:
        problems.append("上限里没了绝对值 → 常量改大就能把松垮间距判成合理（台账 G07）")
    if "BOTTOM_ROW_GAP" not in line:
        problems.append("上限里没了产品常量 → 今天的收紧口径漂移")
    return problems


class TestBottomGapCeilingShape(SFCase):
    """像素关卡 `main()` 里那行上限公式的形状锁。

    为什么这里必须用源码形状锁而不是行为断言（§6 第 2 条要求写明守的是什么）：
    这条公式的唯一调用点在 `main()`，而 `main()` 要真建窗口离屏渲染才走到；
    `--self-test` 按它自己的契约**不许导入产品模块**（那条解耦本身是被验对象），
    所以自检永远看不见这一行 —— 行为断言在这个形状上拿不到输入。
    于是出现过这样一局：摘掉 `min(` 后全链路没有任何一条用例能变红。
    同族先例：§5.7 的「净空公式只许有一份实现」。
    """

    TOOL = "verify_bottom_gap_px.py"

    def _real_ceiling_line(self):
        import pathlib as pl
        import re
        src = (pl.Path(__file__).resolve().parent.parent / "tools" / self.TOOL).read_text()
        for line in src.splitlines():
            if re.search(r"^\s*ceiling\s*=\s*", line):
                return line
        return None

    def test_ceiling_line_keeps_both_sides_of_the_min(self):
        problems = _ceiling_line_problems(self._real_ceiling_line())
        self.assertEqual(problems, [], "上限公式放宽路径重新打开：" + "；".join(problems))

    def test_the_shape_lock_itself_can_fail(self):
        """三条放宽写法各演一遍，锁必须逐条抓到（不然它就是条永不失败的检查）。"""
        for bad in ("        ceiling = R.BOTTOM_ROW_GAP + 3",          # 摘掉 min：跟着常量跑
                    "        ceiling = GAP_CEILING_PX + R.BOTTOM_ROW_GAP",  # 绝对值被加成而不是取小
                    "        ceiling = max(GAP_CEILING_PX, R.BOTTOM_ROW_GAP + 3)",
                    None):
            with self.subTest(line=bad):
                self.assertTrue(_ceiling_line_problems(bad),
                                "这条锁抓不到该种的错：%r" % (bad,))


class TestFeedbackWorkerAllowlistParity(SFCase):
    """客户端往诊断包里放的文件，服务端白名单必须认；两边的“可缺省”名单也必须一致。

    守的是跨语言契约：服务端是 JS，没有可调用的 Python 行为，只能读它的源码取名单。
    事故（2026-10-26）：1.4.104 起客户端固定带 feedback_ui.json，服务端白名单停在 10-20，
    每个完整反馈都被 422 diagnostic_member 拒收，用户只看到“上传失败”，两边各自的测试都是绿的。
    """

    @staticmethod
    def _worker_source():
        return (ROOT / "services" / "feedback-worker" / "src" / "index.mjs").read_text(encoding="utf-8")

    @classmethod
    def _worker_json_names(cls):
        import re
        block = re.search(r"const jsonNames = new Set\(\[(.*?)\]\);", cls._worker_source(), re.S)
        assert block, "服务端源码里找不到 jsonNames 白名单：解析失效，不是对账通过"
        return set(re.findall(r"'([a-z_]+\.json)'", block.group(1)))

    @classmethod
    def _worker_optional_names(cls):
        import re
        line = re.search(r"if \(\[([^\]]*)\]\.includes\(name\)\) continue;", cls._worker_source())
        assert line, "服务端源码里找不到可缺省名单：解析失效，不是对账通过"
        return set(re.findall(r"'([a-z_]+\.json)'", line.group(1)))

    def test_every_file_the_client_ships_is_accepted_by_the_worker(self):
        from sf_feedback_bundle import DIAGNOSTIC_JSON
        from sf_feedback_v3 import V3_DIAGNOSTIC_FILES
        missing = (set(DIAGNOSTIC_JSON) - set(V3_DIAGNOSTIC_FILES)) - self._worker_json_names()
        self.assertEqual(missing, set(), "客户端会带、服务端白名单不认（上传会被 422 拒收）：%s" % sorted(missing))

    def test_worker_does_not_accept_names_the_client_never_ships(self):
        from sf_feedback_bundle import DIAGNOSTIC_JSON
        from sf_feedback_v3 import V3_DIAGNOSTIC_FILES
        extra = self._worker_json_names() - (set(DIAGNOSTIC_JSON) - set(V3_DIAGNOSTIC_FILES))
        self.assertEqual(extra, set(), "服务端白名单多出客户端不认的名字：%s" % sorted(extra))

    def test_both_sides_agree_on_which_files_may_be_absent(self):
        from sf_feedback_bundle import OPTIONAL_DIAGNOSTICS
        self.assertEqual(self._worker_optional_names(), set(OPTIONAL_DIAGNOSTICS),
                         "两边对“可缺省文件”的名单不一致：旧版客户端的包会被一边接受、另一边拒收")

    def test_the_parser_reads_something_so_agreement_is_not_vacuous(self):
        self.assertGreaterEqual(len(self._worker_json_names()), 10)
        self.assertIn("feedback_ui.json", self._worker_json_names())

    @classmethod
    def _worker_rejections(cls):
        """服务端源码里每一处字面量 reject('码', 状态)：{码: 状态}（缺省状态 422，与 Rejection 的默认值一致）。"""
        import re
        found = {}
        for code, status in re.findall(r"reject\(\s*'([a-z_0-9]+)'\s*(?:,\s*(\d+))?\s*\)", cls._worker_source()):
            found[code] = int(status or 422)
        return found

    def test_the_client_tells_a_permanent_refusal_from_a_temporary_one_for_every_worker_code(self):
        # 事故形态（审查发现）：服务端新增或已有的拒绝码客户端认不出，用户被告知“稍后重试”，
        # 而同一份包永远过不了。这里按服务端实际会发的 (码, 状态) 逐个问客户端怎么归类。
        from sf_feedback_ui import _failure_kind
        rejections = self._worker_rejections()
        self.assertGreaterEqual(len(rejections), 60, "解析失效：读到的拒绝码太少，对账不能算通过")
        waiting = {"submission_in_progress", "lease_superseded", "retention_cleanup_in_progress",
                   "retention_cleanup_lease_lost"}
        # 这些是“服务端自己或上游出了问题”的 503，或请求太忙：客户端应当允许重试。
        for code, status in sorted(rejections.items()):
            kind = _failure_kind({"server_code": code, "http_status": status})
            if code in ("case_budget", "inbox_asset_capacity", "inbox_capacity"):
                self.assertEqual(kind, "full", code)
            elif code in ("identity_conflict", "remote_binding", "request_headers", "case_deleted",
                          "retention_case_not_found", "retention_intent_conflict", "retention_case_deleted",
                          "retention_receipt_conflict") or status in (413, 422):
                self.assertEqual(kind, "rejected", "%s(%s) 内容永远过不了，却被归成可重试" % (code, status))
            elif code in waiting or status in (400, 429, 503):
                self.assertEqual(kind, "retry", "%s(%s) 是暂时的，却被归成永久失败" % (code, status))
            else:
                self.fail("服务端的拒绝码 %s(%s) 没有归类预期，请决定它对用户算永久还是暂时" % (code, status))
