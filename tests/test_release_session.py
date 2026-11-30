"""发布会话身份与候选缓存索引的测试。"""
import json
import subprocess
import tempfile
import warnings
from pathlib import Path
from unittest import mock

from tests._base import SFCase
from tools import quality_evidence
from tools import release_session


class ReleaseSessionCase(SFCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory(prefix="sf_release_session_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "build" / "release-session.json"
        self.env = quality_evidence.gate_stamp.git_env()
        self.env.update(GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test")
        self.git("init", "-q")
        for name in ("README.md", "docs/INSTALL.md", "release_notes.txt", "SECURITY.md",
                     "NOTICE.md", "LICENSE", "StockFloat.spec", "sf_constants.py", "fixture.py"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("build/\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], env=self.env,
                              check=True, capture_output=True, text=True)

    def test_direct_script_entry_resolves_canonical_tools_imports(self):
        proc = subprocess.run(
            [
                str(Path(__file__).resolve().parents[1] / ".venv" / "bin" / "python3"),
                str(Path(__file__).resolve().parents[1] / "tools" / "release_session.py"),
                "stop-helper", "--pid", "1", "--started-at", "never",
                "--root", str(self.root), "--state", str(self.path),
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertNotIn("ModuleNotFoundError: No module named 'tools'", proc.stderr)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

        session = release_session.create_session(self.root, self.path, "9.9.9")

        self.assertRegex(session["session_id"], r"^REL-[0-9a-f]{12}$")
        self.assertEqual(session["version"], "9.9.9")  # discipline-ok(R1): 固定协议版本夹具用于校验 source identity 未伪造版本
        self.assertEqual(session["source"]["fingerprint"],
                         quality_evidence.source_snapshot(self.root)["fingerprint"])
        self.assertEqual(session["workspace_token"], quality_evidence.workspace_token(self.root))
        self.assertEqual(session, release_session.load_session(self.root, self.path))
        self.assertEqual(session["schema_version"], 1)
        self.assertEqual(session["artifacts"], {})
        self.assertEqual(session["recovery"], {"stage": "source_open"})

    def test_session_creation_and_reading_are_bound_to_root_and_safe_writer(self):
        target = self.root / "build" / "bound.json"
        with mock.patch.object(release_session.release_anchor, "write_atomic") as writer:
            session = release_session.create_session(self.root, target, "9.9.9")
        writer.assert_called_once()
        self.assertEqual(session["version"], "9.9.9")  # discipline-ok(R1): 固定协议版本夹具用于校验 source identity 未伪造版本
        with self.assertRaises(ValueError):
            release_session.load_session(self.root, self.root.parent / self.root.name)

    def test_create_session_rejects_existing_and_outside_paths(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for value in ("existing",):
            self.path.write_text(value, encoding="utf-8")
        with self.assertRaises(ValueError):
            release_session.create_session(self.root, self.path, "9.9.9")
        with self.assertRaises(ValueError):
            release_session.create_session(self.root, self.root.parent / "outside.json", "9.9.9")

    def test_load_session_rejects_invalid_schema_identity_and_artifact_index(self):
        cases = (
            {"schema_version": 99},
            {"schema_version": 1, "session_id": "bad", "artifacts": {}},
            {"schema_version": 1, "session_id": "REL-0123456789ab", "artifacts": []},
        )
        for value in cases:
            with self.subTest(value=value):
                target = self.root / "build" / "invalid.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ValueError):
                    release_session.load_session(self.root, target)

    def test_validate_session_rejects_bad_artifact_rows_and_tokens(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        for artifact in ({}, {"path": "/outside", "kind": "file"}, {"path": "missing.dmg", "kind": "file"}):
            broken = json.loads(json.dumps(session))
            broken["artifacts"] = {"dmg": artifact}
            with self.subTest(artifact=artifact), self.assertRaises(ValueError):
                release_session.validate_session(self.root, broken, version="9.9.9")

    def test_validate_session_rejects_changed_build_input(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        (self.root / "StockFloat.spec").write_text("changed", encoding="utf-8")

        with self.assertRaises(ValueError):
            release_session.validate_session(self.root, session, version="9.9.9")

    def test_bind_artifact_rejects_duplicate_role_and_records_token(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")

        bound = release_session.bind_artifact(session, "dmg", artifact, self.root)

        self.assertEqual(bound["artifacts"]["dmg"]["path"], "candidate.dmg")
        self.assertEqual(bound["artifacts"]["dmg"]["kind"], "file")
        with self.assertRaises(ValueError):
            release_session.bind_artifact(bound, "dmg", artifact, self.root)

    def test_bind_artifact_rejects_unsafe_paths_and_missing_artifacts(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        outside = self.root.parent / "outside.dmg"
        outside.write_bytes(b"outside")
        self.addCleanup(outside.unlink, missing_ok=True)

        for path in (outside, self.root / "missing.dmg", self.root / ".." / self.root.name / "escape.dmg"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                release_session.bind_artifact(session, "dmg", path, self.root)

        target = self.root / "real.dmg"
        target.write_bytes(b"real")
        link = self.root / "link.dmg"
        link.symlink_to(target)
        self.addCleanup(link.unlink, missing_ok=True)
        with self.assertRaises(ValueError):
            release_session.bind_artifact(session, "dmg", link, self.root)

    def test_session_fingerprint_is_stable_across_recovery_updates(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        before = release_session.session_fingerprint(session)
        changed = json.loads(json.dumps(session))
        changed["recovery"]["stage"] = "candidate_ready"
        changed["evidence"]["note"] = "later"

        self.assertEqual(before, release_session.session_fingerprint(changed))

    def test_recovery_hint_is_advisory_and_names_the_stage(self):
        release_session.create_session(self.root, self.path, "9.9.9")

        hint = release_session.recovery_hint(self.root, self.path, "candidate_ready")

        self.assertIn(str(self.root), hint)
        self.assertIn(str(self.path), hint)
        self.assertIn("candidate_ready", hint)
        self.assertNotIn("--apply", hint)

    def test_stop_helper_refuses_to_kill_pid_when_process_identity_or_command_does_not_match(self):
        with mock.patch.object(release_session, "helper_process_snapshot",
                               return_value={"pid": 123, "started_at": "new", "command": "other"}), \
                mock.patch.object(release_session.os, "kill") as kill, \
                mock.patch.object(release_session.os, "waitpid") as waitpid:
            self.assertFalse(release_session.stop_owned_helper(
                123, "old", self.root, self.path
            ))
        kill.assert_not_called()
        waitpid.assert_not_called()

    def test_stop_helper_kills_and_waits_only_matching_helper(self):
        with mock.patch.object(release_session, "helper_process_snapshot",
                               return_value={"pid": 123, "started_at": "same", "command": "release_session.py hold-lock --root %s --state %s" % (self.root, self.path)}), \
                mock.patch.object(release_session.os, "kill") as kill, \
                mock.patch.object(release_session.os, "waitpid") as waitpid:
            self.assertTrue(release_session.stop_owned_helper(
                123, "same", self.root, self.path
            ))
        kill.assert_called_once()
        waitpid.assert_not_called()

    def test_load_session_wraps_corrupt_json_and_rejects_version_or_workspace_drift(self):
        target = self.root / "build" / "corrupt.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"{not-json")
        with self.assertRaisesRegex(ValueError, "invalid release session"):
            release_session.load_session(self.root, target)

        session = release_session.create_session(self.root, self.path, "9.9.9")
        with self.assertRaisesRegex(ValueError, "版本不匹配"):
            release_session.validate_session(self.root, session, version="9.9.8")
        with mock.patch.object(release_session.evidence, "source_snapshot", return_value={"changed": True}), \
                self.assertRaisesRegex(ValueError, "源码或文档"):
            release_session.validate_session(self.root, session)
        with mock.patch.object(release_session.evidence, "source_snapshot", return_value=session["source"]), \
                mock.patch.object(release_session.evidence, "workspace_token", return_value="changed-workspace"), \
                self.assertRaisesRegex(ValueError, "工作区"):
            release_session.validate_session(self.root, session)

    def test_validate_session_rejects_malformed_artifact_rows_and_token_drift(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        bound = release_session.bind_artifact(session, "dmg", artifact, self.root)
        for broken in (
                {"dmg": []},
                {"dmg": {"path": "candidate.dmg"}},
                {"dmg": {"path": "/candidate.dmg", "kind": "file"}},
                {"dmg": {"path": "missing.dmg", "kind": "file"}},
        ):
            value = json.loads(json.dumps(bound))
            value["artifacts"] = broken
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                release_session.validate_session(self.root, value)

        artifact.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "发生变化"):
            release_session.validate_session(self.root, bound)

    def test_helper_process_snapshot_handles_invalid_pid_ps_failure_and_empty_output(self):
        self.assertIsNone(release_session.helper_process_snapshot(0))
        with mock.patch.object(release_session.subprocess, "run", side_effect=OSError("ps missing")):
            self.assertIsNone(release_session.helper_process_snapshot(123))
        failed = type("Result", (), {"returncode": 1, "stdout": ""})()
        with mock.patch.object(release_session.subprocess, "run", return_value=failed):
            self.assertIsNone(release_session.helper_process_snapshot(123))
        empty = type("Result", (), {"returncode": 0, "stdout": ""})()
        with mock.patch.object(release_session.subprocess, "run", return_value=empty):
            self.assertIsNone(release_session.helper_process_snapshot(123))

    def test_stop_helper_accepts_matching_paths_and_treats_already_dead_as_stopped(self):
        command = "python tools/release_session.py hold-lock --root %s --state %s" % (self.root, self.path)
        snapshot = {"started_at": "same", "command": command}
        with mock.patch.object(release_session, "helper_process_snapshot", return_value=snapshot), \
                mock.patch.object(release_session.os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(release_session.stop_owned_helper(123, "same", self.root, self.path))

    def test_cli_stop_helper_returns_nonzero_for_unowned_helper(self):
        with mock.patch.object(release_session, "stop_owned_helper", return_value=False):
            self.assertEqual(release_session.main([
                "stop-helper", "--pid", "123", "--started-at", "old",
                "--root", str(self.root), "--state", str(self.path),
            ]), 1)

    def test_hold_lock_rejects_legacy_state_and_main_dispatches_hold_lock(self):
        import sys
        with mock.patch.dict(sys.modules, {"release_state": mock.Mock(validate=mock.Mock(return_value={}))}):
            with self.assertRaisesRegex(ValueError, "历史发布状态"):
                release_session.hold_lock(self.root, self.path)
        with mock.patch.object(release_session, "hold_lock", return_value=7) as hold:
            self.assertEqual(release_session.main([
                "hold-lock", "--root", str(self.root), "--state", str(self.path),
            ]), 7)
            hold.assert_called_once_with(self.root.resolve(), self.path)

    def test_session_path_and_artifact_readers_reject_symlinks_and_invalid_rows(self):
        nested = self.root / "nested"
        nested.mkdir()
        target = nested / "artifact.dmg"
        target.write_bytes(b"fixture")
        link = self.root / "linked-artifact.dmg"
        link.symlink_to(target)
        self.addCleanup(link.unlink, missing_ok=True)
        with self.assertRaisesRegex(ValueError, "软链接"):
            release_session._relative_artifact(link, self.root)  # discipline-ok(R5): 直接检验会话产物顶层链接拒绝路径
        for item in ({}, {"path": "../artifact.dmg"}, {"path": "/outside"}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                release_session._artifact_from_session(item, self.root)  # discipline-ok(R5): 直接检验会话持久化产物行的路径 schema
        escaped = self.root.parent / "outside-session.json"
        with self.assertRaisesRegex(ValueError, "绑定在 release root"):
            release_session._session_path(self.root, escaped)  # discipline-ok(R5): 直接检验 session 状态路径越界拒绝

    def test_validate_session_rejects_schema_workspace_and_artifact_token_failures(self):
        session = release_session.create_session(self.root, self.path, "9.9.9")
        for value in ({**session, "schema_version": 0}, {**session, "artifacts": []}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                release_session.validate_session(self.root, value)  # discipline-ok(R5): 直接检验会话 schema 和索引类型失败边界
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"fixture")
        bound = release_session.bind_artifact(session, "dmg", artifact, self.root)
        malformed = json.loads(json.dumps(bound))
        malformed["artifacts"] = {"dmg": {"path": "candidate.dmg", "kind": "file"}}
        with self.assertRaises(ValueError):
            release_session.validate_session(self.root, malformed)
        with mock.patch.object(release_session.evidence, "source_snapshot", return_value=bound["source"]), \
                mock.patch.object(release_session.evidence, "workspace_token", return_value=bound["workspace_token"]), \
                mock.patch.object(release_session.evidence, "artifact_token", side_effect=OSError("gone")):
            with self.assertRaises(OSError):
                release_session.validate_session(self.root, bound)  # discipline-ok(R5): 直接检验已绑定产物 token 获取失败不得被吞掉

    def test_helper_snapshot_and_cli_fail_closed_for_subprocess_and_unknown_command(self):
        failed = type("Result", (), {"returncode": 1, "stdout": "stale"})()
        with mock.patch.object(release_session.subprocess, "run", return_value=failed):
            self.assertIsNone(release_session.helper_process_snapshot(123))
        with self.assertRaises(SystemExit):
            release_session.main([])
        with mock.patch.object(release_session, "hold_lock", return_value=0):
            with self.assertRaises(SystemExit):
                release_session.main(["unknown"])

    def test_direct_import_fallback_and_main_unknown_command_raise_fail_closed(self):
        original_import = __import__

        def direct_import(name, globals=None, locals=None, fromlist=(), level=0):
            if level and name in {"quality_evidence", "release_anchor"}:
                raise ImportError("direct execution")
            return original_import(name, globals, locals, fromlist, level)

        source = Path(release_session.__file__).read_text(encoding="utf-8")
        module = type(release_session)("release_session_direct_fixture")
        module.__file__ = release_session.__file__
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ImportWarning)
            with mock.patch("builtins.__import__", side_effect=direct_import), \
                    mock.patch("importlib.import_module", side_effect=lambda name: {"tools.quality_evidence": quality_evidence, "tools.release_anchor": release_session.release_anchor}[name]):
                exec(compile(source, release_session.__file__, "exec"), module.__dict__)  # discipline-ok(R5): 模拟直接脚本 import 回退而不执行生产 CLI
        self.assertIs(module.evidence, quality_evidence)
        self.assertIs(module.release_anchor, release_session.release_anchor)
        with mock.patch.object(release_session.argparse if hasattr(release_session, "argparse") else __import__("argparse"), "ArgumentParser") as parser_type:
            parser = mock.Mock()
            parser.parse_args.return_value = type("Args", (), {"command": "unexpected"})()
            parser_type.return_value = parser
            with self.assertRaisesRegex(ValueError, "unknown release session command"):
                release_session.main(["unexpected"])
