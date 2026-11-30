# -*- coding: utf-8 -*-
import ast
import copy
import json
import multiprocessing
import os
import stat
import subprocess
import tempfile
import unittest
from tests._base import SFCase
from pathlib import Path
from unittest import mock

from tools import release_anchor
from tools.release_anchor import (
    ANCHOR_SCHEMA_VERSION,
    acquire_session_lock,
    anchor_digest,
    candidate_digest,
    candidate_identity,
    create_anchor,
    create_candidate,
    load_anchor,
    source_identity,
    write_atomic,
)


def load_anchor_from_value(value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as stream:
        json.dump(value, stream)
        stream.flush()
        return load_anchor(Path(stream.name).resolve())


def _create_candidate_process(root_text, anchor_path_text, candidate_path_text, result_queue):
    try:
        anchor_path = Path(anchor_path_text)
        create_candidate(
            Path(root_text),
            Path(candidate_path_text),
            load_anchor(anchor_path),
            1,
            {"dmg": Path("candidate.dmg")},
            anchor_path=anchor_path,
        )
    except FileExistsError:
        result_queue.put("exists")
    else:
        result_queue.put("created")


def _hold_lock(root_text, anchor_id, ready, release):
    root = Path(root_text)
    with acquire_session_lock(root, anchor_id):
        ready.set()
        release.wait(5)


class _FailingStream:
    def __init__(self, mode):
        self.mode = mode

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def write(self, _value):
        if self.mode == "write":
            raise OSError("write failed")
        return 1

    def flush(self):
        if self.mode == "flush":
            raise OSError("flush failed")

    def fileno(self):
        return 123


class ReleaseAnchorTests(SFCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix="sf-release-anchor-")
        self.root = Path(self.temp.name).resolve()
        self.anchor_path = self.root / "anchor.json"
        self._init_git_repo()

    def tearDown(self):
        self.temp.cleanup()
        super().tearDown()

    def _init_git_repo(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, env=env, check=True)
        (self.root / "fixture.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
             "add", "fixture.py"], cwd=self.root, env=env, check=True,
        )
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
             "commit", "-q", "-m", "fixture"], cwd=self.root, env=env, check=True,
        )

    def _create_candidate(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        candidate_path = self.root / "candidate.json"
        candidate = create_candidate(
            self.root, candidate_path, anchor, 1, {"dmg": Path("candidate.dmg")}, anchor_path=self.anchor_path,
        )
        return anchor, candidate, candidate_path

    def test_candidate_validation_rejects_dot_segments_and_artifact_token_drift(self):
        anchor, candidate, candidate_path = self._create_candidate()
        for artifact_path in ("./candidate.dmg", "nested/./candidate.dmg", "nested/../candidate.dmg"):
            invalid = copy.deepcopy(candidate)
            invalid["artifacts"]["dmg"]["path"] = artifact_path
            with self.assertRaises(ValueError):
                release_anchor.validate_candidate(self.root, invalid, self.anchor_path)

        (self.root / "candidate.dmg").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            release_anchor.validate_candidate(self.root, candidate, self.anchor_path)

    def test_candidate_validation_requires_parent_anchor_digest_to_bind_real_anchor(self):
        anchor, candidate, _candidate_path = self._create_candidate()
        invalid = copy.deepcopy(candidate)
        invalid["parent_anchor_digest"] = "0" * 64
        with self.assertRaises(ValueError):
            release_anchor.validate_candidate(self.root, invalid, self.anchor_path)

    def test_temp_alias_with_internal_symlink_never_reaches_target(self):
        with tempfile.TemporaryDirectory(prefix="sf-anchor-alias-", dir="/private/tmp") as temp:
            parent = Path(temp)
            real = parent / "real"
            real.mkdir()
            (parent / "link").symlink_to(real, target_is_directory=True)
            # The resolver sees a clean path while the actual lexical path is unsafe.
            alias_path = Path("/tmp") / parent.name / "link" / "anchor.json"
            with mock.patch.object(release_anchor.os.path, "realpath", return_value=str(real)):
                with self.assertRaises(OSError):
                    write_atomic(alias_path, {"fixture": True})
            self.assertFalse((real / "anchor.json").exists())

    def test_internal_symlink_under_system_temp_alias_is_rejected(self):
        temp_root = Path(tempfile.mkdtemp(prefix="sf-anchor-alias-", dir="/private/tmp"))
        self.addCleanup(lambda: temp_root.rmdir())
        real = temp_root / "real"
        real.mkdir()
        self.addCleanup(lambda: real.rmdir())
        link = temp_root / "link"
        link.symlink_to(real, target_is_directory=True)
        self.addCleanup(link.unlink)
        alias_path = Path("/tmp") / temp_root.name / "link" / "anchor.json"

        with self.assertRaises(OSError):
            write_atomic(alias_path, {"fixture": True})
        self.assertFalse((real / "anchor.json").exists())

    def test_lock_rejects_symlinked_lock_directory_and_lock_file_duplicate(self):
        anchor_id = "REL-0123456789ab"
        outside = Path(self.temp.name).parent / f"sf-lock-outside-{os.getpid()}"
        outside.mkdir()
        try:
            lock_dir = self.root / ".release-session-locks"
            lock_dir.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, anchor_id):
                    pass
            lock_dir.unlink()
            lock_dir.mkdir()
            (lock_dir / f"{anchor_id}.lock").symlink_to(outside / "lock")
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, anchor_id):
                    pass
        finally:
            if outside.exists():
                for item in outside.iterdir():
                    item.unlink()
                outside.rmdir()

    def test_load_anchor_rejects_symlinked_file_instead_of_following_it(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        outside = self.root.parent / f"sf-anchor-outside-{os.getpid()}.json"
        outside.write_bytes(self.anchor_path.read_bytes())
        link = self.root / "anchor-link.json"
        link.symlink_to(outside)
        self.addCleanup(outside.unlink, missing_ok=True)
        self.addCleanup(link.unlink, missing_ok=True)

        with self.assertRaisesRegex(ValueError, "invalid release anchor|symlink"):
            load_anchor(link, root=self.root)
        self.assertEqual(load_anchor(self.anchor_path, root=self.root), anchor)

    def test_safe_anchor_reads_fail_closed_when_nofollow_or_dir_fd_is_unavailable(self):
        create_anchor(self.root, self.anchor_path, "9.9.9", None)
        with mock.patch.object(release_anchor.os, "O_NOFOLLOW", None):
            with self.assertRaisesRegex(RuntimeError, "O_NOFOLLOW"):
                load_anchor(self.anchor_path, root=self.root)
        with mock.patch.object(release_anchor.os, "supports_dir_fd", set()):
            with self.assertRaisesRegex(RuntimeError, "dir_fd"):
                load_anchor(self.anchor_path, root=self.root)

    def test_validate_candidate_requires_persisted_anchor_identity_to_match_candidate(self):
        anchor, candidate, _candidate_path = self._create_candidate()
        mismatched = copy.deepcopy(anchor)
        mismatched["version"] = "8.8.8"
        with mock.patch.object(release_anchor, "load_anchor", return_value=mismatched):
            with self.assertRaisesRegex(ValueError, "version|source identity|persisted anchor"):
                release_anchor.validate_candidate(self.root, candidate, self.anchor_path)

    def test_load_candidate_rejects_symlinked_candidate_file(self):
        _anchor, _candidate, candidate_path = self._create_candidate()
        outside = self.root.parent / f"sf-candidate-outside-{os.getpid()}.json"
        outside.write_bytes(candidate_path.read_bytes())
        link = self.root / "candidate-link.json"
        link.symlink_to(outside)
        self.addCleanup(outside.unlink, missing_ok=True)
        self.addCleanup(link.unlink, missing_ok=True)

        with self.assertRaisesRegex(ValueError, "invalid release candidate|symlink"):
            release_anchor.load_candidate(link, self.root, self.anchor_path)

    def test_lock_rejects_symlinked_lock_directory_and_lock_file_duplicate_2(self):
        anchor_id = "REL-0123456789ab"
        outside = Path(self.temp.name).parent / f"sf-lock-outside-{os.getpid()}"
        outside.mkdir()
        try:
            lock_dir = self.root / ".release-session-locks"
            lock_dir.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, anchor_id):
                    pass
            lock_dir.unlink()
            lock_dir.mkdir()
            (lock_dir / f"{anchor_id}.lock").symlink_to(outside / "lock")
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, anchor_id):
                    pass
        finally:
            if outside.exists():
                for item in outside.iterdir():
                    item.unlink()
                outside.rmdir()

    def test_lock_stays_in_open_directory_when_parent_is_replaced_before_lock_open(self):
        anchor_id = "REL-0123456789ab"
        lock_dir = self.root / ".release-session-locks"
        lock_dir.mkdir()
        outside = Path(self.temp.name).parent / f"sf-lock-race-outside-{os.getpid()}"
        moved = self.root / ".release-session-locks-original"
        outside.mkdir()
        real_lock_directory = release_anchor._lock_directory  # discipline-ok(R5): 保存私有目录打开函数以构造父目录替换竞态

        def replace_parent_after_open(root):
            result = real_lock_directory(root)
            lock_dir.rename(moved)
            lock_dir.symlink_to(outside, target_is_directory=True)
            return result

        try:
            with mock.patch.object(release_anchor, "_lock_directory", side_effect=replace_parent_after_open):
                with acquire_session_lock(self.root, anchor_id):
                    pass
            self.assertFalse((outside / f"{anchor_id}.lock").exists())
            self.assertTrue((moved / f"{anchor_id}.lock").exists())
        finally:
            if lock_dir.is_symlink():
                lock_dir.unlink()
            if moved.exists():
                for item in moved.iterdir():
                    item.unlink()
                moved.rmdir()
            if outside.exists():
                for item in outside.iterdir():
                    item.unlink()
                outside.rmdir()

    def test_pid_present_without_provable_identity_is_session_busy(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": 1234,
            "started_at": "2026-11-27T00:00:00+00:00", "root": str(self.root),
            "owner_token": "0" * 32,
        }), encoding="utf-8")
        with mock.patch("tools.release_anchor._pid_identity", return_value=None):
            with mock.patch("tools.release_anchor._pid_is_alive", return_value=True):
                with self.assertRaisesRegex(RuntimeError, "session_busy.*identity"):
                    with acquire_session_lock(self.root, anchor_id):
                        pass

    def test_live_reused_pid_with_different_start_time_is_not_reclaimed(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": 1234,
            "started_at": "old-process-start", "root": str(self.root),
            "owner_token": "0" * 32,
        }), encoding="utf-8")
        with mock.patch.object(release_anchor, "_pid_is_alive", return_value=True), \
                mock.patch.object(release_anchor, "_pid_identity", side_effect=lambda pid: "current-start" if pid == os.getpid() else "different-start"):
            with self.assertRaisesRegex(RuntimeError, "session_busy.*identity"):
                with acquire_session_lock(self.root, anchor_id):
                    pass

    def test_lock_owner_started_at_is_bound_to_process_identity(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        with acquire_session_lock(self.root, anchor_id):
            owner = json.loads(lock_path.read_text(encoding="utf-8"))  # discipline-ok(R5): 读取锁文件内容以验证持有者身份字段
            self.assertEqual(owner["anchor_id"], anchor_id)
            self.assertEqual(owner["started_at"], release_anchor._pid_identity(os.getpid()))  # discipline-ok(R5): 直接检查锁拥有者的进程身份字段以验证活锁绑定

    def test_owner_record_type_error_is_session_busy_not_crash(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": [],
            "started_at": "2026-11-27T00:00:00+00:00", "root": str(self.root),
            "owner_token": "0" * 32,
        }), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            with acquire_session_lock(self.root, anchor_id):
                pass

    def test_anchor_digest_excludes_mutable_state_and_candidate_child(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        before = anchor_digest(anchor)
        changed = copy.deepcopy(anchor)
        changed["metadata"] = {"note": "later"}
        self.assertEqual(before, anchor_digest(changed))
        self.assertNotIn("candidate_identity", anchor)

    def test_anchor_digest_changes_on_source_identity(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        changed = copy.deepcopy(anchor)
        changed["source_identity"]["fingerprint"] = "b" * 32
        self.assertNotEqual(anchor_digest(anchor), anchor_digest(changed))

    def test_candidate_child_has_independent_digest_and_parent_binding(self):
        anchor, candidate, candidate_path = self._create_candidate()
        self.assertEqual(candidate["parent_anchor_id"], anchor["anchor_id"])
        self.assertEqual(candidate["parent_anchor_digest"], anchor_digest(anchor))
        self.assertEqual(candidate["candidate_generation"], 1)
        self.assertEqual(candidate_digest(candidate), candidate_digest(json.loads(candidate_path.read_text())))
        self.assertEqual(anchor_digest(anchor), anchor_digest(load_anchor(self.anchor_path)))

    def test_candidate_generation_must_be_positive_and_child_is_immutable(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        with self.assertRaises(ValueError):
            candidate_identity(
                self.root, anchor["source_identity"], "9.9.9", {"dmg": artifact},
                parent_anchor=anchor,
                candidate_generation=0,
            )
        child_path = self.root / "candidate.json"
        create_candidate(self.root, child_path, anchor, 1, {"dmg": Path("candidate.dmg")}, anchor_path=self.anchor_path)
        with self.assertRaises(FileExistsError):
            create_candidate(self.root, child_path, anchor, 2, {"dmg": Path("candidate.dmg")})

    def test_concurrent_candidate_creation_allows_only_one_writer_and_never_overwrites(self):
        anchor, _candidate, candidate_path = self._create_candidate()
        original = candidate_path.read_bytes()
        candidate_path.unlink()
        ctx = multiprocessing.get_context("spawn")
        results = ctx.Queue()
        processes = [
            ctx.Process(
                target=_create_candidate_process,
                args=(str(self.root), str(self.anchor_path), str(candidate_path), results),
            )
            for _ in range(2)
        ]
        for process in processes:
            process.start()
        outcomes = sorted(results.get(timeout=10) for _ in processes)
        for process in processes:
            process.join(10)
        self.assertEqual(outcomes, ["created", "exists"])
        self.assertEqual(json.loads(candidate_path.read_bytes())["parent_anchor_id"], anchor["anchor_id"])

    def test_create_no_replace_uses_original_directory_after_parent_swap(self):
        target_dir = self.root / "anchor-store"
        target_dir.mkdir()
        outside = Path(self.temp.name).parent / f"sf-create-race-outside-{os.getpid()}"
        outside.mkdir()
        moved = self.root / "anchor-store-original"
        target = target_dir / "anchor.json"
        real_open = release_anchor.os.open  # discipline-ok(R5): 保存底层 open 以构造目录替换竞态
        swapped = False

        def race_open(path, flags, mode=0o777, *, dir_fd=None):
            nonlocal swapped
            if not swapped and dir_fd is not None and path == "anchor.json":
                target_dir.rename(moved)
                target_dir.symlink_to(outside, target_is_directory=True)
                swapped = True
            return real_open(path, flags, mode, dir_fd=dir_fd)

        try:
            with mock.patch.object(release_anchor.os, "open", side_effect=race_open) as patched_open:
                with mock.patch.object(release_anchor.os, "supports_dir_fd", release_anchor.os.supports_dir_fd | {patched_open}):
                    release_anchor._create_no_replace(target, {"value": 1})  # discipline-ok(R5): 调用私有写入原语以验证父目录替换竞态
            self.assertEqual(json.loads((moved / "anchor.json").read_text(encoding="utf-8")), {"value": 1})
            self.assertFalse((outside / "anchor.json").exists())
        finally:
            if target_dir.is_symlink():
                target_dir.unlink()
            if moved.exists():
                (moved / "anchor.json").unlink()
                moved.rmdir()
            if outside.exists():
                for item in outside.iterdir():
                    item.unlink()
                outside.rmdir()

    def test_atomic_write_uses_original_directory_after_parent_swap(self):
        target_dir = self.root / "atomic-store"
        target_dir.mkdir()
        target = target_dir / "state.json"
        target.write_text(json.dumps({"version": "old"}), encoding="utf-8")
        outside = Path(self.temp.name).parent / f"sf-write-race-outside-{os.getpid()}"
        outside.mkdir()
        moved = self.root / "atomic-store-original"
        real_fsync = release_anchor.os.fsync
        sync_count = 0

        def race_fsync(fd):
            nonlocal sync_count
            result = real_fsync(fd)
            sync_count += 1
            if sync_count == 1:
                target_dir.rename(moved)
                target_dir.symlink_to(outside, target_is_directory=True)
            return result

        try:
            with mock.patch.object(release_anchor.os, "fsync", side_effect=race_fsync):
                write_atomic(target, {"version": "new"})
            self.assertEqual(json.loads((moved / "state.json").read_text(encoding="utf-8")), {"version": "new"})
            self.assertFalse((outside / "state.json").exists())
        finally:
            if target_dir.is_symlink():
                target_dir.unlink()
            if moved.exists():
                (moved / "state.json").unlink()
                moved.rmdir()
            if outside.exists():
                for item in outside.iterdir():
                    item.unlink()
                outside.rmdir()

        source = Path(__file__).parents[1] / "tools" / "release_anchor.py"
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        definitions = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_create_no_replace"
        ]
        self.assertEqual(len(definitions), 1)
        fsync_calls = [
            node for node in ast.walk(definitions[0])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and node.func.attr == "fsync"
        ]
        self.assertGreaterEqual(len(fsync_calls), 2)

    def test_create_anchor_uses_no_replace_and_preserves_existing_bytes(self):
        self.anchor_path.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        self.assertEqual(self.anchor_path.read_bytes(), b"existing")

    def test_schema_version_requires_exact_int_not_bool(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        invalid = copy.deepcopy(anchor)
        invalid["schema_version"] = True
        with self.assertRaises(ValueError):
            load_anchor_from_value(invalid)
        invalid = copy.deepcopy(anchor)
        invalid["schema_version"] = "1"
        with self.assertRaises(ValueError):
            load_anchor_from_value(invalid)

    def test_source_and_candidate_tokens_have_strict_shapes(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        invalid = copy.deepcopy(anchor)
        invalid["source_identity"]["files"][0]["token"] = {"unexpected": True}
        with self.assertRaises(ValueError):
            load_anchor_from_value(invalid)
        candidate = create_candidate(self.root, self.root / "candidate.json", anchor, 1, {"dmg": Path("candidate.dmg")})
        invalid_candidate = copy.deepcopy(candidate)
        invalid_candidate["artifacts"]["dmg"]["token"] = {"kind": "file"}
        with self.assertRaises(ValueError):
            candidate_digest(invalid_candidate)

    def test_candidate_parent_must_match_actual_anchor_not_only_id_and_digest(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        invalid = copy.deepcopy(anchor)
        invalid["anchor_id"] = "REL-abcdefabcdef"
        invalid["source_identity"]["fingerprint"] = "b" * 32
        with self.assertRaises(ValueError):
            candidate_identity(
                self.root, anchor["source_identity"], anchor["version"], {"dmg": Path("candidate.dmg")},
                parent_anchor=invalid,
                candidate_generation=1,
            )

    def test_bad_owner_token_is_session_busy_and_lock_file_remains_after_release(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": 99999999,
            "started_at": "2026-11-27T00:00:00+00:00", "root": str(self.root),
            "owner_token": "bad",
        }), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            with acquire_session_lock(self.root, anchor_id):
                pass
        lock_path.unlink()
        with acquire_session_lock(self.root, anchor_id):
            pass
        self.assertTrue(lock_path.exists())

    def test_anchor_validation_rejects_bad_source_shapes_and_artifact_tokens(self):
        anchor = create_anchor(self.root, self.root / "schema-anchor.json", "9.9.9", None)
        mutations = (
            {"source_identity": {"version": "9.9.9"}},
            {"metadata": []},
            {"created_at": ""},
            {"schema_version": True},
        )
        for mutation in mutations:
            invalid = copy.deepcopy(anchor)
            invalid.update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                load_anchor_from_value(invalid)
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        candidate = create_candidate(self.root, self.root / "candidate.json", anchor, 1, {"dmg": Path("candidate.dmg")})
        for token in ({"kind": "file"}, {"kind": "file", "sha256": "0" * 64, "entries": True, "content_sha256": "0" * 64}):
            invalid = copy.deepcopy(candidate)
            invalid["artifacts"]["dmg"]["token"] = token
            with self.subTest(token=token), self.assertRaises(ValueError):
                candidate_digest(invalid)

        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        self.assertEqual(anchor["schema_version"], ANCHOR_SCHEMA_VERSION)
        self.assertRegex(anchor["anchor_id"], r"^REL-[0-9a-f]{12}$")
        self.assertEqual(anchor["version"], anchor["source_identity"]["version"])
        self.assertEqual(anchor["baseline"], "a" * 40)
        self.assertEqual(anchor["metadata"], {})
        self.assertEqual(anchor["source_identity"], source_identity(self.root, anchor["version"]))
        with self.assertRaises(ValueError):
            create_anchor(self.root, self.root / "bad.json", "9.9", None)
        with self.assertRaises(ValueError):
            create_anchor(self.root, self.root / "bad.json", "v9.9.9", None)

    def test_load_anchor_rejects_unknown_fields_bad_types_and_missing_digest_fields(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        for mutation in (
            {"unknown": True},
            {"version": 999},
            {"baseline": "not-a-commit"},
            {"source_identity": None},
        ):
            invalid = copy.deepcopy(anchor)
            invalid.update(mutation)
            self.anchor_path.write_text(json.dumps(invalid), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_anchor(self.anchor_path)
        invalid = copy.deepcopy(anchor)
        invalid.pop("source_identity")
        with self.assertRaises(ValueError):
            anchor_digest(invalid)
        invalid = copy.deepcopy(anchor)
        invalid["unexpected"] = 1
        with self.assertRaises(ValueError):
            anchor_digest(invalid)

    def test_atomic_write_preserves_previous_bytes_when_write_flush_fsync_or_replace_fails(self):
        original = {"version": "old"}
        write_atomic(self.anchor_path, original)
        previous = self.anchor_path.read_bytes()
        failures = (
            ("write", mock.patch("tools.release_anchor.os.fdopen", return_value=_FailingStream("write"))),
            ("flush", mock.patch("tools.release_anchor.os.fdopen", return_value=_FailingStream("flush"))),
            ("fsync", mock.patch("tools.release_anchor.os.fsync", side_effect=OSError("fsync failed"))),
            ("replace", mock.patch("tools.release_anchor.os.replace", side_effect=OSError("replace failed"))),
        )
        for _name, failure in failures:
            with failure:
                with self.assertRaises(OSError):
                    write_atomic(self.anchor_path, {"version": "new"})
            self.assertEqual(self.anchor_path.read_bytes(), previous)

    def test_atomic_write_fails_closed_when_directory_fsync_fails_after_replace(self):
        write_atomic(self.anchor_path, {"version": "old"})
        with mock.patch("tools.release_anchor.os.fsync", side_effect=[None, OSError("directory fsync failed")]):
            with self.assertRaises(OSError):
                write_atomic(self.anchor_path, {"version": "new"})
        self.assertEqual(json.loads(self.anchor_path.read_text(encoding="utf-8")), {"version": "new"})

    def test_load_anchor_rejects_corrupt_json_without_overwriting(self):
        self.anchor_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_anchor(self.anchor_path)
        self.assertEqual(self.anchor_path.read_text(encoding="utf-8"), "{not-json")

    def test_candidate_recomputes_source_and_rejects_external_mismatch(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        stale_source = copy.deepcopy(anchor["source_identity"])
        (self.root / "fixture.py").write_text("VALUE = 2\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            candidate_identity(
                self.root, stale_source, "9.9.9", {"dmg": artifact},
                parent_anchor=anchor,
                candidate_generation=1,
            )

    def test_candidate_rejects_absolute_parent_and_symlinked_intermediate_or_escape(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        kwargs = {
            "parent_anchor": anchor,
            "candidate_generation": 1,
        }
        with self.assertRaises(ValueError):
            candidate_identity(self.root, anchor["source_identity"], "9.9.9", {"dmg": artifact}, **kwargs)
        with self.assertRaises(ValueError):
            candidate_identity(self.root, anchor["source_identity"], "9.9.9", {"dmg": Path("../candidate.dmg")}, **kwargs)
        outside = Path(self.temp.name).parent / f"sf-outside-{os.getpid()}"
        outside.mkdir()
        try:
            (outside / "candidate.dmg").write_bytes(b"outside")
            intermediate = self.root / "nested"
            intermediate.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                candidate_identity(self.root, anchor["source_identity"], "9.9.9", {"dmg": Path("nested/candidate.dmg")}, **kwargs)
        finally:
            (outside / "candidate.dmg").unlink()
            outside.rmdir()

    def test_candidate_identity_records_relative_artifact_tokens(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", "a" * 40)
        identity = candidate_identity(
            self.root, anchor["source_identity"], "9.9.9", {"dmg": Path("candidate.dmg")},
            parent_anchor=anchor,
            candidate_generation=1,
        )
        self.assertEqual(identity["version"], anchor["version"])
        self.assertEqual(identity["source_identity"], anchor["source_identity"])
        self.assertEqual(identity["artifacts"]["dmg"]["path"], "candidate.dmg")
        self.assertEqual(identity["artifacts"]["dmg"]["token"]["kind"], "file")

    def test_lock_rejects_bad_anchor_id_and_bad_owner_records_fail_closed(self):
        with self.assertRaises(ValueError):
            with acquire_session_lock(self.root, "REL-not-hex"):
                pass
        lock_path = self.root / ".release-session-locks" / "REL-0123456789ab.lock"
        lock_path.parent.mkdir(parents=True)
        for owner in (
            {"anchor_id": "REL-0123456789ab", "pid": "123", "started_at": "now", "root": str(self.root), "owner_token": "x"},
            {"anchor_id": "REL-0123456789ab", "pid": os.getpid(), "started_at": "now", "root": str(self.root)},
            {"anchor_id": "REL-other000000", "pid": 99999999, "started_at": "now", "root": str(self.root), "owner_token": "0" * 32},
        ):
            lock_path.write_text(json.dumps(owner), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, "REL-0123456789ab"):
                    pass

    def test_same_anchor_lock_rejects_second_owner(self):
        anchor_id = "REL-0123456789ab"
        with acquire_session_lock(self.root, anchor_id):
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                with acquire_session_lock(self.root, anchor_id):
                    pass

    def test_same_anchor_lock_rejects_second_process_without_side_effect(self):
        anchor_id = "REL-0123456789ab"
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()
        process = ctx.Process(target=_hold_lock, args=(str(self.root), anchor_id, ready, release))
        process.start()
        self.assertTrue(ready.wait(5))
        marker = self.root / "side-effect.txt"
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            with acquire_session_lock(self.root, anchor_id):
                marker.write_text("must not happen", encoding="utf-8")
        self.assertFalse(marker.exists())
        release.set()
        process.join(5)
        self.assertEqual(process.exitcode, 0)  # discipline-ok(R6): exitcode 是子进程退出状态而非布局尺寸

    def test_stale_owner_record_can_be_reclaimed_but_current_pid_is_busy(self):
        anchor_id = "REL-0123456789ab"
        lock_path = self.root / ".release-session-locks" / f"{anchor_id}.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": 99999999,
            "started_at": "2026-11-27T00:00:00+00:00", "root": str(self.root),
            "owner_token": "0" * 32,
        }), encoding="utf-8")
        with acquire_session_lock(self.root, anchor_id):
            owner = json.loads(lock_path.read_text(encoding="utf-8"))  # discipline-ok(R5): 读取锁文件内容以验证持有者身份字段
            self.assertEqual(owner["anchor_id"], anchor_id)
            self.assertEqual(owner["pid"], os.getpid())

        lock_path.write_text(json.dumps({
            "anchor_id": anchor_id, "pid": os.getpid(),
            "started_at": "2026-11-27T00:00:00+00:00", "root": str(self.root),
            "owner_token": "1" * 32,
        }), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            with acquire_session_lock(self.root, anchor_id):
                pass

    def test_lock_rejects_corrupt_json_and_different_anchors_can_lock_independently(self):
        lock_path = self.root / ".release-session-locks" / "REL-0123456789ab.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            with acquire_session_lock(self.root, "REL-0123456789ab"):
                pass
        lock_path.unlink()
        with acquire_session_lock(self.root, "REL-0123456789ab"):
            with acquire_session_lock(self.root, "REL-abcdefabcdef"):
                pass
    def test_validate_artifact_token_rejects_bad_digest_entries_and_content(self):
        for token in (
                {"kind": "file", "sha256": "bad", "entries": 1, "content_sha256": "0" * 64},
                {"kind": "file", "sha256": "0" * 64, "entries": True, "content_sha256": "0" * 64},
                {"kind": "file", "sha256": "0" * 64, "entries": 0, "content_sha256": "0" * 64},
                {"kind": "file", "sha256": "0" * 64, "entries": 1, "content_sha256": "bad"},
                {"kind": "directory", "sha256": "0" * 64, "entries": 1, "content_sha256": "0" * 64},
        ):
            with self.subTest(token=token), self.assertRaises(ValueError):
                release_anchor._validate_artifact_token(token)  # discipline-ok(R5): validate the persisted token protocol boundary

    def test_anchor_validation_rejects_source_identity_field_and_shape_drift(self):
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        mutations = (
            {"source_identity": {**anchor["source_identity"], "algorithm": ""}},
            {"source_identity": {**anchor["source_identity"], "fingerprint": "bad"}},
            {"source_identity": {**anchor["source_identity"], "head": ""}},
            {"source_identity": {**anchor["source_identity"], "files": []}},
            {"source_identity": {**anchor["source_identity"], "files": [{"path": "/absolute", "token": "0000:" + "0" * 64}]}},
            {"source_identity": {**anchor["source_identity"], "files": [{"path": "x", "token": "bad"}]}},
            {"version": "9.9"},
            {"baseline": "A" * 40},
            {"anchor_id": "REL-bad"},
            {"metadata": []},
        )
        for mutation in mutations:
            invalid = copy.deepcopy(anchor)
            invalid.update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                release_anchor._validate_anchor(invalid)  # discipline-ok(R5): exercise persisted anchor schema rejection

    def test_candidate_identity_rejects_parent_source_roles_and_version_boundaries(self):
        artifact = self.root / "candidate.dmg"
        artifact.write_bytes(b"candidate")
        anchor = create_anchor(self.root, self.anchor_path, "9.9.9", None)
        cases = (
            (None, "parent anchor"),
            (anchor["source_identity"], "version"),
        )
        with self.assertRaises(ValueError):
            candidate_identity(self.root, anchor["source_identity"], "9.9.9", {"dmg": artifact},
                               parent_anchor=None, candidate_generation=1)
        with self.assertRaises(ValueError):
            candidate_identity(self.root, {**anchor["source_identity"], "version": "8.8.8"}, "9.9.9",
                               {"dmg": artifact}, parent_anchor=anchor, candidate_generation=1)
        for artifacts in ({}, {"": artifact}):
            with self.assertRaises(ValueError):
                candidate_identity(self.root, anchor["source_identity"], "9.9.9", artifacts,
                                   parent_anchor=anchor, candidate_generation=1)
        with self.assertRaises(ValueError):
            candidate_identity(self.root, anchor["source_identity"], "8.8.8", {"dmg": artifact},
                               parent_anchor=anchor, candidate_generation=1)

    def test_validate_candidate_rejects_missing_anchor_child_and_candidate_schema_fields(self):
        anchor, candidate, candidate_path = self._create_candidate()
        for invalid in (
                {**candidate, "schema_version": 2},
                {key: value for key, value in candidate.items() if key != "artifacts"},
                {**candidate, "artifacts": {"dmg": {"path": "candidate.dmg"}}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                release_anchor.validate_candidate(self.root, invalid, self.anchor_path)
        with self.assertRaisesRegex(ValueError, "candidate child"):
            release_anchor.validate_candidate(self.root, {"candidate_identity": {}}, self.anchor_path)
        state = {"candidate_identity": {"candidate_path": str(candidate_path),
                                         "candidate_digest": "0" * 64},
                 "anchor_path": str(self.anchor_path)}
        with self.assertRaisesRegex(ValueError, "digest"):
            release_anchor.validate_candidate(self.root, state)
        self.assertEqual(release_anchor.validate_candidate(self.root, candidate, self.anchor_path), candidate)
        self.assertEqual(anchor["anchor_id"], candidate["parent_anchor_id"])

    def test_safe_file_primitives_reject_unsafe_paths_non_directories_and_non_strings(self):
        with self.assertRaises(OSError):
            release_anchor._open_directory_fd(Path("relative/path"))  # discipline-ok(R5): 直接测试安全文件原语的相对路径拒绝边界
        not_dir = self.root / "not-dir"
        not_dir.write_text("file", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            release_anchor._open_directory_fd(not_dir / "child", create=True)  # discipline-ok(R5): 直接测试安全文件原语的非目录拒绝边界
        with self.assertRaises(ValueError):
            release_anchor._path_relative_to_root(self.root.parent / "outside", self.root)  # discipline-ok(R5): 直接测试安全文件原语的越界路径拒绝边界
        with self.assertRaises(ValueError):
            release_anchor.write_atomic_text(self.root / "text", None)
        with self.assertRaises(ValueError):
            release_anchor.read_json(self.root / "missing.json")
        value_path = self.root / "value.json"
        value_path.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            release_anchor.read_json(value_path)

    def test_lock_owner_and_pid_probe_fail_closed_for_os_errors(self):
        with mock.patch.object(release_anchor.subprocess, "run", side_effect=OSError("ps unavailable")):
            self.assertIsNone(release_anchor._pid_identity(123))  # discipline-ok(R5): 直接测试锁 owner 的 PID 身份探针错误边界
        with mock.patch.object(release_anchor.os, "kill", side_effect=PermissionError):
            self.assertTrue(release_anchor._pid_is_alive(123))  # discipline-ok(R5): 直接测试锁 owner 的权限错误 fail-closed 语义
        with mock.patch.object(release_anchor.os, "kill", side_effect=OSError):
            self.assertTrue(release_anchor._pid_is_alive(123))  # discipline-ok(R5): 直接测试锁 owner 的系统错误 fail-closed 语义
        for owner in (
                {"anchor_id": "REL-0123456789ab", "pid": 1, "started_at": "now", "root": str(self.root)},
                {"anchor_id": "REL-0123456789ab", "pid": 1, "started_at": "now", "root": str(self.root), "owner_token": "bad"},
                {"anchor_id": "REL-other000000", "pid": 1, "started_at": "now", "root": str(self.root), "owner_token": "0" * 32},
        ):
            with self.subTest(owner=owner), self.assertRaisesRegex(RuntimeError, "session_busy"):
                release_anchor._validate_owner(owner, self.root, "REL-0123456789ab")  # discipline-ok(R5): 直接测试锁 owner 持有者校验边界

    def test_schema_and_root_guards_reject_non_object_and_symlink_inputs(self):
        link = self.root / "root-link"
        link.symlink_to(self.root, target_is_directory=True)
        regular = self.root / "not-a-root"
        regular.write_text("fixture", encoding="utf-8")
        for value in (None, [], "not-a-token", {"kind": "other"}):
            with self.subTest(token=value), self.assertRaises(ValueError):
                release_anchor._validate_artifact_token(value)  # discipline-ok(R5): 直接检验落盘 token schema 的拒绝边界
        for value in (link, regular):
            with self.subTest(root=value), self.assertRaises(ValueError):
                release_anchor._validate_root(value)  # discipline-ok(R5): 直接检验发布根目录的链接和普通文件拒绝边界
        for value, expected, label in (({"extra": True}, set(), "fixture"), ({}, {"required"}, "fixture")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                release_anchor._validate_keys(value, expected, label)  # discipline-ok(R5): 直接检验严格 JSON 字段集合的拒绝边界

    def test_atomic_creators_leave_no_new_target_when_stream_write_fails(self):
        create_target = self.root / "failed-create.json"
        replace_target = self.root / "failed-replace.json"
        for target, writer in ((create_target, release_anchor._create_no_replace),  # discipline-ok(R5): exercise both atomic creator variants
                               (replace_target, lambda path, value: release_anchor.write_atomic(path, value))):
            with self.subTest(target=target.name), \
                    mock.patch.object(release_anchor.os, "fdopen", return_value=_FailingStream("write")):
                with self.assertRaises(OSError):
                    writer(target, {"fixture": True})  # discipline-ok(R5): invoke atomic creator to verify failed writes leave no target
            self.assertFalse(target.exists())
            self.assertEqual(list(target.parent.glob("." + target.name + ".*")), [])

    def test_lock_file_and_owner_helpers_reject_unsafe_records_and_file_kinds(self):
        anchor_id = "REL-0123456789ab"
        valid = {
            "anchor_id": anchor_id,
            "pid": 123,
            "started_at": "start",
            "root": str(self.root),
            "owner_token": "0" * 32,
        }
        invalids = (
            [],
            {**valid, "extra": True},
            {key: value for key, value in valid.items() if key != "root"},
            {**valid, "root": str(self.root.parent)},
            {**valid, "started_at": ""},
        )
        for owner in invalids:
            with self.subTest(owner=owner), self.assertRaisesRegex(RuntimeError, "session_busy"):
                release_anchor._validate_owner(owner, self.root, anchor_id)  # discipline-ok(R5): 直接检验锁 owner 记录的完整 schema 约束
        lock_dir = self.root / "lock-helper"
        lock_dir.mkdir()
        descriptor = release_anchor._open_directory_fd(lock_dir)  # discipline-ok(R5): 打开真实临时锁目录来检验 lock-file 文件类型边界
        try:
            with mock.patch.object(release_anchor.os, "fstat", return_value=mock.Mock(st_mode=stat.S_IFDIR)):
                with self.assertRaisesRegex(RuntimeError, "regular"):
                    release_anchor._open_lock_file(descriptor, "lock")  # discipline-ok(R5): 直接检验锁文件不是普通文件时 fail-closed
        finally:
            os.close(descriptor)
        with mock.patch.object(release_anchor, "_required_open_flags", return_value=os.O_RDWR), \
                mock.patch.object(release_anchor.os, "open", side_effect=OSError("denied")):
            with self.assertRaisesRegex(RuntimeError, "cannot be opened"):
                release_anchor._open_lock_file(-1, "lock")  # discipline-ok(R5): 直接检验锁文件安全打开失败分支
        self.assertIsNone(release_anchor._pid_identity(0))  # discipline-ok(R5): 直接检验非法 PID 不可证明身份
        with mock.patch.object(release_anchor.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(release_anchor._pid_is_alive(123))  # discipline-ok(R5): 直接检验不存在 PID 可被安全回收
