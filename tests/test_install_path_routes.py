# -*- coding: utf-8 -*-
"""首装路线的判据本身，每次提交都跑一遍（轻夹具，不碰 /Applications、不弹任何窗口）。

分工是这样切的：
  · `tests/test_installer_script_branches.py` 验**安装脚本自己**的四条行为（不用造卷）。
  · `tools/verify_install_paths.py` 的九条路线验**真产物装进真 DMG**之后用户手上剩什么，
    跑在发版链 3.8（要 ditto 71MB 真产物、造 HFS+ 卷）。
  · 这里补中间那一层：把**同一批路线函数**用几 KB 的签名替身跑在发版链之外，
    于是"判据自己会不会变成哑门"这件事在每次提交与 CI 上都能被看到，
    而不是等到发版那天才发现某条路线一直返回 True。

为什么轻夹具是正当的而不是缩水：路线要判的是图标、显示名、可执行位、标签是否递归清干净、
codesign 有没有牙、旧版有没有被动过、locale 站在哪一侧 —— 这几件事没有一件依赖产物是 71MB。
真产物那一档继续宣称"用户拿到的那一份"（默认档），这里只宣称"判据抓得住"。

前提坏掉时如实 skip 并说原因（这台机器不能 ad-hoc 签名 / 没有 UTF-8 locale /
LaunchServices 不可用），不假装通过。
"""
import sys
import tempfile
import types
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import verify_install_paths as VIP                  # noqa: E402
import test_runner as runner                       # noqa: E402

try:
    from _base import SFCase                         # noqa: E402
except ImportError:                                  # 以包形式被 discover 导入时
    from tests._base import SFCase                   # noqa: E402


class RouteCase(SFCase):
    def setUp(self):
        super().setUp()
        if not VIP.user_lang():
            self.skipTest("本机没有 UTF-8 locale：站在安全一侧跑这些路线没有意义")
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_routes_")
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)

    def assertRoute(self, pair, note):
        ok, detail = pair
        self.assertTrue(ok, "%s —— %s" % (note, detail))


class TestRoutesInProcess(RouteCase):
    """六条路线的主进程版本（轻夹具）。红 = 判据抓到缺陷，或脚本/夹具真的坏了。"""

    def test_run_timeout_kills_process_group_and_returns_explicit_timeout(self):
        class FakeProcess:
            pid = 4242

            def __init__(self):
                self.terminated = False
                self.killed = False
                self.stdout = mock.Mock(close=mock.Mock())
                self.stderr = mock.Mock(close=mock.Mock())

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(["fake"], timeout)

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waited = True
                return -15

        fake = FakeProcess()
        fake.waited = False
        with mock.patch.object(VIP.subprocess, "Popen", return_value=fake) as popen, \
                mock.patch.object(VIP.os, "killpg", side_effect=lambda *_: setattr(fake, "killed", True)) as killpg:
            rc, msg = VIP.run(["fake"], timeout=3)
        self.assertEqual(rc, 124)
        self.assertIn("超时（3s）", msg)
        self.assertTrue(getattr(fake, "killed", False))
        self.assertTrue(fake.waited)
        self.assertEqual(killpg.call_count, 2)
        popen.assert_called_once()

    def test_run_timeout_wait_timeout_is_still_explicit(self):
        class FakeProcess:
            pid = 4245
            stdout = None
            stderr = None

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(["fake"], timeout)

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(["fake"], timeout)

        with mock.patch.object(VIP.subprocess, "Popen", return_value=FakeProcess()), \
                mock.patch.object(VIP.os, "killpg", side_effect=lambda *_: None):
            rc, msg = VIP.run(["fake"], timeout=3)
        self.assertEqual(rc, 124)
        self.assertIn("进程组已强制终止", msg)

    def test_mount_reports_detach_failure_after_marker_write_failure(self):
        image = self.work / "marker-detach-failure.dmg"
        image.write_bytes(b"fixture")
        with mock.patch.object(VIP, "run", side_effect=[(0, "attached"), (1, "busy")]) as runner, \
                mock.patch.object(Path, "write_text", side_effect=OSError("read-only marker")):
            with self.assertRaisesRegex(VIP.NoFixture, "挂载状态记录失败.*卸载也失败.*busy"):
                VIP.mount(image, self.work / "marker-detach-failure-mount")
        self.assertEqual(runner.call_count, 2)

    def test_mount_detaches_when_marker_write_fails(self):
        image = self.work / "marker-failure.dmg"
        image.write_bytes(b"fixture")
        with mock.patch.object(VIP, "run", side_effect=[(0, "attached"), (0, "detached")]) as runner, \
                mock.patch.object(Path, "write_text", side_effect=OSError("read-only marker")):
            with self.assertRaisesRegex(VIP.NoFixture, "挂载状态记录失败.*read-only marker"):
                VIP.mount(image, self.work / "marker-failure-mount")
        self.assertEqual(runner.call_count, 2)
        self.assertIn("hdiutil", runner.call_args_list[1].args[0][0])
        self.assertIn("detach", runner.call_args_list[1].args[0])

    def test_run_timeout_ignores_process_group_already_gone(self):
        class FakeProcess:
            pid = 4243
            stdout = None
            stderr = None

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(["fake"], timeout)

            def wait(self, timeout=None):
                return -9

        with mock.patch.object(VIP.subprocess, "Popen", return_value=FakeProcess()), \
                mock.patch.object(VIP.os, "killpg", side_effect=ProcessLookupError):
            rc, msg = VIP.run(["fake"], timeout=3)
        self.assertEqual(rc, 124)
        self.assertIn("超时（3s）", msg)

    def test_run_timeout_ignores_process_group_gone_after_term(self):
        class FakeProcess:
            pid = 4244
            stdout = None
            stderr = None

            def __init__(self):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired(["fake"], timeout)
                raise subprocess.TimeoutExpired(["fake"], timeout)

            def wait(self, timeout=None):
                return -9

        with mock.patch.object(VIP.subprocess, "Popen", return_value=FakeProcess()), \
                mock.patch.object(VIP.os, "killpg", side_effect=[None, ProcessLookupError]):
            rc, msg = VIP.run(["fake"], timeout=3)
        self.assertEqual(rc, 124)
        self.assertIn("超时（3s）", msg)

    def test_unmount_nonzero_failure_is_explicit(self):
        mountpoint = self.work / "failed-unmount"
        mountpoint.mkdir()
        marker = mountpoint.with_name(mountpoint.name + VIP.MOUNT_MARKER)
        marker.write_text("fixture", encoding="utf-8")
        with mock.patch.object(VIP, "run", return_value=(1, "busy")):
            with self.assertRaisesRegex(VIP.NoFixture, "卸载失败.*busy"):
                VIP.unmount(mountpoint)
        self.assertTrue(marker.exists())

    def test_mount_timeout_reports_clear_failure(self):
        image = self.work / "timeout.dmg"
        image.write_bytes(b"fixture")
        with mock.patch.object(VIP, "run", return_value=(124, "超时（3s）: /usr/bin/hdiutil")) as runner:
            with self.assertRaisesRegex(VIP.NoFixture, "挂载超时.*3s"):
                VIP.mount(image, self.work / "mount-timeout")
        runner.assert_called_once()

    def test_unmount_timeout_reports_clear_failure(self):
        mountpoint = self.work / "mounted"
        mountpoint.mkdir()
        (mountpoint.with_name(mountpoint.name + VIP.MOUNT_MARKER)).write_text("fixture", encoding="utf-8")
        with mock.patch.object(VIP, "run", return_value=(124, "超时（3s）: /usr/bin/hdiutil")):
            with self.assertRaisesRegex(VIP.NoFixture, "卸载超时.*3s"):
                VIP.unmount(mountpoint)

    def test_kill_by_path_returns_when_the_standin_is_already_gone(self):
        with mock.patch.object(VIP, "run", side_effect=[(1, "no match"), (1, "no match")]) as runner, \
                mock.patch.object(VIP.time, "sleep") as sleeper:
            VIP.kill_by_path("gone-standin", timeout=1)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_not_called()

    def test_kill_by_path_waits_once_for_a_terminating_standin(self):
        with mock.patch.object(VIP, "run", side_effect=[(0, "killed"), (0, "still running"),
                                                          (1, "gone")]) as runner:
            VIP.kill_by_path("terminating-standin", timeout=1)
        self.assertEqual(runner.call_count, 3)

    def test_R0_名字同源(self):
        self.assertRoute(VIP.check_name_source(), "R0 应当过：两代顶层名都钉着")

    def test_R1_curl_一行零放行(self):
        self.assertRoute(VIP.check_curl_route(self.work), "R1 应当过：curl 路线天生无标签")

    def test_R2_卷内双击安装(self):
        self.assertRoute(VIP.check_dmg_launcher_route(self.work, fixture="light"),
                         "R2 应当过：脚本能双击、装完递归无标签、日志落盘")

    def test_R2_accepts_written_finder_info_when_system_keeps_extension_visible(self):
        with mock.patch.object(VIP.AIC, "check", return_value=(True, "图标和 FinderInfo 已读回")), \
                mock.patch.object(VIP.AIC, "finder_info_extension_hidden", return_value=True), \
                mock.patch.object(VIP.AIC, "extension_hidden", return_value=False):
            self.assertRoute(VIP.check_dmg_launcher_route(self.work, fixture="light"),
                             "R2 的硬判据是 FinderInfo 位，显示所有扩展名不应阻断安装路线")

    def test_R2b_老用户升级(self):
        self.assertRoute(VIP.check_upgrade_route(self.work, fixture="light"),
                         "R2b 应当过：旧版整份进废纸篓、新版在位")

    def test_R2d_坏包只报什么都没动(self):
        self.assertRoute(VIP.check_corrupt_source_route(self.work, fixture="light"),
                         "R2d 应当过：校验排在破坏之前")

    def test_R2e_清不掉的标签不许报成功(self):
        self.assertRoute(VIP.check_untaggable_scope_route(self.work, fixture="light"),
                         "R2e 应当过：清不掉的标签会如实失败并把旧版放回原位")

    def test_R2c_旧版在跑时停下等(self):
        ok, detail = VIP.check_running_instance_route(self.work, fixture="light")
        if not ok and ("不能 ad-hoc 签名" in detail or "LaunchServices" in detail
                       or "拉不起替身" in detail or "替身没能起来" in detail):
            self.skipTest("这台机器的 LaunchServices / 签名不可用，这一条测不了：%s" % detail[-200:])
        self.assertTrue(ok, "R2c 应当过：旧版在跑就必须停下且什么都没动 —— %s" % detail)

    def test_R4_助手认两代包名(self):
        self.assertRoute(VIP.check_helper_accepts_both_names(self.work),
                         "R4 应当过：两代顶层名都能解到签名校验")

    def test_helper_route_rejects_non_utf8_locale(self):
        with mock.patch.object(VIP, "user_lang", return_value="C"):
            ok, detail = VIP.check_helper_accepts_both_names(self.work)
        self.assertFalse(ok)
        self.assertIn("UTF-8 locale", detail)

        with mock.patch.object(VIP, "user_lang", return_value=None), \
                mock.patch.object(VIP, "run_helper", side_effect=AssertionError("helper ran")):
            with self.assertRaises(VIP.NoFixture):
                VIP.check_helper_accepts_both_names(self.work)


    def test_safe_fixture_and_command_failures_are_explicit(self):
        with mock.patch.object(VIP.subprocess, "run", side_effect=OSError("locale unavailable")):
            self.assertIsNone(VIP.user_lang())
        with mock.patch.object(VIP, "user_lang", return_value=None):
            env = VIP.install_env(self.work, "no-locale", lang="auto")
        self.assertNotIn("LANG", env)

        with mock.patch.object(VIP, "run", return_value=(1, "immutable denied")):
            with self.assertRaisesRegex(VIP.NoFixture, "上不了 uchg"):
                VIP.make_immutable(self.work / "fixture")
            with self.assertRaisesRegex(VIP.NoFixture, "贴不上标签"):
                VIP.stamp_quarantine(self.work / "fixture")
            with self.assertRaisesRegex(VIP.NoFixture, "算哈希失败"):
                VIP.sha256_of(self.work / "fixture")

        with mock.patch.object(VIP.subprocess, "Popen", side_effect=OSError("missing command")):
            self.assertEqual(VIP.run(["missing"]), (127, "无法执行 missing: missing command"))
        with self.assertRaisesRegex(VIP.NoFixture, "不认识的 fixture"):
            VIP.build_user_dmg(self.work, "unknown-fixture", fixture="unknown")

    def test_curl_route_refuses_failed_download_before_unpacking(self):
        with mock.patch.object(VIP, "run", side_effect=[(0, "zipbed"), (1, "curl unavailable")]):
            ok, detail = VIP.check_curl_route(self.work)
        self.assertFalse(ok)
        self.assertIn("curl 取包失败", detail)

    def test_helper_route_has_installation_budget(self):
        method = type(self).test_helper_route_skips_without_locale_before_fixture
        self.assertEqual(method._sf_timeout, 270.0)  # discipline-ok(R5): 240秒DMG路线工具预算后必须留30秒结果收尾余量。

    @runner.test_timeout(270.0)
    def test_helper_route_skips_without_locale_before_fixture(self):
        with mock.patch.object(VIP, "user_lang", return_value=None), \
                mock.patch.object(VIP, "run_helper", side_effect=AssertionError("helper ran")):
            with self.assertRaises(VIP.NoFixture):
                VIP.check_helper_accepts_both_names(self.work)


        image, _ = VIP.build_user_dmg(self.work, "appearance-oracle", fixture="light")
        with mock.patch.object(VIP.AIC, "check", return_value=(False, "wrong icon")):
            ok, detail = VIP.check_dmg_launcher_route(image.parent / "route-work",
                                                      fixture="light")
        self.assertFalse(ok)
        self.assertIn("外观", detail)

    def test_候选DMG安装器外观错误仍拒绝(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-appearance", fixture="light")
        with mock.patch.object(VIP.AIC, "check_icon", return_value=(False, "wrong icon")):
            ok, detail = VIP.verify_prepared_dmg(image, self.work / "prepared-appearance-check",
                                                 smoke_runner=lambda _app: (0, {}))
        self.assertFalse(ok)
        self.assertIn("外观", detail)

    def test_轻量DMG成功卸载后不重复卸载可写卷(self):
        with mock.patch.object(VIP, "run", wraps=VIP.run) as runner:
            VIP.build_user_dmg(self.work, "single-detach", fixture="light")
        writable_detaches = [
            call for call in runner.call_args_list
            if call.args[0][:3] == ["/usr/bin/hdiutil", "detach", "-force"]
            and str(call.args[0][-1]).endswith("rw-mount")
        ]
        self.assertEqual(len(writable_detaches), 1,
                         "可写卷正常卸载后 finally 不应再发起第二次 detach")

    def _assert_writable_dmg_failure(self, tag, replies, expected):
        """用最小 hdiutil 返回序列覆盖可写 FinderInfo 中间镜像的拒绝路径。"""
        launcher = self.work / (tag + ".command")
        launcher.write_text(
            '#!/bin/sh\nOFFICIAL_CERT_SHA1="BF4480229378EEAF31022C6E377200F149F87D20"\n',
            encoding="utf-8")
        launcher.chmod(0o755)
        source = self.work / (tag + ".app")
        source.mkdir()
        with mock.patch.object(VIP, "light_signed_app", return_value=(source, "pin")), \
                mock.patch.object(VIP, "launcher_script", return_value=launcher), \
                mock.patch.object(VIP.AIC, "apply_icon"), \
                mock.patch.object(VIP.AIC, "hide_extension"), \
                mock.patch.object(VIP, "run", side_effect=replies):
            with self.assertRaisesRegex(VIP.NoFixture, expected):
                VIP.build_user_dmg(self.work, tag, fixture="light")

    def test_轻量DMG可写镜像创建挂载卸载和转换失败都会拒绝(self):
        cases = (
            ("rw-create-failure", [(0, "copied"), (1, "create failed")], "造可写 DMG 失败"),
            ("rw-attach-failure", [(0, "copied"), (0, "created"), (1, "attach failed")],
             "挂载可写 DMG 失败"),
            ("rw-detach-failure", [(0, "copied"), (0, "created"), (0, "attached"),
                                   (1, "detach failed"), (0, "cleaned")], "卸载可写 DMG 失败"),
            ("rw-convert-failure", [(0, "copied"), (0, "created"), (0, "attached"),
                                    (0, "detached"), (1, "convert failed")], "压缩最终 DMG 失败"),
        )
        for tag, replies, expected in cases:
            with self.subTest(tag=tag):
                self._assert_writable_dmg_failure(tag, replies, expected)

    def test_已准备候选DMG必须经挂载后结构外观安装与启动复验(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared", fixture="light")
        observed = []

        def smoke_runner(app):
            observed.append(app)
            return 0, {"fixture": True}

        self.assertRoute(VIP.verify_prepared_dmg(
            image, self.work / "prepared-check", smoke_runner=smoke_runner),
            "候选 DMG 应当具备完整卷内结构、正确安装器外观且能完成安装")
        self.assertEqual(observed, [self.work / "prepared-check" / "prepared-apps" / VIP.CURRENT_APP_NAME],
                         "启动验收必须针对一键安装刚装出的那一份，而不是源包")

    def test_候选DMG安装后启动失败必须拒绝发布(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-startup-fail", fixture="light")
        ok, detail = VIP.verify_prepared_dmg(
            image, self.work / "prepared-startup-fail-check",
            smoke_runner=lambda _app: (1, {"fixture": "startup-failed"}))
        self.assertFalse(ok, "安装后应用起不来时，候选 DMG 不应通过：%s" % detail)
        self.assertIn("首次启动", detail)

    def test_候选DMG缺失时拒绝(self):
        ok, detail = VIP.verify_prepared_dmg(self.work / "missing.dmg", self.work / "missing-check")
        self.assertFalse(ok)
        self.assertIn("不存在", detail)

    def test_候选DMG根目录交付物不全时拒绝(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-missing", fixture="light")
        with mock.patch.object(VIP, "mount") as mount:
            def populate(_image, at):
                (at / VIP.CURRENT_APP_NAME).mkdir(parents=True)
            mount.side_effect = populate
            ok, detail = VIP.verify_prepared_dmg(image, self.work / "prepared-missing-check")
        self.assertFalse(ok)
        self.assertIn("缺少交付文件", detail)

    def test_候选DMG错误的Applications替身会拒绝(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-applications", fixture="light")
        with mock.patch.object(VIP, "mount") as mount:
            def populate(_image, at):
                (at / VIP.CURRENT_APP_NAME).mkdir(parents=True)
                for name in ("README.md", "SECURITY.md", "LICENSE", "NOTICE.md"):
                    (at / name).write_text(name, encoding="utf-8")
                (at / "docs").mkdir()
                (at / "docs" / "INSTALL.md").write_text("install", encoding="utf-8")
                (at / "Applications").symlink_to("/tmp")
            mount.side_effect = populate
            ok, detail = VIP.verify_prepared_dmg(image, self.work / "prepared-applications-check")
        self.assertFalse(ok)
        self.assertIn("Applications", detail)

    def test_轻量候选夹具缺官方证书钉住时拒绝造卷(self):
        bad_script = self.work / "installer.command"
        bad_script.write_text("#!/bin/sh\n", encoding="utf-8")
        bad_script.chmod(0o755)
        with mock.patch.object(VIP, "launcher_script", return_value=bad_script):
            with self.assertRaises(VIP.NoFixture):
                VIP.build_user_dmg(self.work, "missing-pin", fixture="light")

    def test_候选DMG没有UTF8用户环境时拒绝(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-no-locale", fixture="light")
        with mock.patch.object(VIP, "user_lang", return_value=None):
            ok, detail = VIP.verify_prepared_dmg(image, self.work / "prepared-no-locale-check",
                                                 smoke_runner=lambda _app: (0, {}))
        self.assertFalse(ok)
        self.assertIn("UTF-8 locale", detail)

    def test_候选DMG默认使用冻结应用冒烟器(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-default-smoke", fixture="light")
        fake_smoke = types.SimpleNamespace(run_smoke=lambda _app: (0, {"fixture": True}))
        with mock.patch.dict(sys.modules, {"smoke_frozen_app": fake_smoke}):
            self.assertRoute(VIP.verify_prepared_dmg(image, self.work / "prepared-default-smoke-check"),
                             "未注入冒烟器时必须导入并使用冻结应用冒烟器")

    def test_候选DMG安装器的外观标签安装和日志失败都会拒绝(self):
        image, _ = VIP.build_user_dmg(self.work, "prepared-failures", fixture="light")
        failures = (
            ("外观", {"AIC.check": (False, "wrong icon")}),
            ("来历标签", {"has_quarantine": True}),
            ("一键安装失败", {"run_from_volume": (1, "broken", "zh_CN.UTF-8")}),
            ("没有装出应用", {"run_from_volume": (0, "", "zh_CN.UTF-8")}),
        )
        for expected, overrides in failures:
            with self.subTest(expected=expected):
                work = self.work / ("failure-" + expected)
                with mock.patch.object(VIP, "AIC", types.SimpleNamespace(check=lambda _script: (True, ""))), \
                        mock.patch.object(VIP, "has_quarantine", return_value=False), \
                        mock.patch.object(VIP, "run_from_volume", return_value=(0, "", "zh_CN.UTF-8")):
                    patches = []
                    if "AIC.check" in overrides:
                        patches.append(mock.patch.object(VIP, "AIC", types.SimpleNamespace(
                            check=lambda _script: overrides["AIC.check"])))
                    for name in ("has_quarantine", "run_from_volume"):
                        if name in overrides:
                            patches.append(mock.patch.object(VIP, name, return_value=overrides[name]))
                    for patcher in patches:
                        patcher.start()
                    try:
                        ok, detail = VIP.verify_prepared_dmg(image, work,
                                                             smoke_runner=lambda _app: (0, {}))
                    finally:
                        for patcher in reversed(patches):
                            patcher.stop()
                self.assertFalse(ok, detail)
                self.assertIn(expected, detail)

    def test_light_fixture_returns_a_signed_source_for_post_install_checks(self):
        image, source = VIP.build_user_dmg(self.work, "post-install-source", fixture="light")
        self.assertTrue(image.is_file())
        self.assertTrue(source.is_dir())

    def test_候选DMG安装后残留标签与缺日志都会拒绝(self):
        image, source = VIP.build_user_dmg(self.work, "prepared-post-install", fixture="light")
        for expected, keep_logs, quarantine in (
            ("仍有来历标签", True, (True, "Info.plist")),
            ("没有安装日志", False, (False, "")),
        ):
            with self.subTest(expected=expected):
                work = self.work / ("post-install-" + expected)

                def install_then_inject(_script, _work, target_dir, **_kwargs):
                    target = target_dir / VIP.CURRENT_APP_NAME
                    import shutil
                    shutil.copytree(source, target)
                    if keep_logs:
                        logs = VIP.route_home(work, "prepared-apps") / "Library" / "Logs"
                        logs.mkdir(parents=True, exist_ok=True)
                        (logs / "install.log").write_text("ok", encoding="utf-8")
                    return 0, "", "zh_CN.UTF-8"

                with mock.patch.object(VIP, "run_from_volume", side_effect=install_then_inject), \
                        mock.patch.object(VIP, "has_quarantine_anywhere", return_value=quarantine):
                    ok, detail = VIP.verify_prepared_dmg(image, work,
                                                         smoke_runner=lambda _app: (0, {}))
                self.assertFalse(ok, detail)
                self.assertIn(expected, detail)


class TestRoutesHaveTeeth(RouteCase):
    """判据必须能红：这里只种**最便宜的一处**错，真验的是路线不是橡皮图章。

    （完整的一览表在 `verify_install_paths.py --self-test` 里，15 处种错并发跑。）
    """

    def test_核验只看包根时_R2e_必须红(self):
        body = VIP.launcher_script().read_text(encoding="utf-8")
        blind = body.replace('/usr/bin/xattr -rl "$STAGE"', '/usr/bin/xattr -l "$STAGE"')
        if blind == body:
            self.fail("种错没落地：脚本里找不到那条递归核验（判据本身已经变了）")
        ok, detail = VIP.check_untaggable_scope_route(self.work, script_text=blind,
                                                      fixture="light")
        self.assertFalse(ok, "把核验改成只看包根之后 R2e 还是绿的 —— 这道判据是哑门：%s" % detail)

    def test_C_locale_rejection_happens_before_fixture_signing(self):
        class SigningUnavailable:
            def __call__(self, *_args, **_kwargs):
                raise AssertionError("fixture signing must not run for C locale")

        with mock.patch.object(VIP, "light_signed_app", SigningUnavailable()):
            ok, detail = VIP.check_dmg_launcher_route(
                self.work, force_lang="C", fixture="light")
        self.assertFalse(ok)
        self.assertIn("UTF-8 locale", detail)

    def test_关卡退回C_locale时_R2必须红(self):
        ok, detail = VIP.check_dmg_launcher_route(self.work, force_lang="C",
                                                  fixture="light")
        self.assertFalse(ok, "关卡站在安全一侧却不报错，等于没测这一族缺陷：%s" % detail)


if __name__ == "__main__":
    unittest.main()
