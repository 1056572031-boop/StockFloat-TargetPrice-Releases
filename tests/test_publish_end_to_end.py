# -*- coding: utf-8 -*-
"""对外发布脚本的成功主流程端到端回归（本地假 GitHub，绝不碰真实 Release）。

背景（v1.4.17）：`tools/publish_update_release.py` 原先只测了"该拒绝时有没有拒绝"，
成功主流程（上传 ZIP → 复验 → 切 raw 清单指针 → 换旧客户端清单）从未被跑过。
而这条链是**每次 `./build_release.sh` 第 6 步自动执行**的：顺序一错就是"清单指向
一个还不存在的包"，线上用户点更新即失败 —— 最需要回归、又最容易被"反正每次都成功"
糊过去的一段。

做法：起一个本地 HTTP 服务器，按 GitHub Releases/Contents/Uploads API 的最小形状
应答，只把 `API_ROOT` / `UPLOAD_ROOT` 两个常量指过去；其余（`request()` 的真实
构造与解析、PUT/POST/DELETE 顺序、base64 载荷、大小复验、凭据头）全走真实代码路径。
"""

import base64
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import hashlib
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import warnings
import zipfile
import plistlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from tests._base import SFCase

# 首次发布时清单 GET 必然 404，urllib 造的 HTTPError 内部挂着临时文件，回收时
# 会报 ResourceWarning。只屏蔽这一条消息：其余 ResourceWarning 照旧要看得见。
@contextlib.contextmanager
def _quiet_http_error_warnings():
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=ResourceWarning,
                                message="Implicitly cleaning up <HTTPError")
        yield

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ARCHIVE_NAME = "StockFloatTargetPrice-1.4.17-macos.zip"
_archive_buffer = io.BytesIO()
with zipfile.ZipFile(_archive_buffer, "w") as _archive:
    _archive.writestr("Skyrocket.app/Contents/Info.plist", plistlib.dumps({
        "CFBundleShortVersionString": "1.4.17", "SkyrocketReleaseSequence": 10,
    }))
ARCHIVE_BYTES = _archive_buffer.getvalue()


def _load_publish_tool():
    path = ROOT / "tools" / "publish_update_release.py"
    spec = importlib.util.spec_from_file_location("publish_update_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _State:
    """假服务器看到的"线上"状态。"""

    def __init__(self):
        self.release = {"id": 77, "assets": []}
        self.blobs = {}            # 资产名 -> 收到的字节
        self.contents = {}         # 清单路径 -> {"sha", "content"}
        self.log = []              # [(method, 路由)]，按到达顺序
        self.last_headers = {}     # 最近一次请求的请求头
        self.content_refs = []
        self.next_asset_id = 900
        self.drop_asset_after_upload = False    # 模拟"传上去但服务端查不到"
        self.corrupt_archive_after_upload = False
        self.corrupt_contents_readback = False
        self.corrupt_release_body_readback = False
        self.fail_asset_download = False
        self.asset_download_status = 503        # fail_asset_download 时回的状态码
        self.truncate_downloads = 0             # 前 N 次读回只发一半就断线（IncompleteRead）
        self.download_attempts = 0
        self.manifest_name = "Skyrocket-update.json"
        self.base = ""

    def add(self, method, route):
        self.log.append((method, route))

    def routes(self):
        return [route for _, route in self.log]

    def asset_names(self):
        return [a["name"] for a in self.release["assets"]]


class _Handler(BaseHTTPRequestHandler):
    state = None

    def log_message(self, *args):            # 静音：测试输出不该夹 HTTP 访问日志
        pass

    @property
    def st(self):
        return type(self).state

    @property
    def tail(self):
        return urllib.parse.unquote(self.path)

    def _reply(self, code, payload=b""):
        self.send_response(code)
        if payload:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        headers = {k.lower(): v for k, v in self.headers.items()}
        if "/raw/" in self.tail:
            self.st.raw_headers = headers
            # 模拟公开 raw URL；它只读当前 Contents 内容，不走 authenticated API。
            entry = self.st.contents.get(self.st.manifest_name)
            if entry is None:
                return self._reply(404, b'{"message":"Not Found"}')
            return self._reply(200, entry["content"])
        self.st.last_headers = headers
        if "releases/tags/" in self.tail:
            self.st.add("GET", "release")
            release = dict(self.st.release)
            if self.st.corrupt_release_body_readback:
                release["body"] = "server-drift"
            return self._reply(200, json.dumps(release).encode())
        if "/contents/" in self.tail:
            self.st.add("GET", "contents")
            parsed = urllib.parse.urlsplit(self.path)
            ref = urllib.parse.parse_qs(parsed.query).get("ref")
            self.st.content_refs.append(ref)
            if ref != ["main"]:
                return self._reply(404, b'{"message":"manifest is not on the default branch"}')
            name = urllib.parse.unquote(parsed.path).rsplit("/contents/", 1)[1]
            entry = self.st.contents.get(name)
            if entry is None:
                return self._reply(404, b'{"message":"Not Found"}')
            content = entry["content"]
            if self.st.corrupt_contents_readback:
                content = b"X" + content[1:]
            return self._reply(200, json.dumps(
                {"sha": entry["sha"],
                 "content": base64.b64encode(content).decode()}).encode())
        match = re.search(r"/releases/assets/(\d+)$", self.tail)
        if match:
            asset_id = int(match.group(1))
            asset = next((item for item in self.st.release["assets"]
                          if item.get("id") == asset_id), None)
            if asset is None:
                return self._reply(404, b'{"message":"Not Found"}')
            # 清单资产（旧客户端那份）读回走同一个端点；故障注入与计数只针对版本 ZIP，
            # 否则正常流程里清单那一次读回也会被算进"重读次数"。
            is_archive = asset["name"].endswith("-macos.zip")
            if is_archive:
                self.st.download_attempts += 1
            if self.st.fail_asset_download:
                return self._reply(self.st.asset_download_status, b'{"message":"temporary failure"}')
            blob = self.st.blobs[asset["name"]]
            if is_archive and self.st.download_attempts <= self.st.truncate_downloads:
                # 声明完整长度、只发一半就关连接：客户端读到的正是 IncompleteRead。
                self.send_response(200)
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob[:len(blob) // 2])
                self.wfile.flush()
                self.close_connection = True
                return None
            return self._reply(200, blob)
        return self._reply(404, b'{"message":"Not Found"}')

    def do_POST(self):
        self.st.last_headers = {k.lower(): v for k, v in self.headers.items()}
        if "/assets" not in self.tail:
            return self._reply(405, b'{"message":"nope"}')
        self.st.add("POST", "upload")
        name = urllib.parse.parse_qs(self.tail.split("?", 1)[1]).get("name", [""])[0]
        body = self._body()
        self.st.blobs[name] = body
        if self.st.corrupt_archive_after_upload and name.endswith("-macos.zip"):
            self.st.blobs[name] = b"X" * len(body)
        asset_id = self.st.next_asset_id
        asset = {"id": asset_id, "name": name, "size": len(body),
                 "url": self.st.base + "/repos/test/releases/assets/%d" % asset_id}
        self.st.next_asset_id += 1
        if not self.st.drop_asset_after_upload:
            self.st.release["assets"].append(asset)
        return self._reply(201, json.dumps(asset).encode())

    def do_PATCH(self):
        self.st.last_headers = {k.lower(): v for k, v in self.headers.items()}
        if not re.search(r"/releases/\d+$", self.tail):
            return self._reply(405, b'{"message":"nope"}')
        self.st.add("PATCH", "release_body")
        self.st.release["body"] = json.loads(self._body()).get("body")
        return self._reply(200, json.dumps(self.st.release).encode())

    def do_PUT(self):
        self.st.last_headers = {k.lower(): v for k, v in self.headers.items()}
        if "/contents/" not in self.tail:
            return self._reply(405, b'{"message":"nope"}')
        self.st.add("PUT", "contents")
        payload = json.loads(self._body())
        name = self.tail.rsplit("/contents/", 1)[1]
        content = base64.b64decode(payload.get("content", ""))
        existing = self.st.contents.get(name)
        if existing is not None and payload.get("sha") != existing["sha"]:
            # 真实 GitHub 在缺 sha / sha 过期时拒绝覆盖，这里保持同等严格度
            return self._reply(409, b'{"message":"sha required"}')
        self.st.contents[name] = {"sha": "sha-%d" % len(content), "content": content}
        return self._reply(200, json.dumps(
            {"content": {"sha": self.st.contents[name]["sha"]}}).encode())

    def do_DELETE(self):
        self.st.last_headers = {k.lower(): v for k, v in self.headers.items()}
        match = re.search(r"/releases/assets/(\d+)$", self.tail)
        if not match:
            return self._reply(405, b'{"message":"nope"}')
        self.st.add("DELETE", "asset")
        asset_id = int(match.group(1))
        self.st.release["assets"] = [a for a in self.st.release["assets"]
                                     if a["id"] != asset_id]
        return self._reply(204)


class PublishEndToEndTest(SFCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _load_publish_tool()

    def setUp(self):
        super().setUp()
        self.state = _State()
        handler = type("_BoundHandler", (_Handler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.state.base = base
        self.raw_root = base + "/raw"
        self.state.manifest_name = self.tool.MANIFEST_PATH
        self.state.contents[self.tool.MANIFEST_PATH] = {
            "sha": "live-sha", "content": json.dumps({"version": "1.4.15", "published_at": "2026-11-19T00:00:00Z"}).encode()
        }
        roots = (self.tool.API_ROOT, self.tool.UPLOAD_ROOT)
        self.addCleanup(setattr_chain, self.tool, roots)
        self.addCleanup(setattr, self.tool, "DOWNLOAD_RETRY_PAUSE", self.tool.DOWNLOAD_RETRY_PAUSE)
        self.tool.DOWNLOAD_RETRY_PAUSE = 0.0     # 重读之间的等待在测试里不真睡
        self.tool.API_ROOT = base + "/repos/" + self.tool.REPO
        self.tool.UPLOAD_ROOT = base + "/repos/" + self.tool.REPO

    def _stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def _workspace(self, notes="修了几个问题", with_archive=True, manifest_notes=None, rollback_key=None):
        """造一份 build_release.sh 第 6 步交给脚本的资产目录。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        notes_file = root / "release_notes.txt"
        notes_file.write_text(notes, encoding="utf-8")
        assets = root / "update_assets"
        assets.mkdir()
        if with_archive:
            (assets / ARCHIVE_NAME).write_bytes(ARCHIVE_BYTES)
            app = root / "Skyrocket.app"
            (app / "Contents").mkdir(parents=True)
            (app / "Contents" / "Info.plist").write_bytes(b"app-fixture")
            dmg = root / "Skyrocket-1.4.17.dmg"
            dmg.write_bytes(b"dmg-fixture")
            (assets / "Skyrocket-V1.4.17.dmg").write_bytes(b"dmg-fixture")
            (assets / "Skyrocket-1.4.17-source.zip").write_bytes(b"source-fixture")
            (assets / "Skyrocket-1.4.17-SHA256SUMS.txt").write_bytes(b"checksum-fixture")
            (assets / self.tool.MANIFEST_PATH).write_text(
                json.dumps({"version": "1.4.17", "release_sequence": 10,
                            "published_at": "2026-11-20T00:00:00Z",
                            "notes": notes if manifest_notes is None else manifest_notes,
                            "archive": {
                                "url": "https://github.com/%s/releases/download/%s/%s" % (
                                    self.tool.REPO, self.tool.TAG, ARCHIVE_NAME),
                                "size": len(ARCHIVE_BYTES),
                                "sha256": hashlib.sha256(ARCHIVE_BYTES).hexdigest(),
                            }}), encoding="utf-8")
        if with_archive:
            from nacl.signing import SigningKey
            import sf_constants
            signing_key = rollback_key or SigningKey.generate()
            self.signing_key = signing_key
            self.enterContext(patch.object(sf_constants, "UPDATE_PUBLIC_KEY_B64",
                                           base64.b64encode(bytes(signing_key.verify_key)).decode()))
            manifest_path = assets / self.tool.MANIFEST_PATH
            prepared = json.loads(manifest_path.read_bytes())
            if rollback_key is not None:
                prepared["rollback_reason"] = "regression"
                prepared["published_at"] = "2026-11-21T00:00:00Z"
            manifest_path.write_text(json.dumps(self.tool.resign_manifest(
                prepared, signing_key, prepared["published_at"])), encoding="utf-8")
        # 真执行器、真核验器，只在临时 git 源树中运行；观测是协议夹具而非真机验收。
        quality = self.tool.quality_module()
        source = root / "source"
        source.mkdir()
        (source / "sf_constants.py").write_text(
            "APP_VERSION = '1.4.17'\nRELEASE_SEQUENCE = 10\n", encoding="utf-8")
        (source / "tools").mkdir()
        (source / "tools" / "release_sequence_ledger.json").write_text(json.dumps({
            "schema": 1,
            "releases": [{"version": "1.4.17", "sequence": 10, "status": "published" if rollback_key is not None else "allocated",
                          "skip_reason": "synthetic fixture"}],
        }), encoding="utf-8")
        app = source / "dist" / "Skyrocket.app"
        (app / "Contents").mkdir(parents=True)
        with (app / "Contents" / "Info.plist").open("wb") as stream:
            import plistlib
            plistlib.dump({"CFBundleShortVersionString": "1.4.17",
                           "SkyrocketReleaseSequence": 10}, stream)
        subprocess.run(["git", "init", "--quiet", str(source)], check=True,
                       capture_output=True,
                       env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        (source / "probe.py").write_text("print('protocol fixture')\n", encoding="utf-8")
        fixture_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "add", "sf_constants.py", "tools/release_sequence_ledger.json",
                        "dist/Skyrocket.app/Contents/Info.plist", "probe.py"], cwd=source,
                       check=True, capture_output=True, env=fixture_env)
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "--quiet", "-m", "fixture"], cwd=source,
                       check=True, capture_output=True, env=fixture_env)
        receipt_path = quality.run_command(source, root / "sessions", ["/usr/bin/true"], 3)
        receipt = quality.load(receipt_path)
        reference = receipt_path.relative_to(root).as_posix()
        record = quality.template()
        record.update({
            "intent": "离线发布协议测试，不证明产品真机验收", "scope": ["probe.py"],
            "acceptance": ["发布前证据可核验"],
            "acceptance_map": [{"acceptance": "发布前证据可核验", "evidence_index": 0}],
            "verification_evidence": [{"command": shlex.join(receipt["argv"]),
                                       "exit_code": 0, "receipt": reference}],
        })
        if with_archive:
            record.update({
                "status": "release_candidate",
                "release_qualification": {**record["release_qualification"],
                                           "stage": "pre_release"},
                "release_artifacts": {
                    "version": "1.4.17",
                    "roles": {
                        "app": {"path": "Skyrocket.app"},
                        "dmg": {"path": "Skyrocket-1.4.17.dmg"},
                        "zip": {"path": "update_assets/" + ARCHIVE_NAME},
                        "ota_manifest": {"path": "update_assets/" + self.tool.MANIFEST_PATH},
                    },
                    "ota": {"archive_role": "zip", "manifest_role": "ota_manifest"},
                },
                "artifact_fingerprint": {"artifacts": [
                    {"path": "Skyrocket.app"},
                    {"path": "Skyrocket-1.4.17.dmg"},
                    {"path": "update_assets/" + ARCHIVE_NAME},
                    {"path": "update_assets/" + self.tool.MANIFEST_PATH},
                ]},
                "unverified_limitations": ["仅合成协议夹具；产品真实场景全部未执行"],
            })
            receipt_hash = quality.sha256_file(receipt_path)
            # 保留政策模板：四专项永久排除与 Intel 能力边界均不代表通过；
            # OTA rollback 仍 required=true，仅发布前阶段允许待验证。
            artifact_hashes = {
                role: quality.artifact_token(source.parent / path)["sha256"]
                for role, path in {
                    "app": "Skyrocket.app", "dmg": "Skyrocket-1.4.17.dmg",
                    "zip": "update_assets/" + ARCHIVE_NAME,
                    "ota_manifest": "update_assets/" + self.tool.MANIFEST_PATH,
                }.items()
            }
            for name in quality.RELEASE_PRE_SCENARIOS:
                signals = quality.SCENARIO_SIGNALS[name]
                record["scenarios"][quality.SCENARIOS.index(name)].update(
                    status="passed", required=True,
                    observation={
                        "source": receipt["source_start"],
                        "device_id": receipt["machine"]["device_id"],
                        "observer": "offline-protocol-fixture",
                        "procedure": "synthetic release candidate protocol",
                        "observed_at": receipt["ended_at"],
                        "artifact_sha256": artifact_hashes["zip"],
                        "signals": {signal: True for signal in signals},
                        "attachments": [{"path": reference, "sha256": receipt_hash}],
                    },
                    receipts=[reference])
        record_path = root / "change.json"
        quality.atomic_json(record_path, record)
        if with_archive:
            quality.atomic_json(record_path.with_suffix(".manifest.json"),
                                quality.manifest(source, record, root))
        self.enterContext(patch.object(self.tool, "SOURCE_ROOT", source))
        self.enterContext(patch.dict(os.environ, {"SF_QUALITY_RECORD": str(record_path)}))
        return assets, notes_file

    def _write_signed(self, path, metadata):
        signed = self.tool.resign_manifest(metadata, self.signing_key, metadata["published_at"])
        path.write_text(json.dumps(signed), encoding="utf-8")
        return signed

    def _publish(self, assets, notes_file, token="local-test-token", extra=()):
        out = io.StringIO()
        with patch.object(self.tool, "github_token", return_value=token), \
             patch.object(sys, "argv", ["publish_update_release.py",
                                        "--assets", str(assets),
                                        "--notes", str(notes_file), *extra]), \
             patch.object(self.tool, "RAW_MANIFEST_URL",
                          self.raw_root + "/manifest"), \
             contextlib.redirect_stdout(out), _quiet_http_error_warnings():
            self.tool.main()
        return out.getvalue()

    # ---- 成功主流程 ----
    def test_publish_sequence_is_upload_verify_pointer_then_legacy(self):
        assets, notes = self._workspace()
        text = self._publish(assets, notes)
        self.assertEqual(self.state.routes(),
                         ["release", "contents", "upload", "release",          # 读取线上版本后传 ZIP 并复验
                          "release_body", "release",                 # 写入并读回 GitHub Release 正文
                          "contents", "contents",       # GET/PUT/读回清单指针
                          "release", "upload", "release",          # 换旧客户端清单
                          "contents"],                                # 发布后读回仓库侧清单
                         "顺序错了就等于清单指向还不存在的包，或公开说明与清单不同步")
        self.assertTrue(self.state.content_refs)
        self.assertTrue(all(ref == ["main"] for ref in self.state.content_refs),
                        "清单读回必须固定 main，不能读默认分支后碰运气降级")
        self.assertIn("published_archive=%s" % ARCHIVE_NAME, text)
        self.assertIn("published_manifest_pointer", text)
        # 「打印 published」不等于「线上生效」：读回必须真的发生并给出结论
        self.assertIn("读回通过", text, "宣布成功之前没有权威读回，成功与失败看起来一模一样")

    def test_completed_publish_can_resume_with_original_quality_evidence(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        original = (assets / self.tool.MANIFEST_PATH).read_bytes()
        self._publish(assets, notes, extra=("--resume",))
        self.assertEqual(self.state.contents[self.tool.MANIFEST_PATH]["content"], original)

    def test_completed_publish_resume_rejects_unrelated_ledger_change(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        ledger = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
        data = json.loads(ledger.read_text(encoding="utf-8"))
        data["releases"][0]["notes"] = "unexpected modification"
        ledger.write_text(json.dumps(data), encoding="utf-8")
        self.state.log.clear()
        with self.assertRaisesRegex(SystemExit, "未申报改动"):
            self._publish(assets, notes, extra=("--resume",))
        self.assertFalse(any(method in ("PUT", "POST", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_completed_publish_resume_rejects_unsafe_lock_and_missing_ledger(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        ledger = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
        lock = ledger.with_name(ledger.name + ".lock")
        lock.write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "未申报改动"):
            self._publish(assets, notes, extra=("--resume",))
        lock.write_text("", encoding="utf-8")
        ledger.unlink()
        with self.assertRaisesRegex(SystemExit, "未申报改动"):
            self._publish(assets, notes, extra=("--resume",))

    def test_resume_rejects_ledger_transition_for_different_identity(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        quality = self.tool.quality_module()
        self.assertEqual(quality.published_ledger_transition(self.tool.SOURCE_ROOT, "other", 10), set())

    def test_beta_to_stable_promotion_preserves_quality_binding(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        record_path = pathlib.Path(os.environ["SF_QUALITY_RECORD"])
        quality = self.tool.quality_module()
        record = quality.load(record_path)
        candidate = json.loads(manifest.read_bytes())
        candidate["stage"] = "beta"
        candidate = self._write_signed(manifest, candidate)
        quality.atomic_json(record_path.with_suffix(".manifest.json"),
                            quality.manifest(self.tool.SOURCE_ROOT, record, record_path.parent))
        self._publish(assets, notes)
        candidate["stage"] = "stable"
        candidate["published_at"] = "2026-11-21T00:00:00Z"
        candidate = self._write_signed(manifest, candidate)
        quality.atomic_json(record_path.with_suffix(".manifest.json"),
                            quality.manifest(self.tool.SOURCE_ROOT, record, record_path.parent))
        self._publish(assets, notes)
        live = json.loads(self.state.contents[self.tool.MANIFEST_PATH]["content"])
        self.assertEqual(live, candidate)

    def test_main_rejects_untrusted_ledger_and_missing_live_version(self):
        for case, expected in (("ledger", "默认账本"), ("withdrawn", "已撤回"),
                               ("live", "缺少有效 version")):
            with self.subTest(case=case):
                assets, notes = self._workspace()
                manifest = assets / self.tool.MANIFEST_PATH
                metadata = json.loads(manifest.read_bytes())
                if case == "withdrawn":
                    ledger = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
                    contents = json.loads(ledger.read_bytes())
                    contents["releases"][0]["status"] = "withdrawn"
                    ledger.write_text(json.dumps(contents), encoding="utf-8")
                if case == "live":
                    self.state.contents[self.tool.MANIFEST_PATH] = {
                        "sha": "live", "content": b"{}"}
                extra = ("--ledger", str(self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json")) if case == "ledger" else ()
                self.state.log.clear()
                with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), metadata["version"])):
                    with self.assertRaisesRegex(SystemExit, expected):
                        self._publish(assets, notes, extra=extra)
                self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                                     for method, _ in self.state.log))

    def test_quality_binding_rejects_wrong_recorded_manifest_digest(self):
        assets, notes = self._workspace()
        record_path = pathlib.Path(os.environ["SF_QUALITY_RECORD"])
        quality = self.tool.quality_module()
        evidence_path = record_path.with_suffix(".manifest.json")
        evidence = quality.load(evidence_path)
        evidence["release_artifacts"]["roles"]["ota_manifest"]["content_sha256"] = "0" * 64
        quality.atomic_json(evidence_path, evidence)
        with self.assertRaisesRegex(SystemExit, "字节与质量绑定不一致"):
            self.tool.publication_snapshot(assets / ARCHIVE_NAME, assets / self.tool.MANIFEST_PATH, notes)

    def test_quality_transition_rejects_malformed_committed_ledger_and_git_error(self):
        assets, notes = self._workspace()
        del assets, notes
        quality = self.tool.quality_module()
        root = self.tool.SOURCE_ROOT
        version = "1.4.17"
        with patch.object(quality, "_git", return_value='{"releases": null}'):
            self.assertEqual(quality.published_ledger_transition(root, version, 10), set())
        with patch.object(quality, "_git", side_effect=ValueError("git unavailable")):
            self.assertEqual(quality.published_ledger_transition(root, version, 10), set())

    def test_published_resume_rejects_changed_manifest_before_remote_writes(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        manifest = assets / self.tool.MANIFEST_PATH
        changed = json.loads(manifest.read_bytes())
        changed["published_at"] = "2026-11-21T00:00:00Z"
        changed["notes"] = "different release notes"
        changed = self._write_signed(manifest, changed)
        self.state.log.clear()
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), changed["version"])):
            with self.assertRaisesRegex(SystemExit, "续做.*清单|清单.*一致"):
                self._publish(assets, notes, extra=("--resume",))
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_promotion_rejects_changed_notes_before_remote_writes(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        candidate = json.loads(manifest.read_bytes())
        candidate["stage"] = "beta"
        candidate = self._write_signed(manifest, candidate)
        record_path = pathlib.Path(os.environ["SF_QUALITY_RECORD"])
        quality = self.tool.quality_module()
        record = quality.load(record_path)
        quality.atomic_json(record_path.with_suffix(".manifest.json"),
                            quality.manifest(self.tool.SOURCE_ROOT, record, record_path.parent))
        self._publish(assets, notes)
        candidate.update(stage="stable", published_at="2026-11-21T00:00:00Z", notes="changed")
        candidate = self._write_signed(manifest, candidate)
        self.state.log.clear()
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), candidate["version"])):
            with self.assertRaisesRegex(SystemExit, "只允许改变"):
                self._publish(assets, notes)
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_published_resume_rejects_different_serialized_manifest_bytes(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        manifest = assets / self.tool.MANIFEST_PATH
        data = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        self.state.log.clear()
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), data["version"])):
            with self.assertRaisesRegex(SystemExit, "续做.*清单|清单.*一致"):
                self._publish(assets, notes, extra=("--resume",))
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_unmarked_published_pointer_resume_rejects_different_bytes(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        with patch.object(self.tool, "mark_published", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self._publish(assets, notes)
        data = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        self.state.log.clear()
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), data["version"])):
            with self.assertRaisesRegex(SystemExit, "续做.*清单|清单.*一致"):
                self._publish(assets, notes, extra=("--resume",))
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_normal_publish_rejects_unsupported_signature_algorithm(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        candidate = json.loads(manifest.read_bytes())
        candidate["signature"]["algorithm"] = "unsupported"
        manifest.write_text(json.dumps(candidate), encoding="utf-8")
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), candidate["version"])), \
                patch.object(self.tool, "github_token") as credentials:
            with self.assertRaisesRegex(SystemExit, "签名"):
                self._publish(assets, notes)
        credentials.assert_not_called()
        self.assertEqual(self.state.log, [])

    def test_normal_publish_rejects_bad_signature_before_network_write(self):
        from nacl.signing import SigningKey
        import sf_constants
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        candidate = json.loads(manifest.read_bytes())
        candidate = self.tool.resign_manifest(candidate, SigningKey.generate(), candidate["published_at"])
        manifest.write_text(json.dumps(candidate), encoding="utf-8")
        expected = base64.b64encode(bytes(SigningKey.generate().verify_key)).decode()
        with patch.object(sf_constants, "UPDATE_PUBLIC_KEY_B64", expected), \
                patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), candidate["version"])):
            with self.assertRaisesRegex(SystemExit, "签名"):
                self._publish(assets, notes)
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE")
                             for method, _ in self.state.log))

    def test_same_size_wrong_archive_bytes_stop_before_manifest_pointer(self):
        assets, notes = self._workspace()
        self.state.corrupt_archive_after_upload = True
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("原始字节与本地固定快照不一致", str(got.exception))
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_sequence_mismatch_stops_before_credentials_and_any_write(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        metadata["release_sequence"] = 99
        metadata["stage"] = "beta"
        metadata["published_at"] = "2026-11-19T00:00:00Z"
        self._write_signed(manifest, metadata)
        with patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")), \
                patch.object(self.tool, "publication_snapshot",
                             return_value=(ARCHIVE_BYTES, manifest.read_bytes(), "1.4.17")), \
                patch.object(self.tool, "verify_candidate_sequence", side_effect=SystemExit("序号不一致")):
            with self.assertRaisesRegex(SystemExit, "序号不一致"):
                self._publish(assets, notes)
        self.assertEqual(self.state.log, [])

    def test_missing_candidate_sequence_stops_before_credentials_and_any_write(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        metadata.pop("release_sequence")
        self._write_signed(manifest, metadata)
        with patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")), \
                patch.object(self.tool, "publication_snapshot",
                             return_value=(ARCHIVE_BYTES, manifest.read_bytes(), "1.4.17")), \
                patch.object(sys, "argv", ["publish_update_release.py", "--assets", str(assets),
                                          "--notes", str(notes)]):
            with self.assertRaisesRegex(SystemExit, "release_sequence"):
                self.tool.main()
        self.assertEqual(self.state.log, [])

    def test_unbound_manifest_path_is_rejected_before_credentials(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        alternate = assets.parent / "other.json"
        alternate.write_bytes(manifest.read_bytes())
        with patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")):
            with self.assertRaisesRegex(SystemExit, "清单.*绑定|绑定.*清单"):
                self.tool.publication_snapshot(assets / ARCHIVE_NAME, alternate, notes)
        self.assertEqual(self.state.log, [])

    def test_withdrawn_ledger_identity_stops_before_publication_writes(self):
        assets, notes = self._workspace()
        ledger_path = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
        original = self.tool.load_ledger
        calls = []
        def read_ledger(path):
            value = original(path)
            calls.append(path)
            if len(calls) >= 2:
                value["releases"] = []
            return value
        with patch.object(self.tool, "load_ledger", side_effect=read_ledger):
            with self.assertRaisesRegex(SystemExit, "账本身份"):
                self._publish(assets, notes)
        self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE") for method, _ in self.state.log))

    def test_resume_after_pointer_switch_keeps_exact_manifest_and_identity(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        raw = manifest.read_bytes()
        with patch.object(self.tool, "publish_legacy_manifest", side_effect=SystemExit("interrupted after pointer")):
            with self.assertRaisesRegex(SystemExit, "interrupted after pointer"):
                self._publish(assets, notes)
        self.state.log.clear()
        self._publish(assets, notes, extra=("--resume",))
        self.assertEqual(self.state.contents[self.tool.MANIFEST_PATH]["content"], raw)
        self.assertEqual(self.state.blobs[ARCHIVE_NAME], ARCHIVE_BYTES)
        self.assertEqual(self.state.routes().count("upload"), 1, "续做只上传兼容清单，不重传 ZIP")

    def test_rollback_sends_final_snapshot_bytes_without_resigning(self):
        import sf_constants
        from nacl.signing import SigningKey
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        key = SigningKey.generate()
        signing_dir = self.tool.SOURCE_ROOT / ".private_tools"
        signing_dir.mkdir()
        (signing_dir / "update_signing_key.txt").write_text(base64.b64encode(bytes(key)).decode())
        ledger_path = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
        ledger = json.loads(ledger_path.read_bytes())
        ledger["releases"][0]["status"] = "published"
        ledger_path.write_text(json.dumps(ledger))
        prepared = assets / "prepared.json"
        with patch.object(sf_constants, "UPDATE_PUBLIC_KEY_B64",
                          base64.b64encode(bytes(key.verify_key)).decode()):
            self.tool.prepare_rollback_main(["--prepare-rollback", "--manifest", str(manifest),
                "--archive", str(assets / ARCHIVE_NAME), "--output", str(prepared),
                "--rollback-to", "1.4.17", "--reason", "regression",
                "--published-at", "2026-11-21T00:00:00Z"])
            final_bytes = prepared.read_bytes()
            manifest.write_bytes(final_bytes)
            with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, final_bytes, "1.4.17")):
                self._already_uploaded(ARCHIVE_BYTES)
                self._publish(assets, notes, extra=("--rollback-to", "1.4.17", "--reason", "regression"))
        self.assertEqual(self.state.contents[self.tool.MANIFEST_PATH]["content"], final_bytes)
        self.assertEqual(self.state.blobs[self.tool.MANIFEST_PATH], final_bytes)

    def test_rollback_final_bytes_pass_real_quality_binding_and_publish_unchanged(self):
        import sf_constants
        from nacl.signing import SigningKey
        key = SigningKey.generate()
        assets, notes = self._workspace(rollback_key=key)
        manifest = assets / self.tool.MANIFEST_PATH
        final_bytes = manifest.read_bytes()
        self._already_uploaded(ARCHIVE_BYTES)
        with patch.object(sf_constants, "UPDATE_PUBLIC_KEY_B64",
                          base64.b64encode(bytes(key.verify_key)).decode()):
            self._publish(assets, notes, extra=("--rollback-to", "1.4.17", "--reason", "regression"))
        self.assertEqual(self.state.contents[self.tool.MANIFEST_PATH]["content"], final_bytes)
        self.assertEqual(self.state.blobs[self.tool.MANIFEST_PATH], final_bytes)
        self.assertEqual(manifest.read_bytes(), final_bytes)

    def test_published_identity_rejects_missing_asset_wrong_live_identity_and_unrequested_repeat(self):
        for mutation, expected, extra in (("missing", "ZIP 缺失", ("--resume",)),
                                          ("wrong_live", "线上清单不一致", ("--resume",)),
                                          ("repeat", "只允许续做", ())):
            with self.subTest(mutation=mutation):
                assets, notes = self._workspace()
                manifest = assets / self.tool.MANIFEST_PATH
                metadata = json.loads(manifest.read_bytes())
                ledger_path = self.tool.SOURCE_ROOT / "tools" / "release_sequence_ledger.json"
                ledger = json.loads(ledger_path.read_bytes())
                ledger["releases"][0]["status"] = "published"
                ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
                self.state.log.clear()
                self.state.release = {"id": 77, "assets": []}
                self.state.blobs.clear()
                live = json.loads(json.dumps(metadata))
                live["published_at"] = "2026-11-19T00:00:00Z"
                live["release_sequence"] = metadata["release_sequence"] - 1
                if mutation == "missing":
                    live["release_sequence"] = metadata["release_sequence"]
                if mutation == "repeat":
                    live["version"] = "1.0.0"
                self.state.contents[self.tool.MANIFEST_PATH] = {
                    "sha": "checked-live", "content": json.dumps(live).encode()}
                with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), metadata["version"])):
                    with self.assertRaisesRegex(SystemExit, expected):
                        self._publish(assets, notes, extra=extra)
                self.assertFalse(any(method in ("POST", "PUT", "PATCH", "DELETE") for method, _ in self.state.log))

    def test_rollback_invalid_package_identity_is_rejected_before_credentials(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        metadata = json.loads(manifest.read_bytes())
        metadata["release_sequence"] += 1
        self._write_signed(manifest, metadata)
        with patch.object(self.tool, "publication_snapshot", return_value=(ARCHIVE_BYTES, manifest.read_bytes(), metadata["version"])), \
                patch.object(self.tool, "github_token") as credentials, \
                patch.object(sys, "argv", ["p", "--assets", str(assets), "--notes", str(notes),
                                          "--rollback-to", metadata["version"], "--reason", "regression"]):
            with self.assertRaisesRegex(SystemExit, "回滚前身份核验失败"):
                self.tool.main()
        credentials.assert_not_called()
        self.assertEqual(self.state.log, [])

    def test_observation_status_normalizes_enum_bool_and_unknown_failures(self):
        self.assertIs(self.tool._observation_status(lambda: self.tool.ota_protocol.RemoteAssetStatus.SAME),  # discipline-ok(R5): 直接断言发布工具的观测归一化入口
                      self.tool.ota_protocol.RemoteAssetStatus.SAME)
        self.assertIs(self.tool._observation_status(lambda: True), self.tool.ota_protocol.RemoteAssetStatus.SAME)  # discipline-ok(R5): 直接断言发布工具的布尔观测兼容入口
        self.assertIs(self.tool._observation_status(lambda: False), self.tool.ota_protocol.RemoteAssetStatus.DIFFERENT)  # discipline-ok(R5): 直接断言发布工具的布尔观测兼容入口
        self.assertIs(self.tool._observation_status(lambda: "same"), self.tool.ota_protocol.RemoteAssetStatus.UNKNOWN)  # discipline-ok(R5): 直接断言发布工具的未知观测拒绝入口
        self.assertIs(self.tool._observation_status(lambda: (_ for _ in ()).throw(RuntimeError("offline"))),  # discipline-ok(R5): 直接断言发布工具的异常观测降级入口
                      self.tool.ota_protocol.RemoteAssetStatus.UNKNOWN)

    def test_run_ota_step_compatibility_and_observation_fail_closed_paths(self):
        calls = []
        self.assertEqual(self.tool.run_ota_step(None, "step", "target", ["run"], "action", None,
                                                lambda: calls.append("legacy")), None)
        self.assertEqual(calls, ["legacy"])
        with tempfile.TemporaryDirectory(prefix="ota-observation-") as directory:
            store = self.tool.ota_protocol.OtaReceiptStore(
                pathlib.Path(directory) / "ota-receipt.json", {"id": "anchor", "digest": "digest"}, "candidate")
            store.begin("zip_upload_or_reuse", "target", ["run"], "action")
            store.finish("zip_upload_or_reuse", candidate_bytes=b"candidate")
            for observation, message in ((lambda: "bad", "unknown"), (lambda: False, "different")):
                with self.subTest(message=message), self.assertRaisesRegex(SystemExit, message):
                    self.tool.run_ota_step(
                        store, "zip_upload_or_reuse", "target", ["run"], "action", b"candidate",
                        lambda: self.fail("must not execute"), observation=observation,
                    )
            with self.assertRaisesRegex(SystemExit, "没有可验证"):
                self.tool.run_ota_step(
                    store, "zip_upload_or_reuse", "target", ["run"], "action", None,
                    lambda: self.fail("must not execute"),
                )

    def test_run_ota_step_records_failure_and_preserves_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory(prefix="ota-failure-") as directory:
            store = self.tool.ota_protocol.OtaReceiptStore(
                pathlib.Path(directory) / "ota-receipt.json", {"id": "anchor", "digest": "digest"}, "candidate")
            step = "zip_upload_or_reuse"
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                self.tool.run_ota_step(store, step, "target", ["run"], "action", b"candidate",
                                        lambda: (_ for _ in ()).throw(RuntimeError("operation failed")))
            self.assertEqual(store.value["receipts"][step]["exit_code"], 1)

            interrupt_store = self.tool.ota_protocol.OtaReceiptStore(
                pathlib.Path(directory) / "interrupt-receipt.json", {"id": "anchor", "digest": "digest"}, "candidate")
            with self.assertRaises(KeyboardInterrupt):
                self.tool.run_ota_step(interrupt_store, step, "target", ["run"], "action", b"candidate",
                                        lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
            self.assertIsNotNone(interrupt_store.value.get("inflight"))

        with self.assertRaisesRegex(SystemExit, "同时提供"):
            self.tool.ota_receipt_store(pathlib.Path("/tmp/receipt"), None)
        with self.assertRaisesRegex(SystemExit, "同时提供"):
            self.tool.ota_receipt_store(None, pathlib.Path("/tmp/state"))
        with patch.object(self.tool.ota_protocol, "release_state", create=True) as state:
            state.validate_frozen.side_effect = ValueError("bad state")
            with patch.dict(sys.modules, {"release_state": state}):
                with self.assertRaisesRegex(SystemExit, "身份无效"):
                    self.tool.ota_receipt_store(pathlib.Path("/tmp/receipt"), pathlib.Path("/tmp/state"))

    def test_release_body_readback_mismatch_stops_before_manifest_pointer(self):
        """Release 正文读回不等于签名 notes 时，客户端仍必须停留在上一版清单。"""
        assets, notes = self._workspace()
        self.state.corrupt_release_body_readback = True
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("Release 发布说明读回不一致", str(got.exception))
        self.assertNotIn(("PUT", "contents"), self.state.log)


    def test_contents_readback_bytes_stop_before_legacy_manifest(self):
        assets, notes = self._workspace()
        self.state.corrupt_contents_readback = True
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("线上清单内容无法解码", str(got.exception))
        self.assertNotIn(("DELETE", "asset"), self.state.log)

    def test_archive_download_failure_stops_before_manifest_pointer(self):
        assets, notes = self._workspace()
        self.state.fail_asset_download = True
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("资产原始字节读回失败", str(got.exception))
        self.assertNotIn(("PUT", "contents"), self.state.log)
        self.assertEqual(self.state.download_attempts, self.tool.DOWNLOAD_ATTEMPTS,
                         "服务端一直 503：应读满重试次数后才放弃")

    def test_readback_interrupted_midway_is_read_again_and_still_compared(self):
        # v1.4.105 实测：27MB 的包读回读到 5.6MB 就断，发布停在上传之后。读回是只读 GET，
        # 断线应当重读；重读成功后仍要逐字节比对，所以这里发布能走完，且上传只发生一次。
        assets, notes = self._workspace()
        self.state.truncate_downloads = 2
        text = self._publish(assets, notes)
        self.assertEqual(self.state.download_attempts, 3)
        # 与正常发版同一条路由序列：版本 ZIP 与旧客户端清单各上传一次，重读不许多出任何请求。
        self.assertEqual(self.state.routes(),
                         ["release", "contents", "upload", "release", "release_body", "release",
                          "contents", "contents",
                          "release", "upload", "release", "contents"],
                         "重读不许引发第二次上传，也不许改变发布顺序")
        self.assertIn("资产读回第 1 次中断", text)
        self.assertIn(("PUT", "contents"), self.state.log)

    def test_readback_that_keeps_breaking_stops_before_the_manifest_pointer(self):
        assets, notes = self._workspace()
        self.state.truncate_downloads = 99
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("读了 %d 次" % self.tool.DOWNLOAD_ATTEMPTS, str(got.exception))
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_readback_refused_by_the_server_is_not_retried(self):
        # 404 之类是服务端明确的答复，重读只会白等；只有断线、5xx、408、429 才重读。
        assets, notes = self._workspace()
        self.state.fail_asset_download = True
        self.state.asset_download_status = 404
        with self.assertRaises(SystemExit):
            self._publish(assets, notes)
        self.assertEqual(self.state.download_attempts, 1)

    def test_main_with_public_assets_rejects_missing_remote_public_asset_before_pointer(self):
        assets, notes = self._workspace()
        public_assets = assets.parent / "public-assets"
        public_assets.mkdir()
        for name in self.tool.required_public_asset_names("1.4.17", ARCHIVE_NAME):
            (public_assets / name).write_bytes(b"public-" + name.encode())
        self.state.release["assets"] = [
            {"id": 1, "name": "Skyrocket-V1.4.17.dmg", "size": 0,
             "url": self.state.base + "/repos/test/releases/assets/1"},
        ]
        with patch.object(sys, "argv", ["publish_update_release.py",
                                         "--assets", str(assets), "--public-assets",
                                         str(public_assets), "--notes", str(notes)]), \
             patch.object(self.tool, "github_token", return_value="local-test-token"):
            with self.assertRaisesRegex(SystemExit, "公开资产"):
                self.tool.main()
        self.assertEqual([], [item for item in self.state.log if item == ("PUT", "contents")])

    def test_main_stops_before_pointer_when_remote_public_asset_bytes_differ(self):
        assets, notes = self._workspace()
        public_assets = assets.parent / "public-assets"
        public_assets.mkdir()
        expected = {}
        for name in self.tool.required_public_asset_names("1.4.17", ARCHIVE_NAME):
            content = ARCHIVE_BYTES if name == ARCHIVE_NAME else b"public-" + name.encode()
            (public_assets / name).write_bytes(content)
            expected[name] = content
        remote_public = {name: content for name, content in expected.items() if name != ARCHIVE_NAME}
        release = self._public_release(remote_public)
        release["id"] = self.state.release["id"]
        self.state.release = release
        self.state.blobs["Skyrocket-1.4.17-source.zip"] = b"different"
        with patch.object(sys, "argv", ["publish_update_release.py",
                                         "--assets", str(assets), "--public-assets",
                                         str(public_assets), "--notes", str(notes)]), \
             patch.object(self.tool, "github_token", return_value="local-test-token"):
            with self.assertRaisesRegex(SystemExit, "公开资产.*原始字节不匹配"):
                self.tool.main()
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_main_without_public_assets_keeps_ota_fixture_compatibility(self):
        assets, notes = self._workspace()
        with patch.object(self.tool, "github_token", return_value="local-test-token"), \
             patch.object(self.tool, "RAW_MANIFEST_URL", self.raw_root + "/manifest"), \
             patch.object(sys, "argv", ["publish_update_release.py", "--assets",
                                         str(assets), "--notes", str(notes)]):
            self.tool.main()
        self.assertIn(("PUT", "contents"), self.state.log)

    def _already_uploaded(self, blob, size=None):
        """造“ZIP 已上传、之后的步骤没做完”的线上状态。"""
        asset = {"id": 777, "name": ARCHIVE_NAME, "size": len(blob) if size is None else size,
                 "url": self.state.base + "/repos/test/releases/assets/777"}
        self.state.release["assets"].append(asset)
        self.state.blobs[ARCHIVE_NAME] = blob

    def test_same_name_asset_is_still_refused_without_resume(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES)
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("拒绝覆盖", str(got.exception))
        self.assertEqual(self.state.routes().count("upload"), 0)

    def test_resume_reuses_an_identical_uploaded_archive_and_finishes_the_release(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES)
        text = self._publish(assets, notes, extra=("--resume",))
        self.assertIn("续做", text)
        self.assertIn("published_archive=%s" % ARCHIVE_NAME, text)
        self.assertEqual(self.state.routes().count("upload"), 1, "只剩旧客户端那份清单的上传，版本 ZIP 不重传")
        self.assertEqual(self.state.blobs[ARCHIVE_NAME], ARCHIVE_BYTES)
        self.assertIn(("PUT", "contents"), self.state.log)

    def test_resume_never_overwrites_an_asset_whose_bytes_differ(self):
        assets, notes = self._workspace()
        different = bytes([ARCHIVE_BYTES[0] ^ 1]) + ARCHIVE_BYTES[1:]
        self._already_uploaded(different)  # 相同长度、不同内容
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes, extra=("--resume",))
        self.assertIn("字节不同", str(got.exception))
        self.assertEqual((self.state.routes().count("upload"), self.state.blobs[ARCHIVE_NAME]), (0, different))
        self.assertNotIn(("DELETE", "asset"), self.state.log, "拒绝复用时也不许删线上资产")
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_resume_never_overwrites_an_asset_whose_size_differs(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES + b"!")
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes, extra=("--resume",))
        self.assertIn("大小", str(got.exception))
        self.assertEqual(self.state.routes().count("upload"), 0)
        self.assertNotIn(("DELETE", "asset"), self.state.log)
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_resume_says_so_when_the_existing_asset_cannot_be_read_back(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES)
        self.state.fail_asset_download = True
        self.state.asset_download_status = 404
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes, extra=("--resume",))
        message = str(got.exception)
        self.assertIn("续做", message)
        self.assertIn("无法确认", message, "读不回来时要说清是没法确认一致，而不是笼统的“上传后读回失败”")
        self.assertIn("拒绝覆盖", message)
        self.assertEqual(self.state.routes().count("upload"), 0)
        self.assertNotIn(("DELETE", "asset"), self.state.log)
        self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_resume_mismatch_messages_carry_the_numbers_needed_to_diagnose(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES + b"!")
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes, extra=("--resume",))
        self.assertIn("线上 %d 字节，本地 %d 字节" % (len(ARCHIVE_BYTES) + 1, len(ARCHIVE_BYTES)),
                      str(got.exception))

    def test_resume_refuses_when_two_assets_share_the_name(self):
        assets, notes = self._workspace()
        self._already_uploaded(ARCHIVE_BYTES)
        self.state.release["assets"].append(dict(self.state.release["assets"][0], id=778))
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes, extra=("--resume",))
        self.assertIn("2 个同名", str(got.exception))
        self.assertEqual(self.state.routes().count("upload"), 0)
        self.assertNotIn(("DELETE", "asset"), self.state.log)

    def test_resume_with_nothing_uploaded_yet_is_a_normal_publish(self):
        assets, notes = self._workspace()
        text = self._publish(assets, notes, extra=("--resume",))
        self.assertNotIn("续做", text)
        self.assertEqual(self.state.routes().count("upload"), 2)
        self.assertEqual(self.state.blobs[ARCHIVE_NAME], ARCHIVE_BYTES)

    def test_an_unexpected_error_is_not_retried_and_is_reported_as_it_is(self):
        # 不是断线也不是 HTTP 状态（例如程序自己的 ValueError）：重读没有意义，当场停并带上原因。
        calls = []

        def broken(request, timeout=None):
            calls.append(request.full_url)
            raise ValueError("unexpected shape")

        proxy = SimpleNamespace(request=SimpleNamespace(Request=urllib.request.Request, urlopen=broken),
                                error=urllib.error)
        with patch.object(self.tool, "urllib", proxy), self.assertRaises(SystemExit) as got:
            self.tool.download_asset("local-test-token", {"url": "http://127.0.0.1:1/asset"})
        self.assertIn("unexpected shape", str(got.exception))
        self.assertEqual(len(calls), 1, "非断线类错误不许重读")

    def test_retry_reads_the_bytes_again_and_wrong_bytes_still_stop_the_release(self):
        # 重读不是放宽：第三次读到的若是别的字节，照样停在清单指针之前。
        assets, notes = self._workspace()
        self.state.truncate_downloads = 1
        self.state.corrupt_archive_after_upload = True
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("原始字节与本地固定快照不一致", str(got.exception))
        self.assertNotIn(("PUT", "contents"), self.state.log)

    # ---- 超时不许写死（2026-10-12 用户指定："工具里超时写死 60 秒，不要写死"）----
    def _timeouts_seen(self, env=None):
        """跑一次真发布，记下每个请求实际用的超时（None = 走元数据档）。"""
        assets, notes = self._workspace()
        seen = []
        real = self.tool.request

        def spy(url, token, *a, **kw):
            # 按 content_type 认"那次 ZIP 上传"，不按载荷大小 —— 清单资产也是 POST，
            # 载荷还可能比这份小 ZIP 更大，用大小认会认错（第一版就是这么红的）。
            seen.append((kw.get("method", a[0] if a else "GET"),
                         kw.get("content_type", ""), kw.get("timeout")))
            return real(url, token, *a, **kw)

        keys = (self.tool.UPLOAD_TIMEOUT_ENV, self.tool.API_TIMEOUT_ENV)
        saved = {k: os.environ.get(k) for k in keys}
        for k in keys:
            os.environ.pop(k, None)
        for k, v in (env or {}).items():
            os.environ[k] = v
        try:
            with patch.object(self.tool, "request", side_effect=spy):
                text = self._publish(assets, notes)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return seen, text

    def test_archive_upload_uses_the_long_timeout_not_the_metadata_one(self):
        """版本 ZIP 那条 POST 必须走可配的长超时；元数据请求仍走短档。

        为什么盯这一条：v1.4.38 发版时它被写死成 60 秒，两次都在 sendall 处超时，
        而打包/核验/DMG/装机全部已经真完成 —— 一个写死的数把整轮发版卡在最后一步。
        """
        seen, _text = self._timeouts_seen()
        up = [t for m, ct, t in seen if m == "POST" and ct == "application/zip"]
        self.assertEqual(len(up), 1, "没找到那次 ZIP 上传（用例的辨认条件失效了）")
        self.assertGreater(up[0], 60.0,
                           "上传超时又回到 60 秒这一档 —— 本机传 27MB 就是会超时")
        self.assertEqual(up[0], self.tool.UPLOAD_TIMEOUT_DEFAULT)
        small = [t for m, ct, t in seen if ct != "application/zip"]
        self.assertTrue(small, "没有元数据类请求可对照")
        for t in small:
            self.assertTrue(t is None or t <= self.tool.API_TIMEOUT_DEFAULT,
                            "元数据请求跟着放宽到 %r：GitHub 故障要等十几分钟才报" % t)

    def test_timeout_env_override_reaches_the_real_request(self):
        """设了环境变量就必须真的落到那次上传上 —— 静默退回默认值是最坏的说谎。"""
        seen, _text = self._timeouts_seen({self.tool.UPLOAD_TIMEOUT_ENV: "137"})
        up = [t for m, ct, t in seen if m == "POST" and ct == "application/zip"]
        self.assertEqual(up, [137.0], "环境变量没生效，放宽超时的话成了空话")

    def test_printed_timeouts_match_what_was_used(self):
        """日志里必须写清本轮真正用的超时，否则事后无法判断是不是被它卡住。"""
        _seen, text = self._timeouts_seen({self.tool.UPLOAD_TIMEOUT_ENV: "456"})
        self.assertIn("456", text, "日志没回显生效的上传超时")
        self.assertIn(self.tool.UPLOAD_TIMEOUT_ENV, text, "日志没说这个数来自哪个开关")

    def test_stale_repo_manifest_aborts_the_release(self):
        """读回发现仓库里还是上一版 → 非零中止，不许打印"发版可以宣布成功"。

        由来（2026-10-09 v1.4.47）：发布器原先只 print 一行 published_* 就结束，而用户侧
        那条 URL 走 raw CDN 有缓存 —— 发完直读 raw 仍是上一版，一度被判成"报了成功其实没生效"。
        没有权威读回时，成功和失败**长得一模一样**；这条锁住读回真的有牙齿。
        """
        assets, notes = self._workspace()
        real = self.tool.readback_verdict
        self.addCleanup(setattr, self.tool, "readback_verdict", real)
        patcher = patch.object(self.tool, "readback_verdict", lambda *a, **k: (False, ["假阴性"]))
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaises(SystemExit):
            self._publish(assets, notes)

    def test_archive_bytes_and_manifest_reach_the_server_intact(self):
        assets, notes = self._workspace()
        self._publish(assets, notes)
        self.assertEqual(self.state.blobs[ARCHIVE_NAME], ARCHIVE_BYTES,
                         "上传的字节必须与本地产物逐字节相同")
        served = self.state.contents[self.tool.MANIFEST_PATH]["content"]
        self.assertEqual(json.loads(served),
                         json.loads((assets / self.tool.MANIFEST_PATH).read_bytes()),
                         "切上去的清单必须与本地产物逐字段相同")
        self.assertIn(self.tool.MANIFEST_PATH, self.state.asset_names())
        self.assertIn(ARCHIVE_NAME, self.state.asset_names(),
                      "历史版本 ZIP 绝不被删，否则老客户端点更新直接 404")

    def test_existing_manifest_is_replaced_with_its_current_sha(self):
        """清单已存在时必须带 sha 提交（GitHub 用它做乐观并发控制）。"""
        self.state.contents[self.tool.MANIFEST_PATH] = {
            "sha": "preexisting-sha", "content": json.dumps({"version": "1.4.16", "published_at": "2026-11-19T00:00:00Z"}).encode()}
        assets, notes = self._workspace()
        self._publish(assets, notes)
        self.assertEqual(json.loads(
            self.state.contents[self.tool.MANIFEST_PATH]["content"]),
            json.loads((assets / self.tool.MANIFEST_PATH).read_bytes()))

    def test_legacy_manifest_asset_is_deleted_before_the_new_one_is_posted(self):
        self.state.release["assets"].append(
            {"id": 500, "name": self.tool.MANIFEST_PATH, "size": 7})
        assets, notes = self._workspace()
        self._publish(assets, notes)
        routes = self.state.routes()
        self.assertEqual(routes.count("asset"), 1, "只替换清单这一枚小资产")
        self.assertLess(routes.index("asset"), routes.index("upload", 3),
                        "先删旧清单再传新清单，且绝不触碰版本 ZIP")

    # ---- 失败必须停在切指针之前 ----
    def test_unverified_upload_never_moves_the_manifest_pointer(self):
        self.state.drop_asset_after_upload = True
        assets, notes = self._workspace()
        with self.assertRaises(SystemExit):
            self._publish(assets, notes)
        self.assertNotIn("contents", self.state.routes()[2:],
                         "ZIP 没验证过就不该发出任何清单请求")
        self.assertEqual(self.state.contents[self.tool.MANIFEST_PATH]["content"],  # discipline-ok(R1): verify preserved live manifest
                         json.dumps({"version": "1.4.15", "published_at": "2026-11-19T00:00:00Z"}).encode())

    def test_incomplete_workspace_stops_before_any_request(self):
        assets, notes = self._workspace(with_archive=False)
        with patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")):
            with self.assertRaises(SystemExit):
                with patch.object(sys, "argv", ["p", "--assets", str(assets),
                                                "--notes", str(notes)]):
                    self.tool.main()
        self.assertEqual(self.state.log, [], "闸门没过就不该发出任何 HTTP 请求")

    def test_missing_public_asset_never_moves_ota_pointer(self):
        """公开资产快照任一缺失都必须停在 OTA 指针之前。"""
        public = {
            "Skyrocket-V1.4.17.dmg": b"dmg-fixture",
            "Skyrocket-1.4.17-source.zip": b"source-fixture",
            "Skyrocket-1.4.17-SHA256SUMS.txt": b"checksum-fixture",
        }
        for missing in public:
            with self.subTest(missing=missing):
                self.state.release = {"id": 77, "assets": []}
                self.state.blobs.clear()
                self.state.contents.clear()
                self.state.log.clear()
                assets, notes = self._workspace()
                public_root = assets.parent / "public-assets"
                public_root.mkdir()
                for name, content in public.items():
                    (public_root / name).write_bytes(content)
                (public_root / missing).unlink()

                with patch.object(sys, "argv", ["publish_update_release.py", "--assets",
                                                 str(assets), "--public-assets", str(public_root),
                                                 "--notes", str(notes)]), \
                     patch.object(self.tool, "github_token", return_value="local-test-token"):
                    with self.assertRaisesRegex(SystemExit, "公开资产"):
                        self.tool.main()
                self.assertNotIn(("PUT", "contents"), self.state.log)

    def test_four_public_assets_are_accepted_by_gate(self):
        expected = {
            "Skyrocket-V1.4.17.dmg": b"dmg-fixture",
            ARCHIVE_NAME: ARCHIVE_BYTES,
            "Skyrocket-1.4.17-source.zip": b"source-fixture",
            "Skyrocket-1.4.17-SHA256SUMS.txt": b"checksum-fixture",
        }
        release = {"assets": [
            {"name": name, "size": len(content), "url": name}
            for name, content in expected.items()
        ]}
        with patch.object(self.tool, "download_asset",
                          side_effect=lambda _token, asset: expected[asset["name"]]):
            verified = self.tool.verify_public_release_assets(release, "1.4.17", expected)
        self.assertEqual(set(verified), set(expected))

    def test_public_asset_paths_rejects_non_directory_and_missing_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            not_directory = root / "asset-file"
            not_directory.write_bytes(b"not a directory")
            with self.assertRaisesRegex(SystemExit, "公开资产目录不存在"):
                self.tool.public_asset_paths(not_directory, "1.4.17")

            assets = root / "assets"
            assets.mkdir()
            with self.assertRaisesRegex(SystemExit, "缺少公开资产"):
                self.tool.public_asset_paths(assets, "1.4.17", ARCHIVE_NAME)

    def test_public_asset_snapshot_reports_read_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = pathlib.Path(directory)
            names = self.tool.required_public_asset_names("1.4.17", ARCHIVE_NAME)
            for name in names:
                (assets / name).write_bytes(b"fixture")
            with patch.object(pathlib.Path, "read_bytes", side_effect=OSError("read denied")):
                with self.assertRaisesRegex(SystemExit, "公开资产读取失败"):
                    self.tool.public_asset_snapshot(assets, "1.4.17", ARCHIVE_NAME)

    def _public_asset_expected(self, archive_names=(ARCHIVE_NAME,)):
        expected = {
            "Skyrocket-V1.4.17.dmg": b"dmg",
            "Skyrocket-1.4.17-source.zip": b"source",
            "Skyrocket-1.4.17-SHA256SUMS.txt": b"sums",
        }
        expected.update({name: b"archive-%s" % name.encode() for name in archive_names})
        return expected

    def _public_release(self, expected, *, browser_urls=True):
        assets = []
        for asset_id, (name, content) in enumerate(expected.items(), 1):
            asset = {
                "id": asset_id,
                "name": name,
                "size": len(content),
                "url": self.state.base + "/repos/test/releases/assets/%d" % asset_id,
            }
            if browser_urls:
                asset["browser_download_url"] = self.tool.public_asset_download_url(name)
            assets.append(asset)
            self.state.blobs[name] = content
        self.state.release["assets"] = assets
        return {"assets": assets}

    def test_verify_public_release_assets_allows_percent_encoded_browser_urls(self):
        expected = self._public_asset_expected()
        release = self._public_release(expected)
        encoded_tag = urllib.parse.quote(self.tool.TAG, safe="")
        public_root = "https://github.com/%s/releases/download/%s/" % (
            self.tool.REPO, encoded_tag)
        for asset in release["assets"]:
            asset["browser_download_url"] = public_root + asset["name"]
        verified = self.tool.verify_public_release_assets(release, "1.4.17", expected)
        self.assertEqual(set(verified), set(expected))

    def test_verify_public_release_assets_allows_empty_browser_urls(self):
        expected = self._public_asset_expected()
        release = self._public_release(expected)
        for asset in release["assets"]:
            asset["browser_download_url"] = ""
        verified = self.tool.verify_public_release_assets(release, "1.4.17", expected)
        self.assertEqual(set(verified), set(expected))

    def test_verify_public_release_assets_rejects_malformed_expected_shapes(self):
        base = self._public_asset_expected()
        cases = (
            (None, "公开资产本地期望值必须是对象"),
            (self._public_asset_expected(archive_names=()), "macOS ZIP 必须恰好一个"),
            (self._public_asset_expected((ARCHIVE_NAME, "Skyrocket-1.4.18-macos.zip")),
             "macOS ZIP 必须恰好一个"),
        )
        for expected, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(SystemExit, message):
                    self.tool.verify_public_release_assets(
                        {"assets": []}, "1.4.17", expected)

        missing = dict(base)
        del missing["Skyrocket-1.4.17-source.zip"]
        with self.assertRaisesRegex(SystemExit, "缺少公开资产本地期望值"):
            self.tool.verify_public_release_assets({"assets": []}, "1.4.17", missing)

    def test_verify_public_release_assets_rejects_malformed_release_and_local_bytes(self):
        expected = self._public_asset_expected()
        with self.assertRaisesRegex(SystemExit, "Release 缺少 assets 列表"):
            self.tool.verify_public_release_assets({"assets": {}}, "1.4.17", expected)

        non_bytes = dict(expected)
        non_bytes["Skyrocket-V1.4.17.dmg"] = "not bytes"
        with self.assertRaisesRegex(SystemExit, "本地期望值必须是原始字节"):
            self.tool.verify_public_release_assets({"assets": []}, "1.4.17", non_bytes)

    def test_verify_public_release_assets_rejects_remote_metadata_and_bytes_mismatches(self):
        expected = self._public_asset_expected()
        release = self._public_release(expected)
        cases = (
            ("duplicate", lambda candidate: candidate["assets"].append(dict(candidate["assets"][0])),
             "必须恰好一个"),
            ("size", lambda asset: asset.update(size=asset["size"] + 1), "大小不匹配"),
            ("url", lambda asset: asset.update(browser_download_url="https://example.invalid/wrong"),
             "下载地址不匹配"),
        )
        for name, mutate, message in cases:
            with self.subTest(name=name):
                candidate = json.loads(json.dumps(release))
                if name == "duplicate":
                    mutate(candidate)
                else:
                    target = next(item for item in candidate["assets"]
                                  if item["name"] == "Skyrocket-V1.4.17.dmg")
                    mutate(target)
                with self.assertRaisesRegex(SystemExit, message):
                    self.tool.verify_public_release_assets(candidate, "1.4.17", expected)

        self.state.blobs["Skyrocket-V1.4.17.dmg"] = b"different"
        with self.assertRaisesRegex(SystemExit, "原始字节不匹配"):
            self.tool.verify_public_release_assets(release, "1.4.17", expected)

    def test_verify_public_release_assets_rejects_percent_encoded_wrong_browser_url(self):
        expected = self._public_asset_expected()
        release = self._public_release(expected)
        encoded_tag = urllib.parse.quote(self.tool.TAG, safe="")
        wrong_url = "https://example.invalid/releases/download/%s/%s" % (
            encoded_tag, "Skyrocket-V1.4.17.dmg")
        next(asset for asset in release["assets"]
             if asset["name"] == "Skyrocket-V1.4.17.dmg")["browser_download_url"] = wrong_url
        with self.assertRaisesRegex(SystemExit, "下载地址不匹配"):
            self.tool.verify_public_release_assets(release, "1.4.17", expected)

    def test_main_rejects_unreadable_manifest_before_credentials(self):
        assets, notes = self._workspace()
        (assets / self.tool.MANIFEST_PATH).write_bytes(b"{")
        with patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")):
            with self.assertRaisesRegex(SystemExit, "更新清单无法读取"):
                self._publish(assets, notes)
        self.assertEqual(self.state.log, [])

    def test_main_rejects_archive_bytes_that_differ_from_public_snapshot(self):
        assets, notes = self._workspace()
        public_assets = assets.parent / "public-assets"
        public_assets.mkdir()
        for name in self.tool.required_public_asset_names("1.4.17", ARCHIVE_NAME):
            source = assets / name
            (public_assets / name).write_bytes(source.read_bytes() if source.exists() else b"public")
        original = self.tool.publication_snapshot

        def mismatching_snapshot(*args):
            archive_bytes, manifest_bytes, version = original(*args)
            return b"different archive bytes", manifest_bytes, version

        with patch.object(self.tool, "publication_snapshot", side_effect=mismatching_snapshot), \
             patch.object(sys, "argv", ["publish_update_release.py", "--assets", str(assets),
                                         "--public-assets", str(public_assets), "--notes", str(notes)]):
            with self.assertRaisesRegex(SystemExit, "公开资产快照与版本 ZIP 核验字节不一致"):
                self.tool.main()
        self.assertEqual(self.state.log, [])

    def test_notes_mismatch_stops_before_any_request(self):
        """清单里已签名的 notes 与 release_notes.txt 本版一节不一致 → 拒绝且零请求。

        守的是 build_release.sh 第 6 步注释里那句"清单和 GitHub 发布页强制读取同一份
        release_notes.txt"：改了文件却没重签清单（或反过来）时，用户弹窗看到的与仓库里
        写的就不是同一件事，而线上清单已经切过去了、改不回来（发布工具不删资产）。
        """
        assets, notes = self._workspace(manifest_notes="上一版没改干净的说明")
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("不一致", str(got.exception))
        self.assertEqual(self.state.log, [], "闸门没过就不该发出任何 HTTP 请求")

    def test_manifest_without_notes_stops_before_any_request(self):
        """清单没有 notes 字段（旧形状/被裁过）→ 无从对拍，宁可不发。"""
        assets, notes = self._workspace(manifest_notes="")
        with self.assertRaises(SystemExit) as got:
            self._publish(assets, notes)
        self.assertIn("清单缺少 version 或 notes", str(got.exception))
        self.assertEqual(self.state.log, [])

    def test_preflight_failures_never_read_credentials_or_send_requests(self):
        assets, notes = self._workspace()
        record_path = pathlib.Path(os.environ["SF_QUALITY_RECORD"])
        evidence_path = record_path.with_suffix(".manifest.json")
        manifest_path = assets / self.tool.MANIFEST_PATH
        archive_path = assets / ARCHIVE_NAME
        paths = (record_path, evidence_path, manifest_path, archive_path)
        baseline = {p: p.read_bytes() for p in paths}
        cases = (
            ("missing_record", "缺少 SF_QUALITY_RECORD"),
            ("record_json", "发布前核验失败"),
            ("evidence_json", "manifest 无法读取"),
            ("unbound_zip", "正式产物未列入 artifact_fingerprint"),
            ("tampered_zip", "manifest 不一致: artifacts"),
            ("archive_missing", "缺少 archive 对象"),
            ("archive_type", "缺少 archive 对象"),
            ("size_missing", "manifest 不一致: artifacts"),
            ("size_wrong", "manifest 不一致: artifacts"),
            ("size_bool", "manifest 不一致: artifacts"),
            ("hash_missing", "manifest 不一致: artifacts"),
            ("hash_wrong", "manifest 不一致: artifacts"),
            ("url_wrong", "manifest 不一致: artifacts"),
        )
        for mutation, expected in cases:
            with self.subTest(mutation=mutation):
                for path, body in baseline.items():
                    path.write_bytes(body)
                metadata = json.loads(baseline[manifest_path])
                env = {"SF_QUALITY_RECORD": str(record_path)}
                if mutation == "missing_record":
                    env["SF_QUALITY_RECORD"] = ""
                elif mutation == "record_json":
                    record_path.write_bytes(b"{")
                elif mutation == "evidence_json":
                    evidence_path.write_bytes(b"{")
                elif mutation == "unbound_zip":
                    other = assets.parent / "other.bin"
                    other.write_bytes(ARCHIVE_BYTES)
                    quality = self.tool.quality_module()
                    record = quality.load(record_path)
                    record["artifact_fingerprint"]["artifacts"] = [{"path": "other.bin"}]
                    quality.atomic_json(record_path, record)
                    quality.atomic_json(evidence_path, quality.manifest(
                        self.tool.SOURCE_ROOT, record, record_path.parent))
                elif mutation == "tampered_zip":
                    archive_path.write_bytes(b"X" * len(ARCHIVE_BYTES))
                else:
                    info = metadata["archive"]
                    if mutation == "archive_missing":
                        del metadata["archive"]
                    elif mutation == "archive_type":
                        metadata["archive"] = []
                    elif mutation == "size_missing":
                        del info["size"]
                    elif mutation == "size_wrong":
                        info["size"] += 1
                    elif mutation == "size_bool":
                        info["size"] = True
                    elif mutation == "hash_missing":
                        del info["sha256"]
                    elif mutation == "hash_wrong":
                        info["sha256"] = "0" * 64
                    elif mutation == "url_wrong":
                        info["url"] = "https://example.invalid/wrong.zip"
                    manifest_path.write_text(json.dumps(metadata), encoding="utf-8")
                with patch.dict(os.environ, env), \
                     patch.object(self.tool, "github_token") as credentials, \
                     patch.object(self.tool, "request") as request, \
                     patch.object(sys, "argv", ["p", "--assets", str(assets),
                                                "--notes", str(notes)]), \
                     contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as got:
                        self.tool.main()
                    self.assertIn(expected, str(got.exception))
                    credentials.assert_not_called()
                    request.assert_not_called()
                self.assertEqual(self.state.log, [])

    def test_real_four_identity_guards_reject_before_credentials_from_main(self):
        import plistlib
        import zipfile

        assets, notes = self._workspace()
        archive = assets / ARCHIVE_NAME
        manifest = assets / self.tool.MANIFEST_PATH
        source = self.tool.SOURCE_ROOT
        constants = source / "sf_constants.py"
        app_plist = source / "dist/Skyrocket.app/Contents/Info.plist"
        originals = {path: path.read_bytes() for path in (constants, app_plist, manifest, archive)}
        original_metadata = json.loads(originals[manifest])
        original_sequence = original_metadata["release_sequence"]
        scenarios = ("source", "app", "manifest", "zip", "missing_sequence", "bool_sequence")
        for scenario in scenarios:
            with self.subTest(identity=scenario):
                for path, data in originals.items():
                    path.write_bytes(data)
                metadata = dict(original_metadata)
                wrong_sequence = original_sequence + 1
                if scenario == "source":
                    constants.write_text(
                        "APP_VERSION = '%s'\nRELEASE_SEQUENCE = %d\n" %
                        (metadata["version"], wrong_sequence), encoding="utf-8")
                elif scenario == "app":
                    value = plistlib.loads(originals[app_plist])
                    value["SkyrocketReleaseSequence"] = wrong_sequence
                    app_plist.write_bytes(plistlib.dumps(value))
                elif scenario == "zip":
                    changed = io.BytesIO()
                    with zipfile.ZipFile(io.BytesIO(originals[archive])) as old, zipfile.ZipFile(changed, "w") as new:
                        for entry in old.infolist():
                            data = old.read(entry.filename)
                            if entry.filename.endswith(".app/Contents/Info.plist"):
                                value = plistlib.loads(data)
                                value["SkyrocketReleaseSequence"] = wrong_sequence
                                data = plistlib.dumps(value)
                            new.writestr(entry, data)
                    archive.write_bytes(changed.getvalue())
                elif scenario == "missing_sequence":
                    metadata.pop("release_sequence")
                elif scenario == "bool_sequence":
                    metadata["release_sequence"] = True
                else:
                    metadata["release_sequence"] = wrong_sequence
                self._write_signed(manifest, metadata)
                expected = "release_sequence" if scenario in ("missing_sequence", "bool_sequence") else "四处发布序号不一致"
                with patch.object(self.tool, "publication_snapshot", return_value=(
                        archive.read_bytes(), manifest.read_bytes(), metadata["version"])), \
                     patch.object(self.tool, "github_token") as credentials, \
                     patch.object(self.tool, "request") as request, \
                     patch.object(sys, "argv", ["p", "--assets", str(assets), "--notes", str(notes)]), \
                     contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SystemExit, expected):
                        self.tool.main()
                    credentials.assert_not_called()
                    request.assert_not_called()
                self.assertEqual(self.state.log, [])
        for path, data in originals.items():
            path.write_bytes(data)

    def test_preflight_snapshot_survives_local_file_replacement(self):
        assets, notes = self._workspace()
        manifest = assets / self.tool.MANIFEST_PATH
        snapshot = self.tool.publication_snapshot

        def replace_after_check(*args):
            result = snapshot(*args)
            (assets / ARCHIVE_NAME).write_bytes(b"replaced")
            manifest.write_bytes(b'{"version":"wrong-version"}')
            return result

        with patch.object(self.tool, "publication_snapshot", side_effect=replace_after_check), \
                patch.object(self.tool, "github_token", side_effect=AssertionError("不得读取凭据")), \
                patch.object(sys, "argv", ["publish_update_release.py", "--assets", str(assets),
                                          "--notes", str(notes)]):
            with self.assertRaisesRegex(SystemExit, "发布前序号核验失败"):
                self.tool.main()
        self.assertEqual(self.state.log, [])

    def test_credential_never_appears_in_request_line_but_in_header(self):
        assets, notes = self._workspace()
        self._publish(assets, notes, token="sekret-token")
        # urllib 会把请求头名规范化成 "X-github-api-version" 这种形态，
        # 所以服务器侧统一按小写记录，两边同口径才测得出"有没有发出去"。
        auth = self.state.last_headers.get("authorization", "")
        self.assertTrue(auth.startswith("Basic "), auth)
        decoded = base64.b64decode(auth.split(" ", 1)[1]).decode()
        self.assertEqual(decoded, "x-access-token:sekret-token")
        self.assertEqual(self.state.last_headers.get("x-github-api-version"),
                         "2022-11-28")
        self.assertEqual(self.state.last_headers.get("accept"),
                         "application/vnd.github+json")
        logged = " ".join(path for _, path in self.state.log)
        self.assertNotIn("sekret-token", logged, "凭据不得出现在 URL / 路由里")


def setattr_chain(module, roots):
    """addCleanup 用：把两个 API 根还原，避免污染同进程其它用例。"""
    module.API_ROOT, module.UPLOAD_ROOT = roots


if __name__ == "__main__":
    unittest.main()
