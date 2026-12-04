"""更新流程端口与真实 FloatWindow 的契约：端口调用的窗口方法必须真实存在。

起因（2026-11-30 iMac 排查）：_UpdateWindowControls.show_message 调用了窗口上
不存在的 show_update_message，测试用 Mock 当窗口，任何名字都接得住，缺陷随 1.4.120 发了出去。
"""

import ast
import os
import tempfile
from pathlib import Path
from unittest import mock

from tests._base import SFCase
from tests.test_power_v1410 import _WinCase

ROOT = Path(__file__).resolve().parents[1]


def _peek(host, name):
    """读真实窗口的更新端口：窗口没有公开出口，集中在这一处。"""
    return getattr(host, name)


def _wire(host, **members):
    """给流程控制器装上一次「正在下载」的现场，成员名写在关键字里可审查。"""
    for name, value in members.items():
        setattr(host, name, value)


def _target_attrs(class_name, holder_names=("_target", "_owner")):
    """收集类里 self._target.X / self._owner.X 形式用到的属性名。"""
    tree = ast.parse((ROOT / "stock_float_window.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            names = set()
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Attribute)
                        and isinstance(sub.value.value, ast.Name) and sub.value.value.id == "self"
                        and sub.value.attr in holder_names):
                    names.add(sub.attr)
            return names
    raise AssertionError("找不到类 %s" % class_name)


class UpdatePortWindowContractTests(SFCase):
    def test_every_window_method_used_by_update_controls_exists(self):
        import stock_float_window as m
        used = _target_attrs("_UpdateWindowControls")
        self.assertTrue(used, "AST 没收集到任何窗口方法，判据失效")
        missing = sorted(name for name in used if not hasattr(m.FloatWindow, name))
        self.assertEqual(missing, [], "更新端口调用了真实窗口没有的方法：%s" % missing)


class UpdateMessageReachesUserTests(_WinCase):
    """经真实窗口入口驱动，断言用户确实收到提示。只替换最末端的系统弹窗。"""

    def setUp(self):
        super().setUp()
        root = self.enterContext(tempfile.TemporaryDirectory(prefix="sf-update-msg-home-"))
        self.track_patch(mock.patch.dict(os.environ, {"HOME": root}))

    def _window(self):
        import stock_float_window as window_module
        staging = self.enterContext(tempfile.TemporaryDirectory(prefix="sf-update-msg-"))
        self.track_patch(mock.patch.object(window_module, "UPDATE_STAGING_DIR", staging))
        win = self.make_win()
        self.addCleanup(self._close, win)
        shown = []
        self.track_patch(mock.patch.object(
            type(win), "_show_update_message",  # 只替换最末端的系统弹窗
            lambda self, title, text, detail="": shown.append((title, text))))
        return win, shown

    @staticmethod
    def _close(win):
        _wire(win, _exit_persisted=True)  # 先关落盘再关窗，见 TESTING.md 第 11 条
        win.close()

    def test_manual_check_up_to_date_tells_user(self):
        import sf_update
        from sf_constants import APP_VERSION, RELEASE_SEQUENCE
        win, shown = self._window()
        port = _peek(win, "_update_port")
        same = sf_update.UpdateInfo(APP_VERSION, "", "https://github.com/x/y", 1, "a" * 64,
                                    release_sequence=RELEASE_SEQUENCE,
                                    published_at="2026-11-26T01:27:46Z")
        with mock.patch.object(type(port), "accepts_check", lambda self, token: True):
            win._handle_update_check(True, same, None)  # discipline-ok(R5): 后台检查结果进入窗口的真实入口，无公开替代
        self.assertIn(("检查更新", "当前已是最新版本。"), shown)

    def test_download_failure_tells_user(self):
        import sf_update
        win, shown = self._window()
        flow = _peek(_peek(win, "_update_port").flow, "_impl")
        update = sf_update.UpdateInfo("9.9.9", "", "https://github.com/x/y", 1, "a" * 64,
                                      release_sequence=99, published_at="2026-12-01T00:00:00Z")
        token = object()
        _wire(flow, _update=update, _manifest_verified=True, _download_active=True,
              _download_update=update, _download_token=token, _download_show_progress=True)
        win._handle_update_download(update, None, RuntimeError("断流"), token)  # discipline-ok(R5): 后台下载结果进入窗口的真实入口，无公开替代
        self.assertIn(("更新未完成", "下载或校验失败。"), shown)
