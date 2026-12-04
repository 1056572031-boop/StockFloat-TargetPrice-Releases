# -*- coding: utf-8 -*-
"""Final in-process coverage for release safety boundaries.

These tests exercise real local filesystem state, temporary Git repositories, and
injected command/network seams.  They never invoke a release, network endpoint,
or installed app.  The prior change-coverage report is the RED evidence for this
existing implementation: it listed each exercised branch as uncovered before
this file was added.
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._base import SFCase
from tools import public_release
from tools import publish_update_release as publisher
from tools import release_readback
from tools import desktop_folder_sync
from tools import ota_protocol
from tools import quality_evidence
from tools import release_anchor
from tools import release_resume
from tools import release_session
from tools import release_state

ROOT = Path(__file__).resolve().parents[1]
VERSION = "9.9.9"  # discipline-ok(R1): isolated protocol fixture uses a fixed identity version
HEAD = "a" * 40


def _git_env():
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _init_git(root: Path, *, version: str = VERSION) -> None:
    env = _git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True, capture_output=True)
    (root / "fixture.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "sf_constants.py").write_text("APP_VERSION = %r\n" % version, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, env=env, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "fixture"], cwd=root, env=env, check=True, capture_output=True)


@contextlib.contextmanager
def _without_project_root():
    original = list(sys.path)
    sys.path[:] = [item for item in sys.path if Path(item or ".").resolve() != ROOT]
    try:
        yield
    finally:
        sys.path[:] = original


def _load_direct(name: str):
    """Load one script outside package context to cover its direct-CLI import seam."""
    path = ROOT / "tools" / (name + ".py")
    spec = importlib.util.spec_from_file_location("coverage_direct_" + name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with _without_project_root():
        spec.loader.exec_module(module)
    return module


class PublicAndPublisherCoverage(SFCase):
    def test_direct_cli_imports_repair_sys_path_for_release_tools(self):
        for name in ("quality_evidence", "release_anchor", "publish_update_release"):
            with self.subTest(name=name):
                self.assertIsNotNone(_load_direct(name))

    def test_snapshot_receipt_rejects_partial_identity_and_records_timeout_or_bad_return_code(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-public-") as directory:
            root = Path(directory) / "root"
            root.mkdir()
            _init_git(root)
            anchor_path = root / "anchor.json"
            release_anchor.create_anchor(root, anchor_path, VERSION, None)
            receipt = root / "receipt.json"
            with self.assertRaisesRegex(ValueError, "both"):
                public_release.regress_snapshot(root, work=root / "work", anchor_path=anchor_path)

            timeout = subprocess.TimeoutExpired(["fixture"], 1, output=b"partial-out", stderr=b"partial-err")
            with mock.patch.object(public_release, "export_source", side_effect=timeout):
                with self.assertRaises(subprocess.TimeoutExpired):
                    public_release.regress_snapshot(root, work=root / "work", anchor_path=anchor_path,
                                                    evidence_out=receipt)
            timeout_receipt = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(timeout_receipt["exit_code"], 124)
            log = Path(timeout_receipt["log_path"]).read_text(encoding="utf-8")
            self.assertIn("partial-out", log)
            self.assertIn("partial-err", log)

            class BadReturn(Exception):
                returncode = "not-an-exit-code"

            with mock.patch.object(public_release, "export_source", side_effect=BadReturn("broken")):
                with self.assertRaises(BadReturn):
                    public_release.regress_snapshot(root, work=root / "work", anchor_path=anchor_path,
                                                    evidence_out=receipt)
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["exit_code"], 1)

    def test_publisher_receipt_mode_runs_all_bound_steps_without_network(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-publish-") as directory:
            base = Path(directory)
            assets = base / "assets"
            assets.mkdir()
            archive = assets / "Skyrocket-9.9.9-macos.zip"
            archive.write_bytes(b"archive")
            manifest = assets / publisher.MANIFEST_PATH
            manifest_bytes = json.dumps({
                "version": VERSION, "release_sequence": 2,
                "published_at": "2026-11-28T00:00:01Z", "stage": "stable",
                "archive": {"sha256": "a" * 64, "size": len(archive.read_bytes())},
                "notes": "fixture",
            }).encode("utf-8")
            manifest.write_bytes(manifest_bytes)
            notes = base / "notes.txt"
            notes.write_text("fixture", encoding="utf-8")
            public_assets = base / "public-assets"
            public_assets.mkdir()
            store = SimpleNamespace(value={"inflight": None})
            asset = {"name": archive.name, "id": 1}
            live = {"version": "9.9.8", "release_sequence": 1,
                    "published_at": "2026-11-28T00:00:00Z", "stage": "stable"}

            def run_step(_store, _step, _target, _argv, _action, _bytes, operation, **_kwargs):
                return operation()

            argv = ["publish_update_release.py", "--assets", str(assets), "--notes", str(notes),
                    "--public-assets", str(public_assets), "--receipt-store", str(base / "receipt.json"),
                    "--release-state", str(base / "state.json")]
            ledger = {"releases": [{"version": VERSION, "sequence": 2, "status": "allocated"}]}
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(sys, "argv", argv))
                stack.enter_context(mock.patch.object(publisher, "resolve_timeouts", return_value=(1.0, 1.0)))
                stack.enter_context(mock.patch.object(publisher, "ota_receipt_store", return_value=store))
                stack.enter_context(mock.patch.object(publisher, "publication_snapshot", return_value=(archive.read_bytes(), manifest_bytes, VERSION)))
                stack.enter_context(mock.patch.object(publisher, "verify_manifest_signature"))
                stack.enter_context(mock.patch.object(publisher, "verify_candidate_sequence"))
                stack.enter_context(mock.patch.object(publisher, "public_asset_snapshot", return_value={archive.name: archive.read_bytes()}))
                stack.enter_context(mock.patch.object(publisher, "verify_public_release_assets"))
                stack.enter_context(mock.patch.object(publisher, "load_ledger", return_value=ledger))
                stack.enter_context(mock.patch.object(publisher, "github_token", return_value="offline"))
                stack.enter_context(mock.patch.object(publisher, "load_release", return_value={"id": 1, "assets": [asset]}))
                stack.enter_context(mock.patch.object(publisher, "live_manifest_snapshot", return_value=(live, "sha", b"old")))
                stack.enter_context(mock.patch.object(publisher, "run_ota_step", side_effect=run_step))
                stack.enter_context(mock.patch.object(publisher, "upload_archive", return_value=asset))
                stack.enter_context(mock.patch.object(publisher, "download_asset", return_value=archive.read_bytes()))
                stack.enter_context(mock.patch.object(publisher, "update_release_body", return_value={"id": 1}))
                stack.enter_context(mock.patch.object(publisher, "publish_manifest_pointer"))
                stack.enter_context(mock.patch.object(publisher, "publish_legacy_manifest"))
                stack.enter_context(mock.patch.object(publisher, "verify_live_manifest"))
                stack.enter_context(mock.patch.object(publisher, "mark_published"))
                publisher.main()

            store.value = {"inflight": "zip_upload_or_reuse"}
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(publisher, "resolve_timeouts", return_value=(1.0, 1.0)), \
                    mock.patch.object(publisher, "ota_receipt_store", return_value=store):
                with self.assertRaisesRegex(SystemExit, "inflight"):
                    publisher.main()
    def test_ota_receipt_store_validates_frozen_state_and_single_argument_errors(self):
        with self.assertRaisesRegex(SystemExit, "同时提供"):
            publisher.ota_receipt_store(Path("receipt"), None)
        frozen = {"anchor_id": "REL-0123456789ab", "anchor_digest": "a" * 64}
        candidate = {"schema_version": 1, "parent_anchor_id": "REL-0123456789ab",
                     "parent_anchor_digest": "a" * 64, "candidate_generation": 1,
                     "version": VERSION, "source_identity": {}, "artifacts": {}}
        with mock.patch.dict(sys.modules, {"release_state": SimpleNamespace(validate_frozen=lambda *_: frozen)}), \
                mock.patch.object(publisher.release_anchor, "validate_frozen_candidate", return_value=candidate), \
                mock.patch.object(publisher.release_anchor, "candidate_digest", return_value="b" * 64):
            store = publisher.ota_receipt_store(Path("receipt"), Path("state"))
        self.assertEqual(store.value["inflight"], None)


class ReleaseAnchorCoverage(SFCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix="sf-final-anchor-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        _init_git(self.root)
        self.anchor_path = self.root / "anchor.json"
        self.anchor = release_anchor.create_anchor(self.root, self.anchor_path, VERSION, None)
        self.artifact = self.root / "artifact.bin"
        self.artifact.write_bytes(b"artifact")
        self.child = release_anchor.create_candidate(
            self.root, self.root / "child.json", self.anchor, 1, {"dmg": Path("artifact.bin")},
            anchor_path=self.anchor_path,
        )

    def test_anchor_schema_path_and_candidate_rejections_cover_fail_closed_edges(self):
        bad_anchor = {"schema_version": 1}
        with self.assertRaises(ValueError):
            release_anchor._validate_anchor(bad_anchor)  # discipline-ok(R5): probe anchor schema fail-closed boundary
        for mutation in (
                {"version": "bad"},
                {"source_identity": {**self.anchor["source_identity"], "version": "8.8.8"}},
        ):
            broken = dict(self.anchor)
            broken.update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                release_anchor._validate_anchor(broken)  # discipline-ok(R5): probe immutable anchor protocol rejection
        for candidate in (None, {"schema_version": 1}, {**self.child, "parent_anchor_id": "bad"},
                          {**self.child, "parent_anchor_digest": "bad"},
                          {**self.child, "candidate_generation": 0},
                          {**self.child, "version": "8.8.8"},
                          {**self.child, "artifacts": {}},
                          {**self.child, "artifacts": {"": self.child["artifacts"]["dmg"]}},
                          {**self.child, "artifacts": {"dmg": []}},
                          {**self.child, "artifacts": {"dmg": {"path": 1, "token": {}}}},
                          {**self.child, "artifacts": {"dmg": {"path": "artifact.bin", "token": []}}}):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                release_anchor._validate_candidate(candidate)  # discipline-ok(R5): probe candidate persistence schema boundary

        missing = self.root / "missing.bin"
        with self.assertRaises(ValueError):
            release_anchor._relative_artifact(self.root, missing.relative_to(self.root))  # discipline-ok(R5): reject missing candidate artifact
        with self.assertRaises(ValueError):
            release_anchor._relative_artifact(self.root, Path("../escape"))  # discipline-ok(R5): reject candidate escape path
        with self.assertRaises(ValueError):
            release_anchor._validate_candidate_for_root(  # discipline-ok(R5): state-form candidate requires persisted anchor path
                self.root, {"candidate_identity": {"candidate_path": str(self.root / "child.json"),
                                                    "candidate_digest": release_anchor.candidate_digest(self.child)}},
                None, require_current_source=False)
        with self.assertRaises(ValueError):
            release_anchor._validate_candidate_for_root(  # discipline-ok(R5): raw candidate needs an anchor path
                self.root, self.child, None, require_current_source=False)

    def test_anchor_file_primitives_and_candidate_binding_fail_closed(self):
        nested = self.root / "new" / "nested"
        descriptor = release_anchor._open_directory_fd(nested, create=True)  # discipline-ok(R5): exercise descriptor-relative parent creation
        os.close(descriptor)
        self.assertTrue(nested.is_dir())
        relative_directory_fd, relative_path = release_anchor._path_relative_to_root(  # discipline-ok(R5): relative evidence paths resolve under the bound root
            Path("relative.json"), self.root)
        os.close(relative_directory_fd)
        self.assertEqual(relative_path, "relative.json")
        non_directory = self.root / "plain-file"
        non_directory.write_text("x", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            release_anchor._read_bytes(non_directory / "child", root=self.root)  # discipline-ok(R5): reject non-directory intermediate component
        with self.assertRaises(ValueError):
            release_anchor.read_json(self.root / "missing.json", root=self.root)  # discipline-ok(R5): corrupt/missing JSON is fail-closed
        with self.assertRaises(OSError):
            release_anchor._create_no_replace(self.root / ".", {"x": 1})  # discipline-ok(R5): reject unsafe evidence filename
        with self.assertRaises(OSError):
            release_anchor._write_atomic_bytes(self.root / ".", b"x")  # discipline-ok(R5): reject unsafe atomic target

        wrong_parent = dict(self.child)
        wrong_parent["parent_anchor_id"] = "REL-abcdefabcdef"
        with self.assertRaises(ValueError):
            release_anchor.validate_candidate(self.root, wrong_parent, self.anchor_path)
        state = {"candidate_identity": {"candidate_path": str(self.root / "child.json"),
                                         "candidate_digest": release_anchor.candidate_digest(self.child)},
                 "anchor_path": str(self.anchor_path)}
        with self.assertRaises(ValueError):
            release_anchor._validate_candidate_bound(self.root, self.child, self.anchor_path,  # discipline-ok(R5): exercise candidate role validator
                                                      require_roles=True, require_current_source=False)  # discipline-ok(R5): exact release role set is mandatory
        self.artifact.write_bytes(b"drifted")
        with self.assertRaises(ValueError):
            release_anchor.validate_frozen_candidate(self.root, state)  # discipline-ok(R5): artifact token drift is rejected after source advances

    def test_lock_owner_edges_preserve_fail_closed_semantics(self):
        self.assertIsNone(release_anchor._pid_identity(0))  # discipline-ok(R5): invalid PID has no trustworthy owner identity
        self.assertTrue(release_anchor._pid_is_alive(0))  # discipline-ok(R5): invalid PID fails closed as live
        owner = {"anchor_id": "REL-0123456789ab", "pid": 1, "started_at": "now",
                 "root": str(self.root), "owner_token": "0" * 32, "extra": True}
        with self.assertRaisesRegex(RuntimeError, "session_busy"):
            release_anchor._validate_owner(owner, self.root, "REL-0123456789ab")  # discipline-ok(R5): reject owner fields not in the lock protocol
        path = self.root / ".release-session-locks" / "REL-0123456789ab.lock"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"anchor_id": "REL-0123456789ab", "pid": 987654321,
                                    "started_at": "old", "root": str(self.root), "owner_token": "0" * 32}),
                        encoding="utf-8")
        with mock.patch.object(release_anchor, "_pid_identity", side_effect=lambda pid: "self" if pid == os.getpid() else "old"), \
                mock.patch.object(release_anchor, "_pid_is_alive", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "still running"):
                with release_anchor.acquire_session_lock(self.root, "REL-0123456789ab"):
                    pass
    def test_anchor_atomic_io_and_lock_helpers_cover_success_and_error_paths(self):
        text = self.root / "atomic.txt"
        release_anchor.write_atomic_text(text, "one")
        self.assertEqual(release_anchor._read_bytes(text), b"one")  # discipline-ok(R5): exercise safe descriptor-relative read
        release_anchor._write_atomic_bytes(text, b"two")  # discipline-ok(R5): exercise atomic file replacement
        self.assertEqual(text.read_bytes(), b"two")
        lock = release_anchor.open_lock_descriptor(self.root / "locks" / "one.lock")
        lock.close()
        with mock.patch.object(release_anchor, "_open_directory_fd", side_effect=OSError("no dir")):
            with self.assertRaises(OSError):
                release_anchor.open_lock_descriptor(self.root / "bad.lock")
        with mock.patch.object(release_anchor, "_required_open_flags", return_value=os.O_RDONLY), \
                mock.patch.object(release_anchor.os, "open", side_effect=OSError("blocked")):
            with self.assertRaisesRegex(RuntimeError, "session_busy"):
                release_anchor._open_lock_file(1, "lock")  # discipline-ok(R5): safe lock open failure is fail-closed
        with mock.patch.object(release_anchor.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(release_anchor._pid_is_alive(123))  # discipline-ok(R5): dead owner can be reclaimed


class ReleaseSessionCoverage(SFCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix="sf-final-session-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        _init_git(self.root)
        self.path = self.root / "build" / "session.json"

    def test_session_path_schema_helper_and_cli_edges(self):
        direct = _load_direct("release_session")  # discipline-ok(R5): direct CLI import seam is the behavior under test
        self.assertIsNotNone(direct)
        session = release_session.create_session(self.root, self.path, VERSION)
        self.assertEqual(release_session._session_path(self.root, Path("build/session.json")), self.path)  # discipline-ok(R5): inspect root-bound session path resolver
        with self.assertRaises(ValueError):
            release_session.validate_session(self.root, {"schema_version": 2})
        bad = dict(session, artifacts=[])
        with self.assertRaises(ValueError):
            release_session.validate_session(self.root, bad)
        for role in ("", "  "):
            with self.subTest(role=role), self.assertRaises(ValueError):
                release_session.bind_artifact(session, role, self.root / "missing", self.root)
        with mock.patch.object(release_session, "helper_process_snapshot", return_value={"started_at": "same", "command": "release_session.py hold-lock"}):
            self.assertFalse(release_session.stop_owned_helper(1, "same", self.root, self.path))
        with mock.patch.object(release_session, "helper_process_snapshot", return_value={"started_at": "same", "command": "release_session.py hold-lock --root %s --state %s" % (self.root, self.path)}), \
                mock.patch.object(release_session.os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(release_session.stop_owned_helper(1, "same", self.root, self.path))
        with mock.patch.dict(sys.modules, {"release_state": SimpleNamespace(validate=lambda *_: {"anchor_id": "REL-0123456789ab"})}), \
                mock.patch.object(release_session.release_anchor, "acquire_session_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(release_session.signal, "pause"):
            self.assertEqual(release_session.hold_lock(self.root, self.path), 0)
        with mock.patch("argparse.ArgumentParser.parse_args", return_value=SimpleNamespace(command="unexpected")):
            with self.assertRaisesRegex(ValueError, "unknown"):
                release_session.main([])
    def test_session_validation_success_snapshot_and_script_entry(self):
        session = release_session.create_session(self.root, self.path, VERSION)
        artifact = self.root / "candidate.bin"
        artifact.write_bytes(b"candidate")
        bound = release_session.bind_artifact(session, "zip", artifact, self.root)
        self.assertEqual(release_session.validate_session(self.root, bound, version=VERSION), bound)
        good = [SimpleNamespace(returncode=0, stdout="started"), SimpleNamespace(returncode=0, stdout="command")]
        with mock.patch.object(release_session.subprocess, "run", side_effect=good):
            self.assertEqual(release_session.helper_process_snapshot(123),
                             {"started_at": "started", "command": "command"})
        argv = ["release_session.py", "stop-helper", "--pid", "1", "--started-at", "no",
                "--root", str(self.root), "--state", str(self.path)]
        with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as stopped:
            runpy.run_path(str(ROOT / "tools" / "release_session.py"), run_name="__main__")
        self.assertEqual(stopped.exception.code, 1)


class ReleaseResumeCoverage(SFCase):
    def test_legacy_binding_identity_and_inflight_refusals(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-resume-") as directory:
            root = Path(directory)
            state_path = root / "state.json"
            state = {"version": VERSION, "source": {"head": HEAD}, "observations": {}}
            with self.assertRaisesRegex(ValueError, "质量绑定"):
                release_resume.binding_context(root, state_path, state)
            quality = root / "q"
            manifest = root / "q.manifest.json"
            quality.write_text("quality", encoding="utf-8")
            manifest.write_text("manifest", encoding="utf-8")
            observations = {"publish_quality": release_state.reference(quality),
                            "publish_manifest": release_state.reference(manifest)}
            self.assertEqual(release_resume.binding_context(
                root, state_path,
                {"version": VERSION, "source": {"head": HEAD}, "observations": observations,
                 "history": [{"to": release_resume.PENDING_STAGE, "at": "2026-11-28T00:00:00+00:00"}]},
            )["anchor_id"], "legacy-runner")
            marker = root / "rest-step.inflight"
            marker.write_text("not-json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "inflight"):
                release_resume._assert_no_inflight(root, "step")  # discipline-ok(R5): reject corrupt inflight before reuse
            marker.write_text(json.dumps({"step": "other"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "身份"):
                release_resume._assert_no_inflight(root, "step")  # discipline-ok(R5): reject mismatched inflight owner
            self.assertTrue(release_resume.owner_is_alive({"pid": "bad"}))


class ReleaseStateCoverage(SFCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix="sf-final-state-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        _init_git(self.root)
        for name in release_state.DOCS:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.root, env=_git_env(), check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "docs"], cwd=self.root, env=_git_env(), check=True, capture_output=True)
        self.path = self.root / "build" / "state.json"
        self.state = release_state.init_state(self.root, self.path, VERSION)

    def test_bound_path_reference_and_transition_edges_reject_before_writing(self):
        with self.assertRaises(ValueError):
            release_state._bound_path(self.root, self.root.parent / "outside", "state")  # discipline-ok(R5): reject release-state path outside root
        with self.assertRaises(ValueError):
            release_state.reference(self.root / "missing", self.root)
        with self.assertRaises(ValueError):
            release_state._load_anchor_for_state({"anchor_path": ""}, self.path, self.root)  # discipline-ok(R5): active state requires anchor path
        with self.assertRaises(ValueError):
            release_state._cas_transition(self.root, self.path, "source_open", 0, "complete")  # discipline-ok(R5): reject stage skip
        with self.assertRaises(ValueError):
            release_state._cas_transition(self.root, self.path, "source_open", None, historical=False)  # discipline-ok(R5): active transitions require CAS generation
        with self.assertRaises(ValueError):
            release_state.advance(self.root, self.path, "source_open", True, "source_qualified")
        state = release_state.validate(self.root, self.path, "source_open")
        self.assertEqual(state["generation"], 0)
        with self.assertRaises(ValueError):
            release_state._public_snapshot_receipt(self.root, state, self.path, None)  # discipline-ok(R5): missing snapshot receipt blocks qualification
        with self.assertRaises(ValueError):
            release_state._candidate_transaction_paths(self.path, "") if False else release_state._load_pending(self.root, self.path, "")  # discipline-ok(R5): reject empty candidate transaction identifier

    def test_state_cli_exposes_frozen_and_ota_argument_boundaries(self):
        for argv in (
                ["validate-frozen", "--root", str(self.root), "--state", str(self.path)],
                ["ota-preflight", "--root", str(self.root), "--state", str(self.path),
                 "--manifest", str(self.root / "m"), "--zip", str(self.root / "z")],
        ):
            with self.subTest(argv=argv), contextlib.redirect_stderr(__import__("io").StringIO()):
                self.assertEqual(release_state.main(argv), 1)


class AdditionalCoverageBoundaries(SFCase):
    """Behavioral probes for remaining fail-closed release seams."""

    def test_publisher_without_receipt_arguments_keeps_legacy_mode(self):
        self.assertIsNone(publisher.ota_receipt_store(None, None))

    def test_bind_artifact_rejects_corrupt_index_before_resolving_path(self):
        with tempfile.TemporaryDirectory(prefix="sf-session-index-") as directory:
            root = Path(directory)
            for index in (None, [], "invalid"):
                with self.subTest(index=index), self.assertRaisesRegex(ValueError, "产物索引"):
                    release_session.bind_artifact(
                        {"artifacts": index}, "zip", root / "missing.zip", root)


    def test_resume_frozen_identity_checks_each_binding_after_schema_acceptance(self):
        with tempfile.TemporaryDirectory(prefix="sf-resume-identity-") as directory:
            root = Path(directory)
            path = root / "state.json"
            anchor = {"anchor_id": "REL-0123456789ab", "source_identity": {"version": VERSION}}
            candidate = {"candidate_generation": 1}
            state = {"stage": release_resume.PENDING_STAGE,
                     "anchor_id": anchor["anchor_id"], "anchor_digest": "a" * 64,
                     "anchor_path": "anchor.json",
                     "candidate_identity": {"candidate_digest": "b" * 64},
                     "source": {"head": HEAD}}
            with mock.patch.object(release_resume.release_anchor, "load_anchor", return_value=anchor), \
                    mock.patch.object(release_resume.release_anchor, "anchor_digest", return_value="a" * 64), \
                    mock.patch.object(release_resume.release_anchor, "validate_frozen_candidate", return_value=candidate), \
                    mock.patch.object(release_resume.release_anchor, "candidate_digest", return_value="b" * 64):
                self.assertEqual(release_resume.resume_identity(root, path, state)["frozen_commit"], HEAD)
                for key, replacement, message in (
                        ("anchor_digest", "c" * 64, "anchor"),
                        ("candidate_identity", {"candidate_digest": "c" * 64}, "candidate"),
                        ("source", {}, "commit")):
                    broken = dict(state, **{key: replacement})
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                        release_resume.resume_identity(root, path, broken)
                with self.assertRaisesRegex(ValueError, "candidate identity"):
                    release_resume.validate_ota_resume_binding(root, dict(state, candidate_identity=None), root)
                store = release_resume.validate_ota_resume_binding(root, state, root)
                self.assertIsNone(store.value.get("inflight"))
                store.value["inflight"] = "zip_readback"
                with mock.patch.object(release_resume.ota_protocol, "OtaReceiptStore", return_value=store):
                    with self.assertRaisesRegex(ValueError, "inflight"):
                        release_resume.validate_ota_resume_binding(root, state, root)
            release_resume._assert_no_inflight(root, "absent")  # discipline-ok(R5): verify missing inflight marker permits execution
            marker = root / ("rest-%s.inflight" % release_resume.PUBLISH_STEP)
            marker.write_text(json.dumps({"step": release_resume.PUBLISH_STEP, "pid": 123}), encoding="utf-8")
            with mock.patch.object(release_resume, "owner_is_alive", return_value=False):
                with self.assertRaisesRegex(ValueError, "reconciliation"):
                    release_resume._assert_no_inflight(root, release_resume.PUBLISH_STEP)  # discipline-ok(R5): dead publisher must be reconciled first
            self.assertTrue(release_resume.owner_is_alive({"pid": os.getpid()}))

    def test_anchor_descriptors_reject_nonregular_and_missing_directory_inputs(self):
        with tempfile.TemporaryDirectory(prefix="sf-descriptor-edges-") as directory:
            root = Path(directory).resolve()
            with self.assertRaises(FileNotFoundError):
                release_anchor._open_directory_fd(root / "absent")  # discipline-ok(R5): missing parent must not be silently created by read access
            real_open = os.open
            real_mkdir = os.mkdir
            attempts = []

            def racing_open(path, flags, *args, **kwargs):
                if path == "raced" and not attempts:
                    attempts.append(path)
                    raise FileNotFoundError("parent created concurrently")
                return real_open(path, flags, *args, **kwargs)

            def racing_mkdir(path, mode=0o777, **kwargs):
                real_mkdir(path, mode, **kwargs)
                raise FileExistsError("other writer already created parent")

            flags = release_anchor._required_open_flags()  # discipline-ok(R5): retain actual platform capability check before injecting the race
            with mock.patch.object(release_anchor.os, "open", side_effect=racing_open), \
                    mock.patch.object(release_anchor.os, "mkdir", side_effect=racing_mkdir), \
                    mock.patch.object(release_anchor, "_required_open_flags", return_value=flags):
                descriptor = release_anchor._open_directory_fd(root / "raced", create=True)  # discipline-ok(R5): directory creation races must reopen safely
            os.close(descriptor)
            self.assertTrue((root / "raced").is_dir())
            regular = root / "regular"
            regular.write_bytes(b"data")
            with mock.patch.object(release_anchor.stat, "S_ISREG", return_value=False):
                with self.assertRaisesRegex(OSError, "not regular"):
                    release_anchor._read_bytes(regular)  # discipline-ok(R5): descriptor type check must reject nonregular content
                with self.assertRaisesRegex(RuntimeError, "must be regular"):
                    release_anchor.open_lock_descriptor(root / "bad.lock")
            for operation in (release_anchor._create_no_replace, release_anchor._write_atomic_bytes):  # discipline-ok(R5): both private atomic writers reject unsafe leaf names
                with self.subTest(operation=operation.__name__), self.assertRaisesRegex(OSError, "unsafe file path"):
                    operation(Path("/"), {} if operation is release_anchor._create_no_replace else b"x")  # discipline-ok(R5): unsafe root leaf cannot be an evidence file
            with mock.patch.object(release_anchor.os, "kill", return_value=None):
                self.assertTrue(release_anchor._pid_is_alive(os.getpid()))  # discipline-ok(R5): live owner must remain protected

    def test_state_validation_rejects_independent_candidate_and_anchor_drift(self):
        with tempfile.TemporaryDirectory(prefix="sf-state-binding-") as directory:
            root = Path(directory).resolve()
            path = root / "state.json"
            snapshot = {"head": HEAD, "gate_fingerprint": "fixture-fingerprint", "gate_input_count": 0}
            source = {"version": VERSION, "head": HEAD, "fingerprint": "fixture-fingerprint", "files": []}
            anchor = {"anchor_id": "REL-0123456789ab", "version": VERSION, "source_identity": source}
            candidate = {"candidate_generation": 1, "artifacts": {}}
            state = {"version": VERSION, "stage": "candidate_ready", "generation": 2,
                     "source": snapshot, "anchor_id": anchor["anchor_id"],
                     "candidate_identity": {"candidate_generation": 1, "artifacts": {},
                                            "candidate_digest": "b" * 64}, "artifacts": {}, "observations": {}}
            with contextlib.ExitStack() as stack:
                loaded = stack.enter_context(mock.patch.object(release_state, "_load_state", return_value=state))
                anchor_loader = stack.enter_context(mock.patch.object(release_state, "_load_anchor_for_state", return_value=anchor))
                stack.enter_context(mock.patch.object(release_state, "source_snapshot", return_value=snapshot))
                identity = stack.enter_context(mock.patch.object(release_state.release_anchor, "source_identity", return_value=source))
                stack.enter_context(mock.patch.object(release_state.release_anchor, "validate_candidate", return_value=candidate))
                stack.enter_context(mock.patch.object(release_state.release_anchor, "validate_frozen_candidate", return_value=candidate))
                stack.enter_context(mock.patch.object(release_state.release_anchor, "candidate_digest", return_value="b" * 64))
                self.assertEqual(release_state.validate(root, path), state)
                for modified_anchor, modified_source, modified_identity, message in (
                        (dict(anchor, source_identity={"version": "other"}), source, state["candidate_identity"], "版本"),
                        (anchor, {"version": VERSION, "drift": True}, state["candidate_identity"], "源码身份"),
                        (anchor, source, dict(state["candidate_identity"], candidate_generation=3), "generation"),
                        (anchor, source, dict(state["candidate_identity"], artifacts={"extra": {}}), "artifacts")):
                    anchor_loader.return_value = modified_anchor
                    identity.return_value = modified_source
                    loaded.return_value = dict(state, candidate_identity=modified_identity)
                    with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                        release_state.validate(root, path)
                identity.return_value = source
                anchor_loader.return_value = anchor
                for replacement, message in (
                        ({"candidate_identity": None}, "identity"),
                        ({"candidate_identity": dict(state["candidate_identity"], candidate_digest="wrong")}, "摘要"),
                        ({"artifacts": {"extra": {}}}, "产物"),
                        ({"anchor_id": "different"}, "anchor")):
                    loaded.return_value = dict(state, **replacement)
                    with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, message):
                        release_state.validate_frozen(root, path)
            self.assertEqual(release_state._bound_path(root, Path("relative.json"), "test"), root / "relative.json")  # discipline-ok(R5): relative state paths must bind to the release root

    def test_ota_preflight_compares_actual_archive_bytes_after_identity_checks(self):
        with tempfile.TemporaryDirectory(prefix="sf-ota-bytes-") as directory:
            root = Path(directory).resolve()
            archive = root / "archive.zip"
            archive.write_bytes(b"real archive bytes")
            manifest = root / "manifest.json"
            payload = {"version": VERSION, "archive": {
                "sha256": quality_evidence.sha256_file(archive), "size": archive.stat().st_size}}
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            state = {"version": VERSION, "anchor_id": "REL-0123456789ab",
                     "candidate_identity": {"candidate_digest": "b" * 64}}
            candidate = {"artifacts": {"zip": {"path": archive.name},
                                       "ota_manifest": {"path": manifest.name}}}
            with mock.patch.object(release_state, "validate_frozen", return_value=state), \
                    mock.patch.object(release_state.release_anchor, "validate_frozen_candidate", return_value=candidate):
                self.assertTrue(release_state.ota_preflight(root, root / "state.json", manifest, archive)["unknown_remote"])
                for value in (None, {}, dict(payload["archive"], size=1)):
                    manifest.write_text(json.dumps(dict(payload, archive=value)), encoding="utf-8")
                    with self.subTest(value=value), self.assertRaisesRegex(ValueError, "原始字节"):
                        release_state.ota_preflight(root, root / "state.json", manifest, archive)
            with mock.patch.object(release_state.release_anchor, "open_lock_descriptor", side_effect=OSError("denied")):
                with self.assertRaisesRegex(RuntimeError, "cannot be opened safely"):
                    release_state._state_lock(root / "state.json")  # discipline-ok(R5): state lock access failure must remain explicit

    def test_state_relative_anchor_initialization_and_cas_boundaries(self):
        with tempfile.TemporaryDirectory(prefix="sf-state-cas-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            for name in release_state.DOCS:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("fixture", encoding="utf-8")
            path = root / "state.json"
            state = release_state.init_state(root, path, VERSION)
            relative = dict(state, anchor_path="release-anchor.json")
            anchor = release_state._load_anchor_for_state(relative, path, root)  # discipline-ok(R5): relative anchor lookup must bind to state directory
            self.assertEqual(anchor["anchor_id"], state["anchor_id"])
            with self.assertRaisesRegex(ValueError, "会话身份"):
                release_state.init_state(root, root / "different-state.json", "8.8.8", root / "release-anchor.json")
            with mock.patch.object(release_state.release_anchor, "_create_no_replace", side_effect=FileExistsError("raced")):
                with self.assertRaisesRegex(ValueError, "并发初始化"):
                    release_state.init_state(root, root / "raced-state.json", VERSION, root / "release-anchor.json")
            with self.assertRaisesRegex(ValueError, "generation 不匹配"):
                release_state._cas_transition(root, path, "source_open", 99)  # discipline-ok(R5): stale writer cannot advance state
            legacy = root / "legacy.json"
            legacy.write_text(json.dumps({"schema_version": 1, "stage": "released_pending_acceptance",
                                          "artifacts": {}, "observations": {}, "history": []}), encoding="utf-8")
            self.assertEqual(release_state._legacy_state(legacy, "released_pending_acceptance")["stage"], "released_pending_acceptance")  # discipline-ok(R5): legacy read must retain historical compatibility
            value = release_state._cas_transition(root, legacy, "released_pending_acceptance", None, "complete", historical=True)  # discipline-ok(R5): historical CAS only advances explicitly legacy state
            self.assertEqual(value["stage"], "complete")

    def test_prepare_entry_points_keep_creation_and_stage_guards(self):
        with tempfile.TemporaryDirectory(prefix="sf-prepare-entry-") as directory:
            root = Path(directory)
            path = root / "absent.json"
            expected = {"created": True}
            with mock.patch.object(release_state, "init_state", return_value=expected) as init:
                self.assertEqual(release_state.prepare_open(root, path, VERSION), expected)
                with mock.patch.object(release_state, "qualify_source", return_value=expected):
                    self.assertEqual(release_state.prepare_source(root, path, VERSION), expected)
                self.assertEqual(init.call_count, 2)
            path.write_text("{}", encoding="utf-8")
            with mock.patch.object(release_state, "validate", return_value={"stage": "source_open", "version": VERSION}):
                with self.assertRaisesRegex(ValueError, "版本"):
                    release_state.prepare_open(root, path, "8.8.8")
            with mock.patch.object(release_state, "validate", return_value={"stage": "complete", "version": VERSION}):
                with self.assertRaisesRegex(ValueError, "候选重试"):
                    release_state.prepare_source(root, path, VERSION)

    def test_candidate_loader_and_artifact_role_type_reject_real_directory_zip(self):
        with tempfile.TemporaryDirectory(prefix="sf-role-kind-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            anchor_path = root / "anchor.json"
            anchor = release_anchor.create_anchor(root, anchor_path, VERSION, None)
            artifact = root / "artifact"
            artifact.mkdir()
            child_path = root / "child.json"
            child = release_anchor.create_candidate(root, child_path, anchor, 1,
                                                    {"zip": Path("artifact")}, anchor_path=anchor_path)
            self.assertEqual(release_anchor.load_candidate(child_path, root, anchor_path), child)
            full = release_anchor.candidate_identity(root, anchor["source_identity"], VERSION,
                {role: Path("artifact") for role in ("app", "dmg", "zip", "ota_manifest")},
                parent_anchor=anchor, candidate_generation=1)
            with self.assertRaisesRegex(ValueError, "kind invalid"):
                release_anchor._validate_candidate_bound(root, full, anchor_path, require_roles=True, require_current_source=False)  # discipline-ok(R5): real directory cannot be assigned a file-only release role
            other = copy.deepcopy(anchor)
            other["anchor_id"] = "REL-aaaaaaaaaaaa"
            with self.assertRaisesRegex(ValueError, "persisted anchor"):
                release_anchor.create_candidate(root, root / "wrong.json", other, 1,
                                               {"zip": Path("artifact")}, anchor_path=anchor_path)

    def test_pending_transaction_checks_metadata_before_candidate_consumption(self):
        with tempfile.TemporaryDirectory(prefix="sf-pending-metadata-") as directory:
            root = Path(directory)
            state_path = root / "state.json"
            pending_path = root / "candidate-id.pending.json"
            child_path = root / "candidate-id.json"
            pending_path.write_text("{}", encoding="utf-8")
            state = {"anchor_id": "REL-0123456789ab", "generation": 1, "version": VERSION}
            pending = {"transaction_id": "id", "anchor_id": state["anchor_id"],
                       "generation": 1, "version": VERSION, "status": "candidate_pending", "candidate": {}}
            with mock.patch.object(release_state, "_candidate_transaction_paths", return_value=(pending_path, child_path)), \
                    mock.patch.object(release_state, "validate", return_value=state), \
                    mock.patch.object(release_state.release_anchor, "read_json") as reader:
                for key, value, message in (("anchor_id", "other", "anchor"),
                                             ("version", "other", "version"),
                                             ("candidate", None, "payload")):
                    reader.return_value = dict(pending, **{key: value})
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                        release_state._load_pending(root, state_path, "id")  # discipline-ok(R5): pending metadata must fail before constructing candidate artifacts
            with mock.patch.object(release_state, "validate", return_value={"stage": "source_qualified"}):
                pending_path.unlink()
                self.assertEqual(release_state.recover_candidate_transaction(root, state_path)["stage"], "source_qualified")
                pending_path.write_text(json.dumps({"transaction_id": 123}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "id invalid"):
                    release_state.recover_candidate_transaction(root, state_path)
                second = root / "candidate-other.pending.json"
                second.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "multiple"):
                    release_state.recover_candidate_transaction(root, state_path)
                second.unlink()
            with mock.patch.object(release_state, "validate", return_value={"stage": "candidate_ready", "candidate_identity": {"transaction_id": "other"}}):
                pending_path.write_text(json.dumps({"transaction_id": "id"}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "transaction mismatch"):
                    release_state.recover_candidate_transaction(root, state_path)

    def test_resume_loads_frozen_pending_when_head_moves_and_binds_identity(self):
        with tempfile.TemporaryDirectory(prefix="sf-resume-head-") as directory:
            root = Path(directory)
            path = root / "state.json"
            state = {"stage": release_resume.PENDING_STAGE, "version": VERSION,
                     "anchor_id": "REL-0123456789ab", "candidate_identity": {},
                     "source": {"head": HEAD}, "observations": {}}
            path.write_text(json.dumps(state), encoding="utf-8")
            with mock.patch.object(release_resume, "app_version", return_value=VERSION), \
                    mock.patch.object(release_resume, "git_output", return_value="c" * 40), \
                    mock.patch.object(release_resume, "resume_identity", return_value={"frozen_commit": HEAD}) as identity:
                self.assertEqual(release_resume.load_state(path, root, [release_resume.PENDING_STAGE], require_snapshot=True), state)
                identity.assert_called_once_with(root, path, state)
                with self.assertRaisesRegex(ValueError, "质量绑定"):
                    release_resume.binding_context(root, path, state)
                self.assertEqual(identity.call_count, 2)

    def test_legacy_report_records_invalid_historical_evidence_and_cli_prepare_open(self):
        with tempfile.TemporaryDirectory(prefix="sf-report-legacy-") as directory:
            root = Path(directory)
            path = root / "state.json"
            state = {"schema_version": 1, "stage": "source_open", "version": VERSION,
                     "artifacts": {}, "observations": {}, "history": [], "source": {}}
            path.write_text(json.dumps(state), encoding="utf-8")
            with mock.patch.object(release_state, "validate_historical", side_effect=ValueError("historical binding changed")):
                report = release_state.report(root, path)
                self.assertIn("historical binding changed", report["blockers"])
            with mock.patch.object(release_state, "prepare_open", return_value=state) as prepare, \
                    contextlib.redirect_stdout(__import__("io").StringIO()):
                self.assertEqual(release_state.main(["prepare-open", "--root", str(root),
                                                    "--state", str(path), "--version", VERSION]), 0)
                prepare.assert_called_once()

    def test_anchor_resolve_race_and_already_removed_failed_write(self):
        with tempfile.TemporaryDirectory(prefix="sf-anchor-races-") as directory:
            root = Path(directory).resolve()
            target = root / "artifact"
            target.write_bytes(b"data")
            original_resolve = Path.resolve

            def escaped_resolution(path, *args, **kwargs):
                if path == target:
                    return root.parent / "escaped-artifact"
                return original_resolve(path, *args, **kwargs)

            with mock.patch.object(Path, "resolve", new=escaped_resolution):
                with self.assertRaisesRegex(ValueError, "realpath escapes"):
                    release_anchor._relative_artifact(root, Path("artifact"))  # discipline-ok(R5): resolve-time replacement must not escape the bound root
            failed = root / "failed.json"
            original_fdopen = os.fdopen

            def failing_stream(fd, *args, **kwargs):
                stream = original_fdopen(fd, *args, **kwargs)
                failed.unlink()
                stream.close()
                raise OSError("write setup failed after removal")

            with mock.patch.object(release_anchor.os, "fdopen", side_effect=failing_stream):
                with self.assertRaisesRegex(OSError, "write setup failed"):
                    release_anchor._create_no_replace(failed, {"fixture": True})  # discipline-ok(R5): failed creator cleanup tolerates concurrent target removal
            self.assertFalse(failed.exists())

    def test_candidate_locked_update_rejects_generation_change(self):
        with tempfile.TemporaryDirectory(prefix="sf-candidate-cas-") as directory:
            root = Path(directory)
            state = {"anchor_id": "REL-0123456789ab", "generation": 1, "anchor_path": "anchor"}
            candidate = {"artifacts": {}, "candidate_generation": 2}
            pending = {"candidate": candidate, "transaction_id": "id",
                       "anchor_id": state["anchor_id"], "generation": 1}

            def raced_cas(_root, _path, _stage, _generation, _next, update):
                update(dict(state, generation=2))

            with mock.patch.object(release_state, "validate", return_value=state), \
                    mock.patch.object(release_state.release_anchor, "validate_candidate", return_value=candidate), \
                    mock.patch.object(release_state.release_anchor, "candidate_digest", return_value="b" * 64), \
                    mock.patch.object(release_state, "_cas_transition", side_effect=raced_cas):
                with self.assertRaisesRegex(ValueError, "generation mismatch"):
                    release_state._commit_candidate_state(root, root / "state", pending, root / "pending", root / "child")  # discipline-ok(R5): locked candidate update must reject a concurrent generation advance

    def test_resume_apply_cli_validates_receipt_before_executing_steps(self):
        with tempfile.TemporaryDirectory(prefix="sf-resume-cli-") as directory:
            root = Path(directory)
            record = root / "quality.json"
            record.write_text("{}", encoding="utf-8")
            manifest = record.with_suffix(".manifest.json")
            manifest.write_text("{}", encoding="utf-8")
            state = {"stage": release_resume.PENDING_STAGE, "version": VERSION,
                     "anchor_id": "REL-0123456789ab", "anchor_path": "anchor.json",
                     "candidate_identity": {"candidate_path": "child.json"},
                     "observations": {"publish_quality": release_state.reference(record),
                                      "publish_manifest": release_state.reference(manifest)}}
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(release_resume, "load_state", return_value=state))
                stack.enter_context(mock.patch.object(release_resume.release_anchor, "acquire_session_lock", return_value=contextlib.nullcontext()))
                stack.enter_context(mock.patch.object(release_resume, "verify_guide_render"))
                stack.enter_context(mock.patch.object(release_resume, "release_branch", return_value="fixture"))
                stack.enter_context(mock.patch.object(release_resume, "app_version", return_value=VERSION))
                stack.enter_context(mock.patch.object(release_resume, "plan", return_value=[]))
                check = stack.enter_context(mock.patch.object(release_resume, "validate_ota_resume_binding"))
                stack.enter_context(mock.patch.object(release_resume, "binding_context", return_value={}))
                stack.enter_context(mock.patch.object(release_resume, "publish_started_at", return_value=None))
                steps = stack.enter_context(mock.patch.object(release_resume, "run_steps", return_value=0))
                self.assertEqual(release_resume.main(["run", "--root", str(root), "--state", str(root / "state.json"),
                                                     "--evidence", str(root / "evidence"), "--apply"]), 0)
                check.assert_called_once_with(root, state, root / "evidence",
                                              receipt_store=root / "evidence" / "ota-receipts.json")
                steps.assert_called_once()

    def test_resume_plan_preserves_custom_state_and_receipt_paths(self):
        state = Path("custom/release-state.json")
        receipt = Path("custom-evidence/ota-receipts.json")
        steps = release_resume.plan("python", VERSION, "fixture", Path("candidate.app"),
                                    Path("quality.json"), state_path=state, receipt_store=receipt)
        argv = next(argv for name, _, argv in steps if name == release_resume.PUBLISH_STEP)
        self.assertEqual(argv[argv.index("--release-state") + 1], str(state))
        self.assertEqual(argv[argv.index("--receipt-store") + 1], str(receipt))

    def test_prepared_shell_entry_selects_frozen_validator_with_custom_state(self):
        text = (ROOT / "build_release.sh").read_text(encoding="utf-8")
        start = text.rindex('if [ "$LOCAL_ONLY" -eq 0 ] && [ "$USE_PREPARED" -eq 0 ]; then')
        end = text.index('\nfi', start) + len('\nfi')
        block = text[start:end]
        script = ('set -eu\nLOCAL_ONLY=0\nUSE_PREPARED=1\n'
                  'VENV_PY=record_call\nPROJ=/fixture\nRELEASE_STATE=/fixture/custom/state.json\n'
                  'record_call() { printf "%s\\n" "$@"; }\n' + block)
        result = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ["tools/release_state.py", "validate-frozen",
                         "--root", "/fixture", "--state", "/fixture/custom/state.json", "--stage", "candidate_ready"])

    def test_lock_open_retries_once_after_missing_leaf_race(self):
        with tempfile.TemporaryDirectory(prefix="sf-lock-retry-") as directory:
            target = Path(directory).resolve() / "retry.lock"
            original_open = os.open
            read_flags = release_anchor._required_open_flags()  # discipline-ok(R5): directory descriptors remain read-only during injected lock-open race
            flags = release_anchor._required_open_flags(write=True)  # discipline-ok(R5): retain real no-follow capability flags before race injection
            calls = 0

            def raced_open(path, *args, **kwargs):
                nonlocal calls
                if path == target.name:
                    calls += 1
                    if calls == 1:
                        raise FileNotFoundError("lock leaf raced")
                return original_open(path, *args, **kwargs)

            with mock.patch.object(release_anchor, "_required_open_flags", side_effect=lambda **kw: flags if kw.get("write") else read_flags), \
                    mock.patch.object(release_anchor.os, "open", side_effect=raced_open):
                with release_anchor.open_lock_descriptor(target) as stream:
                    stream.write("owner")
            self.assertEqual(calls, 2)
            self.assertEqual(target.read_text(), "owner")

    def test_backup_classifier_uses_local_fixture_features_and_reports_each_verdict(self):
        from tools import classify_backup
        import io
        with tempfile.TemporaryDirectory(prefix="sf-backup-classify-") as directory:
            root = Path(directory)
            cases = {
                "bak_layout_v1.2.63_before.py": "BOTTOM_INNER_GAP _bottom_layout",
                "bak_new_v1.2.63_after.py": "BOTTOM_INNER_GAP PRICE_ROW_RIGHT_PAD",
                "bak_old_v1.2.63_unknown.py": classify_backup.LEGACY,
                "bak_constants_v1.2.63_before.py": "VERSION = 'fixture'",
            }
            for name, content in cases.items():
                (root / name).write_text(content, encoding="utf-8")
            missing, error = classify_backup.scan(root / "absent.py")
            self.assertIsNone(missing)
            self.assertTrue(error)
            counts, error = classify_backup.scan(root / "bak_layout_v1.2.63_before.py")
            self.assertIsNone(error)
            self.assertEqual(sum(counts["v1.2.62"].values()), 2)
            output = io.StringIO()
            with mock.patch.object(classify_backup, "BACKUPS", root), contextlib.redirect_stdout(output):
                classify_backup.main()
            text = output.getvalue()
            for expected in ("布局代码可回退", "非修改前快照", "特征不足", "跳过版本归属", "汇总"):
                self.assertIn(expected, text)
            original_scan = classify_backup.scan
            with mock.patch.object(classify_backup, "BACKUPS", root), \
                    mock.patch.object(classify_backup, "scan", side_effect=lambda path: (None, "unreadable") if "layout" in path.name else original_scan(path)), \
                    contextlib.redirect_stdout(io.StringIO()) as skipped:
                classify_backup.main()
            self.assertIn("[跳过]", skipped.getvalue())
        with tempfile.TemporaryDirectory(prefix="sf-backup-empty-") as directory:
            with mock.patch.object(classify_backup, "BACKUPS", Path(directory)), self.assertRaisesRegex(SystemExit, "未找到"):
                classify_backup.main()

    def test_objc_scanner_reads_real_fixture_classes_and_imports_only_in_scope(self):
        from tools import pyobjc_sig_check as scanner
        with tempfile.TemporaryDirectory(prefix="sf-objc-scan-") as directory:
            root = Path(directory)
            (root / "delegate.py").write_text(
                "from Foundation import NSObject, MissingSymbol\n"
                "class Delegate(NSObject):\n    def reopen_(self, value):\n        return True\n"
                "class Plain(object):\n    def ignored_(self):\n        pass\n", encoding="utf-8")
            (root / "broken.py").write_text("def broken(:", encoding="utf-8")
            for name in ("tools", "tests", "archive", ".qoder"):
                (root / name).mkdir()
                (root / name / "ignored.py").write_text("class Hidden(NSObject):\n    def hidden_(self): pass\n")
            found = scanner.scan_objc_classes(root)
            self.assertEqual(found, {"delegate.Delegate": ["reopen:"]})
            symbols = scanner.scan_pyobjc_symbols(root)
            self.assertIn(("Foundation", "MissingSymbol"), symbols)
            with mock.patch.object(scanner, "FACTORIES", {"delegate.Delegate": "fixture"}):
                self.assertEqual(scanner.completeness_errors(found), [])
                self.assertTrue(scanner.completeness_errors({}))
                self.assertTrue(scanner.completeness_errors({"new.Class": ["new:"]}))
            with mock.patch.dict(sys.modules, {"Foundation": SimpleNamespace(NSObject=object)}):
                errors, count = scanner.check_symbols(root)
            self.assertEqual(count, 2)
            self.assertEqual(len(errors), 1)
            self.assertIn("MissingSymbol", errors[0])
            for path in root.glob("*.py"):
                path.unlink()
            errors, count = scanner.check_symbols(root)
            self.assertEqual(count, 0)
            self.assertTrue(errors)

    def test_objc_signature_comparator_and_child_transport_are_fail_closed(self):
        from tools import pyobjc_sig_check as scanner
        self.assertEqual(scanner.compare({"real": {"m#s:": "BOOL"}, "auth": {"m#s:": "BOOL"}}), [])
        for payload in ({"real": {"m#s:": "int"}, "auth": {"m#s:": "BOOL"}},
                        {"real": {"m#s:": "BOOL"}, "auth": {}},
                        {"real": {}, "auth": {"m#s:": "BOOL"}}):
            self.assertTrue(scanner.compare(payload))
        for completed, message in ((SimpleNamespace(returncode=1, stdout="", stderr="failed"), "rc="),
                                   (SimpleNamespace(returncode=0, stdout="no payload", stderr=""), "JSON")):
            with mock.patch.object(scanner.subprocess, "run", return_value=completed), self.assertRaisesRegex(RuntimeError, message):
                scanner.run_child()
        with mock.patch.object(scanner.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout='noise\n{"real":{},"auth":{}}\n', stderr="")):
            self.assertEqual(scanner.run_child(), {"real": {}, "auth": {}})
        with mock.patch.object(scanner, "run_child", side_effect=[{"real": {"m#selector:": "x"}, "notes": ["real-note"]},
                                                                {"auth": {"selector:": "x"}, "notes": ["auth-note"]}]):
            payload = scanner.collect({"m": ["selector:"]}, plant=True)
        self.assertEqual(payload["auth"], {"m#selector:": "x"})
        self.assertEqual(payload["notes"], ["real-note", "auth-note"])

    def test_signature_gate_parent_reports_failures_without_starting_native_children(self):
        from tools import pyobjc_sig_check as scanner
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scanner.main(["--unknown"]), 2)
            with mock.patch.object(scanner.os.path, "exists", return_value=False):
                self.assertEqual(scanner.main([]), 2)
            with mock.patch.object(scanner, "scan_objc_classes", return_value={}):
                self.assertEqual(scanner.main([]), 2)
            with mock.patch.object(scanner, "scan_objc_classes", return_value={"fixture": ["s:"]}), \
                    mock.patch.object(scanner, "completeness_errors", return_value=["unregistered"]):
                self.assertEqual(scanner.main([]), 1)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(scanner, "scan_objc_classes", return_value={"fixture": ["s:"]}))
                stack.enter_context(mock.patch.object(scanner, "completeness_errors", return_value=[]))
                symbols = stack.enter_context(mock.patch.object(scanner, "check_symbols", return_value=(["missing symbol"], 1)))
                self.assertEqual(scanner.main([]), 1)
                symbols.return_value = ([], 1)
                collect = stack.enter_context(mock.patch.object(scanner, "collect", side_effect=RuntimeError("child failed")))
                self.assertEqual(scanner.main([]), 2)
                collect.side_effect = None
                collect.return_value = {"real": {"fixture#s:": "BOOL"}, "auth": {"fixture#s:": "int"}, "notes": ["fixture note"]}
                self.assertEqual(scanner.main(["--report"]), 1)
                collect.return_value["auth"] = {"fixture#s:": "BOOL"}
                self.assertEqual(scanner.main(["--report"]), 0)

    def test_performance_audit_inventory_timing_and_parent_output_remain_isolated(self):
        from tools import performance_audit as audit
        import io
        calls = []
        metric = audit.timed(lambda: calls.append("tick"), 2, 3)
        self.assertEqual(len(calls), 8)
        self.assertEqual(len(metric["rounds_us"]), 3)
        self.assertGreaterEqual(metric["median_us"], 0)
        with tempfile.TemporaryDirectory(prefix="sf-perf-local-") as directory:
            root = Path(directory)
            (root / "example.py").write_text("def first(): pass\nasync def second(): pass\n", encoding="utf-8")
            with mock.patch.object(audit, "ROOT", root):
                rows = audit.inventory()
            self.assertEqual(rows[0]["module"], "example")
            self.assertEqual(rows[0]["functions"], 2)
            self.assertEqual(len(rows[0]["sha256"]), 64)
            result = {"benchmarks": {"local": {"median_us": 1.0}}, "pixels": {}}
            completed = SimpleNamespace(returncode=0, stdout=json.dumps(result))
            out = root / "results" / "audit.json"
            with mock.patch.object(audit.subprocess, "run", return_value=completed) as child, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(["--iterations", "1", "--rounds", "1", "--images", str(root / "images"), "--out", str(out)]), 0)
            self.assertEqual(json.loads(out.read_text()), result)
            self.assertIn("--child", child.call_args.args[0])
            self.assertEqual(child.call_args.kwargs["timeout"], 180)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                audit.main(["--iterations", "0"])

    @staticmethod
    def _fake_symbol_check(scanner):
        """按扫描结果判定、但绝不 import 真框架的 check_symbols 替身。"""
        def fake(root):
            pairs = scanner.scan_pyobjc_symbols(root)
            bad = ["%s 没有 %s" % (module, name) for module, name in pairs if "not_a_symbol" in name]
            if not pairs:
                bad.append("一处 pyobjc 符号引用都没扫到")
            return bad, len(pairs)
        return fake

    def test_signature_gate_selftest_distinguishes_caught_and_missed_mutation(self):
        from tools import pyobjc_sig_check as scanner
        import io
        product = {"real": {"fixture#s:": "BOOL"}, "auth": {"fixture#s:": "BOOL"}, "notes": []}
        planted = {"real": {**product["real"], "__planted__#reopen:": "int"},
                   "auth": {**product["auth"], "__planted__#reopen:": "BOOL"}, "notes": []}
        # check_symbols 会真 import 全仓用到的 pyobjc 框架（CoreMedia 等会注册原生签名）。
        # 在 patch.dict(sys.modules) 里导入，退出时它们被移出 sys.modules，后续用例再导入
        # 就撞 "already have registration"，同车道的 face_guard/stretch 用例连锁失败
        # （2026-11-30 车道顺序复现、二分定位）。本用例只判 collect 结果，符号层用替身。
        with mock.patch.dict(sys.modules, {"Foundation": SimpleNamespace(NSObject=object, NSString=str)}), \
                mock.patch.object(scanner, "check_symbols", side_effect=self._fake_symbol_check(scanner)):
            for payload, expected in ((planted, 0), (product, 1),
                                      ({"real": {"__planted__#reopen:": "BOOL"},
                                        "auth": {"__planted__#reopen:": "BOOL"}}, 1)):
                with self.subTest(expected=expected), \
                        mock.patch.object(scanner, "collect", side_effect=[product, payload]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(scanner.self_test({"fixture": ["s:"]}), expected)
        with mock.patch.object(scanner, "collect", side_effect=RuntimeError("unavailable")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scanner.self_test({"fixture": ["s:"]}), 2)

    def test_frame_rate_parent_handles_transport_and_calculates_duty_cycle_verdicts(self):
        from tools import frame_rate_audit as audit
        import io
        for native in (True, False):
            args = SimpleNamespace(native=native, seconds=1)
            for stdout, stderr, expected in (("", "fixture stderr", "fixture stderr"),
                                              ("bad json", "", "JSON 解析失败")):
                with self.subTest(native=native, stdout=stdout), mock.patch.object(audit.subprocess, "run", return_value=SimpleNamespace(stdout=stdout, stderr=stderr)) as child:
                    self.assertEqual(audit.run_one("dot", args)["error"], expected)
                    self.assertEqual("QT_QPA_PLATFORM" in child.call_args.kwargs["env"], not native)
            with mock.patch.object(audit.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"scenario": "dot"}), stderr="")):
                self.assertEqual(audit.run_one("dot", args), {"scenario": "dot"})
        rows = [
            {"scenario": "price", "screens": [{"refresh_hz": 60}], "timers": {"_anim_timer": 16}, "duty_pct": {"_anim_timer": 50}, "paint_per_second": 30},
            {"scenario": "dot", "screens": [], "timers": {}, "duty_pct": {}, "paint_per_second": 20, "full_paint_per_second": 20},
            {"scenario": "flash", "screens": [], "timers": {}, "duty_pct": {}, "paint_per_second": 8, "errors": ["fixture driver error"]},
            {"scenario": "drop", "error": "fixture child error"},
        ]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["frame_rate_audit", "--scenario", "price,dot,flash,drop", "--seconds", "1"]), \
                mock.patch.object(audit, "run_one", side_effect=rows), contextlib.redirect_stdout(output):
            audit.main()
        for expected in ("达 60 帧", "仅 20.0 帧", "相位交替", "fixture driver error", "fixture child error"):
            self.assertIn(expected, output.getvalue())

    def test_smoke_selftest_and_cli_judge_without_launching_installed_app(self):
        from tools import smoke_frozen_app as smoke
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(smoke.self_test(), 0)
            self.assertEqual(smoke.main([]), 2)
            with mock.patch.object(smoke, "run_smoke", return_value=(1, {})) as runner:
                self.assertEqual(smoke.main(["fixture.app", "--platform", "cocoa", "--timeout", "1", "--keep-dir"]), 1)
                runner.assert_called_once_with(Path("fixture.app"), "cocoa", 1.0, keep_dir=True)
            with mock.patch.object(smoke, "self_test", return_value=0):
                self.assertEqual(smoke.main(["--self-test"]), 0)

    def test_bottom_gap_oracle_reads_real_pixels_and_rejects_invalid_bands(self):
        from tools import verify_bottom_gap_px as oracle
        from PyQt6.QtGui import QImage, QColor
        image = QImage(3, 8, QImage.Format.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        image.setPixelColor(1, 1, QColor(255, 255, 255, 255))
        image.setPixelColor(1, 2, QColor(255, 255, 255, 255))
        image.setPixelColor(2, 5, QColor(255, 255, 255, 255))
        rows = oracle.text_rows(image, 0, 3, 0, 8)
        bands = oracle.bands_from_rows(rows)
        self.assertEqual(bands, [(1, 2), (5, 5)])
        self.assertEqual(oracle.judge(bands, 8), [])
        self.assertEqual(oracle.bands_from_rows({1: 0, 2: 0}), [])
        for broken, height in (([], 8), ([(1, 4), (3, 5)], 8),
                                ([(1, 2), (15, 17)], 20), ([(1, 2), (5, 8)], 8)):
            self.assertTrue(oracle.judge(broken, height))
        self.assertTrue(oracle.judge(bands, 8, ceiling=1))

    def test_power_report_exposes_thread_empty_work_and_animation_partial_frame_ratios(self):
        from tools import power_profile as power
        import io
        sample = {"mode": "trading", "net": "mock", "seconds": 2,
                  "cpu_percent_of_core": 1.5, "cpu_seconds": 0.03,
                  "wakeups_per_second": {"ui_poll": 10}, "self_us_per_call": {}, "self_ms_total": {},
                  "call_counts": {"thread_tick:quote": 20, "thread_tick:minute": 0, "fetch_quote": 4},
                  "thread_cpu_seconds": {"quote": 0.01}, "anim_branches": {"active": 10},
                  "anim_duty_cycle_pct": 50, "anim_timer_interval_ms": 16,
                  "update_calls": {"full": 2, "partial": 6}, "paint_kind": {"full": 1, "partial": 3}}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            power.brief(sample)
        for expected in ("CPU 1.50%", "空转占比 80.0%", "动画占空比: 50.0%", "局部 6 (75%)", "局部 3 (75%)"):
            self.assertIn(expected, output.getvalue())
        args = SimpleNamespace(mode="trading", seconds=2, net="mock", vary=True, native=True, profile=True)
        with mock.patch.object(power.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="fixture stderr")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(power.run_child(args))

    def test_resource_sample_collects_only_fixture_process_tree_and_optional_context(self):
        from tools import resource_soak as soak
        import plistlib
        with tempfile.TemporaryDirectory(prefix="sf-resource-local-") as directory:
            root = Path(directory)
            app = root / "Fixture.app"
            (app / "Contents").mkdir(parents=True)
            (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Fixture",
                "CFBundleShortVersionString": "fixture", "CFBundleIdentifier": "test.fixture"}))
            executable = str(app / "Contents/MacOS/Fixture")
            process_text = ("100 1 1.0 1024 00:01 Mon Nov 1 10:00:00 2026 " + executable + "\n"
                            "101 100 0.5 512 00:00 Mon Nov 1 10:00:00 2026 /fixture/helper\n"
                            "200 1 3.0 256 00:00 Mon Nov 1 10:00:00 2026 /fixture/other\n")
            config = root / "Library/Application Support/StockFloatTargetPrice/config.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"face_guard": True}))
            quartz = SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: {"CGSSessionScreenIsLocked": True},
                CGWindowListCopyWindowInfo=lambda *_: [{"pid": 100, "layer": 0}],
                kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0, kCGWindowOwnerPID="pid", kCGWindowLayer="layer",
                CGDisplayIsAsleep=lambda *_: False, CGMainDisplayID=lambda: 1)
            foundation = SimpleNamespace(NSProcessInfo=SimpleNamespace(processInfo=lambda: SimpleNamespace(thermalState=lambda: 0)))

            def command(argv):
                if argv[0] == "/bin/ps": return process_text.encode()
                if argv[0] == "/usr/bin/pmset": return b"Now drawing from 'AC Power'\n"
                if argv[0] == "/usr/sbin/ioreg": return plistlib.dumps([{"HIDIdleTime": 5000000000}])
                raise AssertionError(argv)

            with mock.patch.object(soak, "command", side_effect=command), \
                    mock.patch.object(Path, "home", return_value=root), \
                    mock.patch.dict(sys.modules, {"Quartz": quartz, "Foundation": foundation}):
                sample = soak.collect(app)
                self.assertEqual(soak.running_app_pids(app), [100])
                self.assertEqual(sample["rss_kib"], 1536)
                self.assertEqual(sample["idle_seconds"], 5)
                self.assertEqual(sample["power_source"], "ac")
                self.assertTrue(sample["face_guard_configured"])
                self.assertEqual(sample["screen"]["visible_app_windows"], 1)
                self.assertEqual(sample["errors"], [])
                quartz.CGSessionCopyCurrentDictionary = lambda: None
                sample = soak.collect(app)
                self.assertIsNone(sample["screen"])
                self.assertEqual(sample["errors"], [{"metric": "screen", "error": "RuntimeError"}])

    def test_presence_probe_png_filters_roundtrip_real_pixel_bytes(self):
        from tools import verify_face_presence as probe
        import struct
        import zlib

        def png(width, height, color, raw, depth=8):
            def chunk(kind, body):
                return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xffffffff)
            return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))

        with tempfile.TemporaryDirectory(prefix="sf-png-filter-") as directory:
            path = Path(directory) / "fixture.png"
            for color, channels in ((0, 1), (2, 3), (4, 2), (6, 4)):
                for filter_kind in range(5):
                    # Uniform black samples make every PNG predictor zero, permitting
                    # independent known bytes instead of using the decoder as its oracle.
                    path.write_bytes(png(3, 2, color, bytes([filter_kind]) + bytes(3 * channels)
                                         + bytes([filter_kind]) + bytes(3 * channels)))
                    with self.subTest(color=color, filter=filter_kind):
                        width, height, pixels = probe._png_read(path)  # discipline-ok(R5): pure probe PNG decoder must accept all supported filter/color combinations
                        self.assertEqual((width, height), (3, 2))
                        self.assertEqual(list(pixels), [0, 0, 0, 0 if color in (4, 6) else 255] * 6)
            pixels = bytearray([10, 20, 30, 255, 200, 210, 220, 255])
            probe._png_write(path, 2, 1, pixels)  # discipline-ok(R5): test utility encoder against known RGBA bytes
            self.assertEqual(probe._png_read(path), (2, 1, pixels))  # discipline-ok(R5): roundtrip must preserve actual content
            for data, message in ((b"bad", "不是 PNG"),
                                  (png(1, 1, 6, b"\x09\0\0\0\0"), "滤波"),
                                  (png(1, 1, 6, b"\0\0\0\0\0", depth=16), "8bit")):
                path.write_bytes(data)
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    probe._png_read(path)  # discipline-ok(R5): malformed fixture data must fail explicitly
            self.assertEqual(probe._noise(pixels, 0), pixels)  # discipline-ok(R5): zero-noise baseline must be identical
            noisy = probe._noise(pixels, 12, seed=1)  # discipline-ok(R5): seeded synthetic noise is deterministic and local
            self.assertEqual(noisy, probe._noise(pixels, 12, seed=1))  # discipline-ok(R5): noise determinism is a fixture contract
            self.assertEqual(probe._mean(pixels), 105)  # discipline-ok(R5): image mean uses red-channel intensity per documented algorithm
            self.assertEqual(probe._box_blur(pixels, 2, 1, 0), pixels)  # discipline-ok(R5): disabled blur preserves pixels
            self.assertEqual(list(probe._box_blur(bytearray([60, 60, 60, 255] * 4), 2, 2, 1)), [60, 60, 60, 255] * 4)  # discipline-ok(R5): constant fields remain constant under clamped-edge blur

    def test_coldstart_parent_aggregates_local_child_files_without_launching_app(self):
        from tools import coldstart_bench as cold
        import io
        with tempfile.TemporaryDirectory(prefix="sf-cold-parent-") as directory:
            root = Path(directory)
            executable = root / "python"
            executable.write_text("fixture")
            report = root / "report.json"
            sample = {"t_first_frame": 10, "t_stable": 20, "first_ink": 0.1,
                      "stable_ink": 0.5, "sizes_ctor": [[184, 420]],
                      "sizes_show": [[184, 224], [200, 224]], "odd_sizes": [[184, 420]]}
            temporary_files = []

            def child(argv, **kwargs):
                path = Path(argv[argv.index("--json") + 1])
                temporary_files.append(path)
                path.write_text(json.dumps(sample), encoding="utf-8")
                return SimpleNamespace(returncode=0, stderr="")

            with mock.patch.object(cold, "PY", str(executable)), \
                    mock.patch.object(cold.subprocess, "run", side_effect=child), \
                    mock.patch.object(sys, "argv", ["coldstart", "--src", str(root), "--runs", "2", "--json", str(report)]), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cold.main(), 0)
            result = json.loads(report.read_text())
            self.assertEqual(len(result["runs"]), 2)
            self.assertEqual(result["runs"][0]["t_first_frame"], 10)
            self.assertIn("异常中间尺寸", output.getvalue())
            self.assertTrue(all(not path.exists() for path in temporary_files))
            with mock.patch.object(cold, "PY", str(executable)), \
                    mock.patch.object(cold.subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr="fixture child failure")), \
                    mock.patch.object(sys, "argv", ["coldstart", "--src", str(root), "--runs", "1"]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cold.main(), 1)
            self.assertIn("全部失败", errors.getvalue())

    def test_bottom_gap_selftest_detects_both_always_green_and_always_red_oracles(self):
        from tools import verify_bottom_gap_px as oracle
        import io
        # The self-test explicitly checks absence of product imports. Hide only
        # those names for its pure-function scope and restore them immediately.
        removed = {name: sys.modules.pop(name) for name in ("sf_ui_render", "stock_float_window") if name in sys.modules}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(oracle.self_test(), 0)
                with mock.patch.object(oracle, "judge", return_value=[]):
                    self.assertEqual(oracle.self_test(), 1)
                with mock.patch.object(oracle, "judge", return_value=["fixture failure"]):
                    self.assertEqual(oracle.self_test(), 1)
                with mock.patch.object(oracle, "bands_from_rows", return_value=[]):
                    self.assertEqual(oracle.self_test(), 1)
        finally:
            sys.modules.update(removed)

    def test_signature_child_role_dispatch_forwards_selectors_without_native_execution(self):
        from tools import pyobjc_sig_check as scanner
        with mock.patch.object(scanner, "child_auth", return_value=7) as auth:
            with mock.patch.object(sys, "argv", ["scanner", "--child", "auth", "--selectors", '["fixture:"]']):
                self.assertEqual(scanner.child({}), 7)
                auth.assert_called_once_with('["fixture:"]')
            auth.reset_mock()
            with mock.patch.object(sys, "argv", ["scanner", "--child", "auth"]):
                self.assertEqual(scanner.child({}), 7)
                auth.assert_called_once_with("[]")
        with mock.patch.object(scanner, "child_real", return_value=3) as real:
            with mock.patch.object(sys, "argv", ["scanner"]):
                self.assertEqual(scanner.child({"fixture": []}), 3)
                real.assert_called_once_with({"fixture": []})

    def test_signature_scanner_reports_framework_import_failure_and_skips_wildcards(self):
        from tools import pyobjc_sig_check as scanner
        import builtins
        with tempfile.TemporaryDirectory(prefix="sf-framework-failure-") as directory:
            root = Path(directory)
            (root / "fixture.py").write_text("from Foundation import NSObject\nfrom Foundation import *\nimport os\n", encoding="utf-8")
            original_import = builtins.__import__

            def unavailable(name, *args, **kwargs):
                if name == "Foundation":
                    raise ImportError("fixture framework unavailable")
                return original_import(name, *args, **kwargs)

            with mock.patch.object(builtins, "__import__", side_effect=unavailable):
                errors, count = scanner.check_symbols(root)
            self.assertEqual(count, 1)
            self.assertEqual(len(errors), 1)
            self.assertIn("本机导入失败", errors[0])

    def test_frame_rate_parent_keeps_unknown_refresh_explicit(self):
        from tools import frame_rate_audit as audit
        import io
        row = {"scenario": "dot", "screens": [], "timers": {}, "duty_pct": {},
               "paint_per_second": 60, "full_paint_per_second": 60}
        with mock.patch.object(sys, "argv", ["frame_rate", "--scenario", "dot", "--native"]), \
                mock.patch.object(audit, "run_one", return_value=row), contextlib.redirect_stdout(io.StringIO()) as output:
            audit.main()
        self.assertIn("未知", output.getvalue())
        self.assertIn("达 60 帧", output.getvalue())

    def test_signature_authority_child_reports_missing_encoding_per_selector(self):
        from tools import pyobjc_sig_check as scanner
        import io
        output = io.StringIO()
        with mock.patch.object(scanner, "FRAMEWORKS", ()), \
                mock.patch.object(scanner, "_define_control", side_effect=lambda selector, tag: (selector, tag)), \
                mock.patch.object(scanner, "_encoding", side_effect=["BOOL", None]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(scanner.child_auth(json.dumps(["known:", "unknown:"])), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["auth"], {"known:": "BOOL"})
        self.assertEqual(len(payload["notes"]), 1)
        self.assertIn("unknown:", payload["notes"][0])

    def test_power_cli_json_does_not_write_shared_output_and_preserves_invalid_arguments(self):
        from tools import power_profile as power
        import io
        sample = {"fixture": "valid result"}
        with mock.patch.object(sys, "argv", ["power", "--net", "mock", "--seconds", "2", "--json"]), \
                mock.patch.object(power, "run_child", return_value=sample), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            power.main()
        self.assertEqual(json.loads(output.getvalue()), sample)
        with mock.patch.object(sys, "argv", ["power", "--seconds", "nan"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            power.main()
        with mock.patch.object(sys, "argv", ["power", "--vary", "--net", "real"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            power.main()
        with mock.patch.object(sys, "argv", ["power", "--json"]), \
                mock.patch.object(power, "run_child", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failed:
            power.main()
        self.assertEqual(failed.exception.code, 1)

    def test_anchor_validator_atomic_io_and_current_source_drift(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-extra-anchor-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            anchor_path = root / "anchor.json"
            anchor = release_anchor.create_anchor(root, anchor_path, VERSION, None)
            artifact = root / "artifact.bin"
            artifact.write_bytes(b"x")
            child = release_anchor.create_candidate(root, root / "child.json", anchor, 1,
                                                    {"zip": Path("artifact.bin")}, anchor_path=anchor_path)
            for value in (None, [], "no", {"kind": "bad"}):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    release_anchor._validate_artifact_token(value)  # discipline-ok(R5): strict persisted token validation
            with self.assertRaises(ValueError):
                release_anchor._validate_root(root / "none")  # discipline-ok(R5): anchor root must exist
            link = root / "link"
            link.symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValueError):
                release_anchor._validate_root(link)  # discipline-ok(R5): anchor root must not be a symlink
            with self.assertRaises(ValueError):
                release_anchor._validate_anchor([])  # discipline-ok(R5): anchor protocol requires object
            with self.assertRaises(ValueError):
                release_anchor._validate_candidate([])  # discipline-ok(R5): candidate protocol requires object
            with mock.patch.object(release_anchor, "source_identity", return_value={"changed": True}):
                with self.assertRaisesRegex(ValueError, "drifted"):
                    release_anchor._validate_candidate_bound(root, child, anchor_path, require_roles=False)  # discipline-ok(R5): current-source drift rejection
            with self.assertRaisesRegex(ValueError, "roles"):
                release_anchor._validate_candidate_bound(root, child, anchor_path, require_roles=True,  # discipline-ok(R5): exact role-bound candidate validator is under test
                                                         require_current_source=False)  # discipline-ok(R5): final candidate requires all roles
            content = root / "atomic"
            release_anchor.write_atomic_text(content, "one")
            self.assertEqual(release_anchor._read_bytes(content), b"one")  # discipline-ok(R5): safe anchored read succeeds
            release_anchor._write_atomic_bytes(content, b"two")  # discipline-ok(R5): safe atomic replace succeeds
            self.assertEqual(content.read_bytes(), b"two")
            lock = release_anchor.open_lock_descriptor(root / "locks" / "one.lock")
            lock.close()

    def test_resume_identity_and_inflight_edges(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-extra-resume-") as directory:
            root = Path(directory)
            state_path = root / "state.json"
            anchor = {"anchor_id": "REL-0123456789ab", "source_identity": {"fixture": True}}
            state = {"stage": release_resume.PENDING_STAGE, "anchor_id": anchor["anchor_id"],
                     "anchor_digest": "a" * 64, "anchor_path": str(root / "anchor.json"),
                     "candidate_identity": {"candidate_digest": "b" * 64}, "source": {"head": HEAD}}
            with mock.patch.object(release_resume.release_anchor, "load_anchor", return_value=anchor), \
                    mock.patch.object(release_resume.release_anchor, "anchor_digest", return_value="a" * 64), \
                    mock.patch.object(release_resume.release_anchor, "validate_frozen_candidate", return_value={"candidate_generation": 1}), \
                    mock.patch.object(release_resume.release_anchor, "candidate_digest", return_value="b" * 64):
                self.assertEqual(release_resume.resume_identity(root, state_path, state)["frozen_commit"], HEAD)
            marker = root / "rest-6-publish-ota.inflight"
            marker.write_text(json.dumps({"step": "6-publish-ota", "pid": 999}), encoding="utf-8")
            with mock.patch.object(release_resume, "owner_is_alive", return_value=False):
                with self.assertRaisesRegex(ValueError, "缺少远端"):
                    release_resume.reconcile_inflight(root, "6-publish-ota")
                with self.assertRaisesRegex(ValueError, "different"):
                    release_resume.reconcile_inflight(root, "6-publish-ota", remote_reader=lambda: "different")

    def test_state_and_resume_local_helpers_cover_nonexternal_error_paths(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-state-helper-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            state_path = root / "build/state.json"
            for name in release_state.DOCS:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, env=_git_env(), check=True, capture_output=True)
            subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "docs"], cwd=root, env=_git_env(), check=True, capture_output=True)
            state = release_state.init_state(root, state_path, VERSION)
            with self.assertRaises(ValueError):
                release_state._load_state(state_path, "complete", active=True)  # discipline-ok(R5): expected stage mismatch blocks action
            with self.assertRaises(ValueError):
                release_state._legacy_state(state_path, "source_open")  # discipline-ok(R5): modern state cannot enter legacy mutation path
            with self.assertRaises(ValueError):
                release_state._bound_complete_observation(state, "readback", None)  # discipline-ok(R5): complete report requires bound evidence
            self.assertFalse(release_state._is_active_state({}))  # discipline-ok(R5): incomplete state is not active
            self.assertTrue(release_state._is_active_state(state))  # discipline-ok(R5): initialized state is active
            with mock.patch.object(release_resume.subprocess, "run", side_effect=OSError("git absent")):
                with self.assertRaises(OSError):
                    release_resume.git_output(root, "rev-parse", "HEAD")
            with mock.patch.object(release_resume, "git_output", return_value="HEAD"), \
                    mock.patch.object(release_resume.git_identity, "checked_out_branch", return_value="fallback"):
                self.assertEqual(release_resume.release_branch(root), "fallback")
            self.assertEqual(release_resume.step_rc(root, "missing"), None)
            (root / "rest-bad.rc").write_text("bad", encoding="utf-8")
            self.assertEqual(release_resume.step_rc(root, "bad"), None)
    def test_anchor_remaining_fail_closed_file_and_candidate_edges(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-anchor-edges-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            anchor_path = root / "anchor.json"
            anchor = release_anchor.create_anchor(root, anchor_path, VERSION, None)
            artifact = root / "artifact.bin"
            artifact.write_bytes(b"artifact")
            child = release_anchor.create_candidate(root, root / "child.json", anchor, 1,
                                                    {"zip": Path("artifact.bin")}, anchor_path=anchor_path)
            broken_source = copy.deepcopy(anchor)
            broken_source["source_identity"]["files"] = ["not-an-object"]
            with self.assertRaises(ValueError):
                release_anchor._validate_anchor(broken_source)  # discipline-ok(R5): reject malformed source identity file rows
            outside = root.parent / "outside-artifact.bin"
            outside.write_bytes(b"outside")
            link = root / "artifact-link.bin"
            link.symlink_to(outside)
            self.addCleanup(outside.unlink, missing_ok=True)
            self.addCleanup(link.unlink, missing_ok=True)
            with self.assertRaises(ValueError):
                release_anchor._relative_artifact(root, Path("../outside-artifact.bin"))  # discipline-ok(R5): reject artifact realpath escape
            with self.assertRaises(ValueError):
                release_anchor._relative_artifact(root, Path("artifact-link.bin"))  # discipline-ok(R5): reject symlink artifact
            invalid_kind = copy.deepcopy(child)
            invalid_kind["artifacts"]["zip"]["token"]["kind"] = "directory"
            with self.assertRaisesRegex(ValueError, "artifact token"):
                release_anchor._validate_candidate_bound(root, invalid_kind, anchor_path,  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
                                                         require_roles=True, require_current_source=False)
            mismatch_manifest = root / "manifest.json"
            mismatch_manifest.write_text(json.dumps({"version": VERSION, "archive": {"sha256": "0" * 64, "size": 1}}), encoding="utf-8")
            app = root / "app"
            app.mkdir()
            dmg = root / "dmg.bin"
            dmg.write_bytes(b"dmg")
            full = release_anchor.candidate_identity(
                root, anchor["source_identity"], VERSION,
                {"app": Path("app"), "dmg": Path("dmg.bin"), "zip": Path("artifact.bin"),
                 "ota_manifest": Path("manifest.json")},
                parent_anchor=anchor, candidate_generation=1)
            with self.assertRaisesRegex(ValueError, "OTA manifest"):
                release_anchor._validate_candidate_bound(root, full, anchor_path,  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
                                                         require_roles=True, require_current_source=False)
            with self.assertRaises(FileExistsError):
                release_anchor.create_candidate(root, root / "child.json", anchor, 1,
                                                {"zip": Path("artifact.bin")}, anchor_path=anchor_path)
            (root / "child-link.json").symlink_to(root / "child.json")
            with self.assertRaises(FileExistsError):
                release_anchor.create_candidate(root, root / "child-link.json", anchor, 1,
                                                {"zip": Path("artifact.bin")}, anchor_path=anchor_path)
            with self.assertRaises(ValueError):
                release_anchor.create_anchor(root, root / "bad-anchor.json", VERSION, "bad-baseline")
            with self.assertRaises(OSError):
                release_anchor._write_atomic_bytes(root / ".", b"bad")  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(OSError):
                release_anchor._create_no_replace(root / ".", {"bad": True})  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaisesRegex(RuntimeError, "safe release file access"):
                with mock.patch.object(release_anchor, "_required_open_flags", side_effect=RuntimeError("safe release file access")):
                    release_anchor.open_lock_descriptor(root / "locks" / "one.lock")

    def test_release_resume_and_state_remaining_validation_boundaries(self):
        direct = _load_direct("release_resume")
        self.assertIsNotNone(direct)
        with tempfile.TemporaryDirectory(prefix="sf-final-resume-state-") as directory:
            root = Path(directory).resolve()
            _init_git(root)
            for name in release_state.DOCS:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, env=_git_env(), check=True, capture_output=True)
            subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "docs"], cwd=root, env=_git_env(), check=True, capture_output=True)
            state_path = root / "build/state.json"
            state = release_state.init_state(root, state_path, VERSION)
            with self.assertRaises(ValueError):
                release_resume.resume_identity(root, state_path, state)
            state["stage"] = release_resume.PENDING_STAGE
            state["anchor_id"] = "REL-0123456789ab"
            state["anchor_digest"] = "0" * 64
            state["anchor_path"] = str(root / "missing-anchor.json")
            state["candidate_identity"] = {}
            with self.assertRaises(ValueError):
                release_resume.resume_identity(root, state_path, state)
            evidence_dir = root / "evidence"
            evidence_dir.mkdir()
            with self.assertRaises(ValueError):
                release_resume.validate_ota_resume_binding(root, state, evidence_dir)
            self.assertTrue(release_resume.owner_is_alive({"pid": "bad"}))
            with mock.patch.object(release_resume.os, "kill", side_effect=OSError("permission denied")):
                self.assertTrue(release_resume.owner_is_alive({"pid": 999999999}))
            marker = evidence_dir / "rest-step.inflight"
            marker.write_text(json.dumps({"step": "step", "pid": 999999999}), encoding="utf-8")
            with mock.patch.object(release_resume, "owner_is_alive", return_value=False):
                with self.assertRaisesRegex(ValueError, "缺少远端"):
                    release_resume.reconcile_inflight(evidence_dir, "step")
            self.assertEqual(release_resume.embedded("a  \n\n"), "a")
            with self.assertRaises(ValueError):
                release_resume._start_inflight(evidence_dir, "step", None)  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with mock.patch.object(release_resume, "git_output", side_effect=ValueError("git")), \
                    mock.patch.object(release_resume.git_identity, "checked_out_branch", return_value="fallback"):
                self.assertEqual(release_resume.release_branch(root), "fallback")
            with self.assertRaises(ValueError):
                release_state._bound_path(root, root.parent / "outside", "state")  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state._load_anchor_for_state({"anchor_path": ""}, state_path, root)  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state._cas_transition(root, state_path, "source_open", None, historical=False)  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state._cas_transition(root, state_path, "source_open", 0, "complete")  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state._cas_transition(root, state_path, "source_open", 0, "nope")  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state.advance(root, state_path, "source_open", True, "source_qualified")
            with self.assertRaises(ValueError):
                release_state._legacy_state(state_path, "source_open")  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            self.assertFalse(release_state._is_active_state({}))  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            self.assertTrue(release_state._is_active_state(state))  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper
            with self.assertRaises(ValueError):
                release_state._bound_complete_observation(state, "readback", None)  # discipline-ok(R5): release coverage probe intentionally exercises a private fail-closed helper

            root = Path(directory).resolve()
            _init_git(root)
            session_path = root / "build/session.json"
            session = release_session.create_session(root, session_path, VERSION)
            with self.assertRaises(ValueError):
                release_session.bind_artifact(session, "role", root / "none", root)
            with mock.patch.object(release_session, "helper_process_snapshot", return_value={"started_at": "same", "command": "other"}):
                self.assertFalse(release_session.stop_owned_helper(1, "same", root, session_path))
            proc = [SimpleNamespace(returncode=0, stdout="started"), SimpleNamespace(returncode=0, stdout="command")]
            with mock.patch.object(release_session.subprocess, "run", side_effect=proc):
                self.assertEqual(release_session.helper_process_snapshot(1), {"started_at": "started", "command": "command"})


class Task5ProbeBoundaryCoverage(SFCase):
    """Pure probe/report boundaries; native and device execution stays receipt-only."""

    def test_probe_statistics_and_argument_parsers_keep_empty_and_invalid_inputs_explicit(self):
        from tools import coldstart_bench as cold
        from tools import input_latency_probe as latency
        import io

        self.assertEqual(cold._dedup([(1, 2), (1, 2), [3, 4], [3, 4]]), [[1, 2], [1, 2], [3, 4]])  # discipline-ok(R5): probe cold-start deduplication boundary
        self.assertEqual(cold._stat([]), {})  # discipline-ok(R5): probe empty benchmark statistics
        self.assertEqual(cold._stat([3, 1, 2]), {"min": 1, "mean": 2.0, "p95": 3, "max": 3})  # discipline-ok(R5): probe deterministic benchmark statistics
        self.assertEqual(latency._pct([4, 1, 3, 2], 0.5), 2)  # discipline-ok(R5): probe pure latency percentile calculation
        self.assertEqual(latency.child_args(["--scenarios", "drag,resize", "--mode", "off", "--no-native"]).native, False)
        with self.assertRaises(SystemExit):
            latency.child_args(["--mode", "invalid"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            latency.brief({"mode": "off", "native": False, "trading_clock": False,
                           "stubbed": ["glass"], "window": {"w": 1, "h": 2},
                           "target_step_ms": 8, "screen_refresh_hint": "60Hz",
                           "scenarios": {"drag": {"error": "timeout"}}})
        self.assertIn("timeout", output.getvalue())

    def test_coldstart_compare_reports_missing_numeric_fields_without_fabricating_metrics(self):
        from tools import coldstart_bench as cold
        import io
        with tempfile.TemporaryDirectory(prefix="sf-task5-cold-compare-") as directory:
            root = Path(directory)
            before = root / "before.json"
            after = root / "after.json"
            payload = {"label": "fixture", "runs": [{"wall": 10, "first_ink": 0.5, "odd_sizes": []}]}
            before.write_text(json.dumps(payload), encoding="utf-8")
            after.write_text(json.dumps({**payload, "label": "after"}), encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cold._compare(str(before), str(after)), 0)  # discipline-ok(R5): probe cold-start comparison's missing-field handling
            text = output.getvalue()
            self.assertIn("before / after", text)
            self.assertIn("首帧非透明占比", text)

    def test_fullscreen_analysis_classifies_missing_rows_runs_moves_and_pre_drag_return(self):
        from tools import fullscreen_state_probe as fs

        rows = [
            {"t": 0, "phase": "setup", "ws_main": (10, 20, 100, 100), "ws_glass": (10, 20, 100, 100), "main_on": True, "glass_on": True, "glass_on_top": False, "qt": (10, 20, 100, 100)},
            {"t": 100, "phase": "drag", "ws_main": (30, 20, 100, 100), "ws_glass": None, "main_on": True, "glass_on": False, "glass_on_top": True, "qt": (30, 20, 100, 100)},
            {"t": 700, "phase": "after", "ws_main": (10, 20, 100, 100), "ws_glass": (10, 20, 100, 100), "main_on": True, "glass_on": True, "glass_on_top": False, "qt": (10, 20, 100, 100)},
            {"t": 1200, "phase": "after", "ws_main": None, "ws_glass": (10, 20, 100, 100), "main_on": False, "glass_on": True, "glass_on_top": False, "qt": None},
        ]
        runs = fs._runs(rows, lambda row: row["glass_on_top"])  # discipline-ok(R5): probe fullscreen run segmentation helper

        self.assertEqual(runs[0]["phase"], "drag")
        self.assertEqual(fs.big_moves(rows, "ws_main", min_px=15)[0]["d_px"], 20)
        settled = fs.settled_positions(rows, min_s=0.5)
        self.assertEqual(settled[0]["at"], (30, 20, 100, 100))
        result = fs.analyze(rows)
        self.assertEqual(result["rows_missing_main"], 1)
        self.assertEqual(result["rows_missing_pair"], 2)
        self.assertIn("qt_moves", result)
        jump = fs.jump_target_is_pre_drag(rows, 50, 500)
        self.assertEqual(jump["pre_drag_xy"], [10, 20])
        self.assertEqual(jump["n_back"], 1)
        self.assertEqual(fs._lag(rows, 50)["lag_px"], 0)  # discipline-ok(R5): probe fullscreen latency zero baseline

    def test_fullscreen_log_and_pair_fallback_reject_empty_or_ambiguous_inputs(self):
        from tools import fullscreen_state_probe as fs
        with tempfile.TemporaryDirectory(prefix="sf-task5-fs-log-") as directory:
            path = Path(directory) / "debug.log"
            path.write_text("STARTUP v1 run=abc\n(main=12 glass=13)\n", encoding="utf-8")
            self.assertEqual(fs.pair_numbers(str(path)), (12, 13))
            path.write_text("no startup\n", encoding="utf-8")
            self.assertIsNone(fs.pair_numbers(str(path)))
            self.assertIsNone(fs.pair_numbers(str(path / "missing")))
        snap = [(7, "Skyrocket", 0, 0, 10, 10, 3), (5, "Skyrocket", 0, 0, 10, 10, 2)]
        self.assertEqual(fs.guess_pair(snap, "Skyrocket"), (5, 7))
        self.assertIsNone(fs.guess_pair(snap[:1], "Skyrocket"))

    def test_face_presence_pure_judges_cover_thresholds_and_empty_geometry(self):
        from tools import verify_face_presence as face
        self.assertEqual(face._report(1), "1 张脸 ")  # discipline-ok(R5): probe face report formatting helper
        self.assertEqual(face._report(2), "2 张脸 → 应触发收起")  # discipline-ok(R5): probe face report threshold text
        self.assertEqual(face.judge(2, 2), "pass")
        self.assertEqual(face.judge(1, 2), "fail")
        self.assertEqual(face.judge_body(2, 2), "pass")
        self.assertEqual(face.judge_body(1, 2), "fail")
        self.assertEqual(face._best_margin((0.4, 0.4, 0.2, 0.2), []), None)  # discipline-ok(R5): probe empty face geometry
        positive_margin = 0
        self.assertGreater(face._best_margin((0.4, 0.4, 0.2, 0.2), [(0.0, 0.0, 1.0, 1.0)]), positive_margin)  # discipline-ok(R5): probe face geometry margin
        self.assertEqual(face.judge_edge([(0.5, 2), (0.6, 1)]), "pass")
        self.assertEqual(face.judge_edge([(0.5, 1)]), "fail")
        self.assertEqual(face.judge_near([(0.01, 1)]), "pass")
        self.assertEqual(face.judge_near([(0.3, 1)]), "fail")
        self.assertEqual(face.judge_lowlight([("dark", 2, 2)]), "pass")
        self.assertEqual(face.judge_lowlight([("noise", 3, 2)]), "fail")
        self.assertEqual(face.judge_edge_floor([(160, 2), (20, 1)]), "pass")
        self.assertEqual(face.judge_edge_floor([(90, 1)]), "fail")

    def test_installer_finderinfo_read_modify_write_preserves_existing_icon_bits(self):
        from tools import apply_installer_icon as icon
        class FakeLib:
            def __init__(self, blob):
                self.blob = bytearray(blob)
            def getxattr(self, *_args):
                buf = _args[2]
                ctypes.memmove(buf, bytes(self.blob), len(self.blob))
                return len(self.blob)
            def setxattr(self, _path, _name, buf, size, *_args):
                self.blob = bytearray(ctypes.string_at(buf, size))
                return 0
        import ctypes
        original = icon._LIBC  # discipline-ok(R5): preserve private native shim for controlled FinderInfo fixture
        self.addCleanup(setattr, icon, "_LIBC", original)
        fake = FakeLib(b"\x00" * 8 + (icon.FLAG_HAS_CUSTOM_ICON).to_bytes(2, "big") + b"\x00" * 22)
        icon._LIBC = fake  # discipline-ok(R5): inject deterministic native xattr shim without filesystem access
        path = Path("/tmp/fixture.command")
        self.assertEqual(icon.finder_flags(path), icon.FLAG_HAS_CUSTOM_ICON)
        icon.hide_extension(path)
        expected_hidden_flags = icon.FLAG_HAS_CUSTOM_ICON | icon.FLAG_HIDE_EXTENSION
        self.assertEqual(icon.finder_flags(path), expected_hidden_flags)
        self.assertEqual(icon.volume_displayed_name("一键安装.command"), "一键安装")
        self.assertEqual(icon.volume_displayed_name("README"), "README")
        with mock.patch.object(icon, "displayed_name", return_value="fixture"):
            self.assertTrue(icon.extension_hidden(Path("fixture.command")))

    def test_power_and_performance_helpers_reject_unhealthy_workloads_and_empty_pixels(self):
        from tools import performance_audit as perf
        from tools import power_profile as power
        healthy = {"window_visible": True, "first_frame_painted": True, "net": "mock",
                   "has_quote": True, "minute_points": 1, "poll_fail": 0, "poll_state": 0,
                   "vary": True, "seconds": 2, "measurement_counts": {"apply_quote": 2, "anim_tick": 10, "paint": 10}}
        self.assertEqual(power.workload_problems(healthy), [])
        unhealthy = dict(healthy, first_frame_painted=False)
        self.assertTrue(power.workload_problems(unhealthy))
        self.assertIn("Benchmark", power.mock_response("https://qt.gtimg.cn/q=sh600519", 1, False, power.ANCHOR["off"]))
        with tempfile.TemporaryDirectory(prefix="sf-task5-config-") as directory:
            source = Path(directory) / "source.json"
            source.write_text(json.dumps({"code": "sh600519", "x": 1, "secret": True}), encoding="utf-8")
            target = power.prepare_probe_config(directory, str(source))
            saved = json.loads(Path(target).read_text())
            self.assertEqual(saved["code"], "sh600519")
            self.assertFalse(saved.get("face_guard", True))
        class EmptyImage:
            def constBits(self):
                return None
        with self.assertRaisesRegex(OSError, "没有可读取"):
            perf.fingerprint_sha256(EmptyImage(), "empty")

    def test_pyobjc_static_scanner_and_comparison_keep_unregistered_and_mismatched_shapes_red(self):
        from tools import pyobjc_sig_check as scanner
        with tempfile.TemporaryDirectory(prefix="sf-task5-pyobjc-") as directory:
            root = Path(directory)
            (root / "product.py").write_text(
                "from Foundation import NSObject\n\nclass Delegate(NSObject):\n    def foo_(self, value):\n        return value\n", encoding="utf-8")
            found = scanner.scan_objc_classes(root)
            self.assertEqual(found["product.Delegate"], ["foo:"])
            self.assertTrue(scanner.completeness_errors(found))
            pairs = scanner.scan_pyobjc_symbols(root)
            self.assertIn(("Foundation", "NSObject"), pairs)
        self.assertTrue(scanner.compare({"real": {"x#s:": ["i"]}, "auth": {"x#s:": ["f"]}}))
        self.assertTrue(scanner.compare({"real": {}, "auth": {"x#s:": ["f"]}}))

    def test_bottom_gap_cli_rejects_unknown_arguments_without_rendering(self):
        from tools import verify_bottom_gap_px as oracle
        errors = io.StringIO()
        with mock.patch.object(oracle, "main") as render, contextlib.redirect_stderr(errors):
            self.assertEqual(oracle.cli(["--unexpected"]), 2)
        render.assert_not_called()
        self.assertIn("用法", errors.getvalue())

    def test_bottom_gap_cli_runs_selftest_without_rendering(self):
        from tools import verify_bottom_gap_px as oracle
        with mock.patch.object(oracle, "self_test", return_value=0) as selftest, \
                mock.patch.object(oracle, "main") as render:
            self.assertEqual(oracle.cli(["--self-test"]), 0)
        selftest.assert_called_once_with()
        render.assert_not_called()

    def test_bottom_gap_cli_runs_render_entry_when_no_arguments(self):
        from tools import verify_bottom_gap_px as oracle
        with mock.patch.object(oracle, "main", return_value=0) as render:
            self.assertEqual(oracle.cli([]), 0)
        render.assert_called_once_with()

    def test_bottom_gap_script_entrypoint_runs_selftest_before_importing_rendering_modules(self):
        script = ROOT / "tools" / "verify_bottom_gap_px.py"
        saved = {name: sys.modules.pop(name, None)
                 for name in ("sf_ui_render", "stock_float_window")}
        try:
            with mock.patch.object(sys, "argv", [str(script), "--self-test"]):
                with self.assertRaises(SystemExit) as caught:
                    runpy.run_path(str(script), run_name="__main__")
        finally:
            for name, module in saved.items():
                if module is not None:
                    sys.modules[name] = module
        self.assertEqual(caught.exception.code, 0)

    def test_bottom_gap_selftest_rejects_unknown_arguments(self):
        script = ROOT / "tools" / "verify_bottom_gap_px.py"
        result = subprocess.run(
            [sys.executable, str(script), "--self-test", "--unexpected"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_native_and_popup_entrypoints_fail_closed_before_touching_windowserver(self):
        from tools import native_glass_probe as native
        from tools import popup_material_probe as popup
        with mock.patch.object(sys, "argv", ["native_glass_probe", "--out", "/tmp/task5-native", "--continuous-control", "hide"]):
            with self.assertRaises(SystemExit):
                native.main()
        with self.assertRaises(ValueError):
            popup.sample_surface(type("Image", (), {"isNull": lambda self: True})(), 0, 0, 10, 10, 1)


class CandidateInstallBoundaryCoverage(SFCase):
    """Task 3 characterization for candidate/install guards using temporary fixtures only."""

    def test_candidate_tool_rejects_external_side_effects_before_real_commands(self):
        from tools import verify_candidate_delivery as delivery

        with tempfile.TemporaryDirectory(prefix="sf-task3-candidate-") as directory:
            root = Path(directory)
            app = root / "Skyrocket.app"
            archive = root / "candidate.dmg"
            out = root / "report.json"
            old = root / "old.app"
            exe = app / "Contents" / "MacOS" / "Skyrocket"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fixture")
            (app / "Contents" / "Info.plist").write_bytes(__import__("plistlib").dumps({
                "CFBundleExecutable": "Skyrocket",
                "CFBundleIdentifier": "com.skyrocket.app",
                "CFBundleShortVersionString": "candidate",
            }))
            archive.write_bytes(b"not-a-zip")
            old.mkdir()
            expected_rejection_exit = 1
            with mock.patch.object(delivery, "run", side_effect=AssertionError("external command ran")), \
                    mock.patch.object(delivery.subprocess, "Popen", side_effect=AssertionError("app launched")):
                self.assertEqual(delivery.verify(app, archive, out, old), expected_rejection_exit)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertFalse(report["verified"])
            self.assertIn("--zip", report["error"])

    def test_feature_gate_checks_real_temp_resource_before_bytecode_dispatch(self):
        from tools import release_feature_check as feature

        with tempfile.TemporaryDirectory(prefix="sf-task3-feature-") as directory:
            root = Path(directory)
            app = root / "Candidate.app"
            checks = root / "checks.txt"
            resource = app / "Contents" / "Resources" / "helper.sh"
            resource.parent.mkdir(parents=True)
            resource.write_text("new marker only\n", encoding="utf-8")
            checks.write_text(
                "version 9.9.9\n"
                "checkfile Contents/Resources/helper.sh::new marker\n"
                "forbidfile Contents/Resources/helper.sh::old marker\n",
                encoding="utf-8",
            )
            with mock.patch.object(feature, "current_version", return_value="9.9.9"), \
                    mock.patch.object(feature, "newness_problems", return_value=[]), \
                    mock.patch.object(feature.VD, "main", side_effect=AssertionError("no bytecode checks")):
                self.assertEqual(feature.main([str(app), "--checks", str(checks)]), 0)
            resource.write_text("new marker old marker\n", encoding="utf-8")
            with mock.patch.object(feature, "current_version", return_value="9.9.9"), \
                    mock.patch.object(feature, "newness_problems", return_value=[]), \
                    mock.patch.object(feature.VD, "main", side_effect=AssertionError("no bytecode checks")):
                self.assertEqual(feature.main([str(app), "--checks", str(checks)]), 1)

    def test_bundle_and_const_tools_fail_closed_for_temporary_malformed_artifacts(self):
        from tools import verify_bundle_consts as consts
        from tools import verify_dmg_pyz as pyz

        with tempfile.TemporaryDirectory(prefix="sf-task3-bundle-") as directory:
            root = Path(directory)
            app = root / "Candidate.app"
            contents = app / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "Info.plist").write_bytes(b"not a plist")
            with self.assertRaises(SystemExit):
                pyz.read_info_plist(app)
            with self.assertRaises(SystemExit):
                consts.bundle_executable(app)

            info = {"CFBundleExecutable": "Candidate"}
            (contents / "Info.plist").write_bytes(__import__("plistlib").dumps(info))
            exe = contents / "MacOS" / "Candidate"
            exe.write_bytes(b"not a pyinstaller archive")
            with self.assertRaises(__import__("PyInstaller.archive.readers", fromlist=["ArchiveReadError"]).ArchiveReadError):
                pyz.Bundle(app)

    def test_version_gate_and_smoke_fail_closed_with_temp_home(self):
        from tools import dist_version_check as version_check
        from tools import smoke_frozen_app as smoke

        with tempfile.TemporaryDirectory(prefix="sf-task3-smoke-") as directory:
            root = Path(directory)
            app = root / "Candidate.app"
            plist = app / "Contents" / "Info.plist"
            plist.parent.mkdir(parents=True)
            fixture_version = VERSION
            mismatched_version = fixture_version.rsplit(".", 1)[0] + ".8"
            plist.write_bytes(__import__("plistlib").dumps({"CFBundleShortVersionString": f" {fixture_version} "}))
            self.assertTrue(version_check.dist_version_ok(app, fixture_version))
            self.assertEqual(version_check.main([str(app), mismatched_version]), 1)
            self.assertEqual(version_check.main([]), 2)

            missing_rc, missing_report = smoke.run_smoke(app)
            self.assertEqual((missing_rc, missing_report), (2, {}))

            home = root / "isolated-home"
            (home / "last_failures.json").parent.mkdir(parents=True)
            (home / "last_failures.json").write_text("not-json", encoding="utf-8")
            self.assertEqual(smoke._read_last_failures(home), {"_parse_error": True})  # discipline-ok(R5): verify smoke fail-closed parsing of its private failure artifact
            self.assertFalse(home.exists() and (home / "debug.log").exists())

    def test_in_process_mutation_judges_cover_version_pyz_feature_and_smoke_tools(self):
        from tools import dist_version_check as version_check
        from tools import release_feature_check as feature
        from tools import smoke_frozen_app as smoke
        from tools import verify_dmg_pyz as pyz

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(version_check.self_test(), 0)
            self.assertEqual(feature.self_test(), 0)
            self.assertEqual(pyz.self_test(), 0)
            self.assertEqual(smoke.self_test(), 0)

    def test_temporary_bundle_readers_cover_pyz_and_constant_entry_paths(self):
        from tools import verify_bundle_consts as consts
        from tools import verify_dmg_pyz as pyz

        class Archive:
            toc = {"PYZ-00.pyz"}

            def extract(self, name):
                self_name = name
                return b"fixture-pyz" if self_name.startswith("PYZ") else compile("VALUE = 1", "<entry>", "exec")

        class Pyz:
            toc = {"fixture_module": object()}

            def __init__(self, _path):
                pass

            def extract(self, _name):
                return compile("VALUE = 1", "<fixture>", "exec")

        with tempfile.TemporaryDirectory(prefix="sf-task3-readers-") as directory:
            root = Path(directory)
            app = root / "Candidate.app"
            exe = app / "Contents" / "MacOS" / "Candidate"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fixture")
            (app / "Contents" / "Info.plist").write_bytes(__import__("plistlib").dumps({
                "CFBundleExecutable": "Candidate",
                "CFBundleShortVersionString": "9.9.9",
            }))
            with mock.patch.object(pyz, "CArchiveReader", return_value=Archive()), \
                    mock.patch.object(pyz, "ZlibArchiveReader", Pyz):
                bundle = pyz.Bundle(app)
                try:
                    self.assertIn("fixture_module", bundle.entries())
                    self.assertIsNotNone(bundle.code("fixture_module"))
                    self.assertIs(bundle.code("fixture_module"), bundle.code("fixture_module"))
                finally:
                    bundle.dispose()

            with mock.patch.object(consts, "CArchiveReader", return_value=Archive()):
                extracted = consts.extract_pyz(exe)
            try:
                self.assertEqual(extracted.read_bytes(), b"fixture-pyz")
            finally:
                __import__("shutil").rmtree(extracted.parent, ignore_errors=True)

    def test_install_route_cli_refuses_unknown_and_all_skipped_without_external_actions(self):
        from tools import verify_install_paths as install_paths

        with tempfile.TemporaryDirectory(prefix="sf-task3-routes-") as directory:
            root = Path(directory)
            with mock.patch.object(install_paths.tempfile, "mkdtemp", return_value=str(root)), \
                    mock.patch.object(install_paths, "clear_immutable"), \
                    mock.patch.object(install_paths.shutil, "rmtree"):
                with mock.patch.object(install_paths.sys, "argv", ["tool", "--bad"]):
                    self.assertEqual(install_paths.main(), 2)
                with mock.patch.object(install_paths, "ROUTES", (("fixture", "no_fixture"),)), \
                        mock.patch.object(install_paths, "route_callable", return_value=lambda _work: (_ for _ in ()).throw(install_paths.NoFixture("fixture missing"))), \
                        mock.patch.object(install_paths.sys, "argv", ["tool"]):
                    self.assertEqual(install_paths.main(), 1)


class QualityEvidenceBoundaryCoverage(SFCase):
    """Characterization probes for quality receipts and candidate policy failures."""

    def test_receipt_rejects_missing_corrupt_expired_and_changed_identity(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-quality-receipt-") as directory:
            root = Path(directory)
            (root / "probe.py").write_text("fixture\n", encoding="utf-8")
            receipt_path = root / "receipt.json"
            receipt_path.write_text("{}", encoding="utf-8")
            for mutation, expected in (
                    ({"machine": None}, "执行设备信息缺失"),
                    ({"source_end": "different"}, "源码已变"),
                    ({"level": 99}, "测试层级"),
                    ({"ended_at": "not-a-time"}, "执行时间无效"),
                    ({"log": "../outside.log"}, "执行日志路径无效")):
                with self.subTest(mutation=mutation):
                    receipt = {
                        "schema_version": 1,
                        "producer": "quality_evidence.run",
                        "argv": ["/usr/bin/true"],
                        "machine": {"system": "Darwin", "release": "fixture",
                                    "architecture": "arm64", "device_id": "fixture"},
                        "exit_code": 0,
                        "stable": True,
                        "source_start": "source",
                        "source_end": "source",
                        "workspace_stable": True,
                        "workspace_start": "workspace",
                        "workspace_end": "workspace",
                        "timed_out": False,
                        "level": 1,
                        "started_at": "2026-11-30T12:00:00+00:00",
                        "ended_at": "2026-11-30T12:01:00+00:00",
                        "log": "command.log",
                        "log_sha256": "0" * 64,
                    }
                    receipt.update(mutation)
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    errors = quality_evidence.check_receipt(receipt_path, "source")
                    self.assertTrue(any(expected in item for item in errors), errors)

    def test_verify_reports_absolute_symlink_and_missing_receipts_without_external_actions(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-quality-verify-") as directory:
            base = Path(directory)
            record = quality_evidence.template()
            record.update({
                "intent": "receipt boundary fixture",
                "scope": ["tools/quality_evidence.py"],
                "acceptance": ["receipt is bound"],
                "acceptance_map": [{"acceptance": "receipt is bound", "evidence_index": 0}],
                "verification_evidence": [{"command": "/usr/bin/true", "exit_code": 0,
                                             "receipt": "missing.json"}],
            })
            with mock.patch.object(quality_evidence, "source_snapshot",
                                   return_value={"fingerprint": "source"}), \
                    mock.patch.object(quality_evidence, "impact",
                                       return_value={"unmapped_changes": []}), \
                    mock.patch.object(quality_evidence, "manifest",
                                       side_effect=ValueError("fixture manifest failure")):
                errors = quality_evidence.verify(
                    base, record, base, base / "manifest.json")
            self.assertTrue(any("missing.json" in item for item in errors), errors)
            self.assertTrue(any("manifest" in item for item in errors), errors)
            for value in ("/tmp/receipt.json", "../receipt.json", ""):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    quality_evidence.resolve_reference(base, value)
            target = base.parent / "target.json"
            target.write_text("{}", encoding="utf-8")
            (base / "link").symlink_to(target)
            with self.assertRaises(ValueError):
                quality_evidence.resolve_reference(base, "link")

    def test_candidate_policy_reports_missing_qualification_and_artifact_roles(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-quality-policy-") as directory:
            root = Path(directory)
            record = quality_evidence.template()
            record.update({"status": "release_candidate"})
            record.pop("release_qualification")
            record.pop("release_artifacts")
            with mock.patch.object(quality_evidence, "verify", return_value=[]):
                errors = quality_evidence.verify_release_candidate(
                    root, record, root, root / "manifest.json")
            self.assertTrue(any("release_qualification" in item for item in errors), errors)
            self.assertTrue(any("release_artifacts" in item for item in errors), errors)
            self.assertTrue(any("正式产物角色缺失" in item for item in errors), errors)

    def test_published_ledger_transition_rejects_bad_lock_and_accepts_exact_transition(self):
        with tempfile.TemporaryDirectory(prefix="sf-final-quality-ledger-") as directory:
            root = Path(directory)
            ledger = root / "tools" / "release_sequence_ledger.json"
            ledger.parent.mkdir()
            payload = {"releases": [{"version": VERSION, "sequence": 1, "status": "allocated"}]}
            ledger.write_text(json.dumps(payload), encoding="utf-8")
            lock = root / "tools" / "release_sequence_ledger.json.lock"
            lock.write_text("busy", encoding="utf-8")
            self.assertEqual(set(), quality_evidence.published_ledger_transition(root, VERSION, 1))
            lock.write_text("", encoding="utf-8")
            current = {"releases": [{"version": VERSION, "sequence": 1, "status": "published"}]}
            ledger.write_text(json.dumps(current), encoding="utf-8")
            with mock.patch.object(quality_evidence, "_git", return_value=json.dumps(payload)):
                self.assertEqual({"tools/release_sequence_ledger.json",
                                  "tools/release_sequence_ledger.json.lock"},
                                 quality_evidence.published_ledger_transition(root, VERSION, 1))


class Task4ExternalReadbackCoverage(SFCase):
    """Task 4 local-only coverage for release readers and immutable boundaries."""

    def test_public_history_rejects_missing_blob_content_without_following_more_pages(self):
        calls = []

        def api(path):
            calls.append(path)
            if path == "git/commits/tip":
                return {"sha": "tip", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
            if path.startswith("git/trees/"):
                return {"tree": [{"path": "README.md", "type": "blob", "sha": "blob"}], "truncated": False}
            if path == "git/blobs/blob":
                return {"encoding": "base64"}
            raise AssertionError(path)

        with mock.patch.object(public_release, "github_api_json", side_effect=api), \
                self.assertRaisesRegex(ValueError, "invalid"):
            public_release.audit_public_history_api("tip", "/private-home")
        self.assertEqual(calls, ["git/commits/tip", "git/trees/tree?recursive=1", "git/blobs/blob"])

    def test_public_source_readback_rejects_tree_without_entries_before_blob_fetch(self):
        calls = []

        def api(path):
            calls.append(path)
            if path == "git/ref/heads/public-source":
                return {"object": {"sha": "tip"}}
            if path == "git/commits/tip":
                return {"sha": "tip", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
            if path.startswith("git/trees/"):
                return {"truncated": False}
            raise AssertionError(path)

        with mock.patch.object(public_release, "github_api_json", side_effect=api), \
                self.assertRaisesRegex(ValueError, "invalid"):
            public_release.audit_public_history_api("tip", "/private-home")
        self.assertNotIn("git/blobs/", " ".join(calls))

    def test_manifest_readback_rejects_invalid_json_without_marking_release_live(self):
        with mock.patch.object(publisher, "_fetch_manifest_bytes", return_value=b"not-json"), \
                mock.patch.object(publisher, "read_contents_main", side_effect=AssertionError("write/read API called")):
            with self.assertRaises((ValueError, json.JSONDecodeError, SystemExit)):
                publisher.verify_live_manifest("offline-token", VERSION, b"not-json")

    def test_ota_resume_unknown_remote_never_calls_next_operation(self):
        with tempfile.TemporaryDirectory(prefix="sf-task4-ota-") as directory:
            store = ota_protocol.OtaReceiptStore(Path(directory) / "receipt.json",
                                                   {"id": "REL-0123456789ab", "digest": "a" * 64},
                                                   "b" * 64)
            store.begin("zip_upload_or_reuse", "archive.zip", ["upload"], "upload")
            store.finish("zip_upload_or_reuse", candidate_bytes=b"candidate")
            performed = []
            with self.assertRaisesRegex(ValueError, "unknown"):
                ota_protocol.resume_ota_substep(
                    {"id": "REL-0123456789ab", "digest": "a" * 64},
                    {"digest": "b" * 64, "zip": b"candidate"}, store,
                    remote_reader=lambda _step: (_ for _ in ()).throw(TimeoutError("offline")),
                    perform=performed.append,
                )
            self.assertEqual(performed, [])

    def test_desktop_sync_refresh_refuses_bad_manifest_without_mutating_document(self):
        with tempfile.TemporaryDirectory(prefix="sf-task4-desktop-") as directory:
            root = Path(directory)
            folder, repo = desktop_folder_sync.make_fixture(root)
            document = folder / "notes.md"
            before = document.read_bytes()
            desktop_folder_sync.edit_manifest(folder, version="wrong")
            self.assertEqual(desktop_folder_sync.refresh(folder, desktop_folder_sync.VER, repo, [], root / "backup"), 1)
            self.assertEqual(document.read_bytes(), before)

    def test_reuse_uploaded_archive_requires_exact_remote_bytes_and_skips_upload(self):
        archive = Path(tempfile.mkdtemp(prefix="sf-task4-archive-")) / "Skyrocket-9.9.9-macos.zip"
        self.addCleanup(lambda: shutil.rmtree(archive.parent, ignore_errors=True))
        archive.write_bytes(b"candidate")
        release = {"assets": [{"name": archive.name, "size": len(b"candidate"), "id": 7}]}
        with mock.patch.object(publisher, "download_asset", return_value=b"candidate") as download, \
                mock.patch.object(publisher, "request", side_effect=AssertionError("must not upload")):
            self.assertEqual(publisher.reuse_uploaded_archive("token", release, archive, b"candidate")["id"], 7)
        download.assert_called_once()
        with mock.patch.object(publisher, "download_asset", return_value=b"different"):
            with self.assertRaisesRegex(SystemExit, "字节不同"):
                publisher.reuse_uploaded_archive("token", release, archive, b"candidate")

    def test_manifest_pointer_write_rejects_changed_readback_before_legacy_asset(self):
        with mock.patch.object(publisher, "request") as request, \
                mock.patch.object(publisher, "read_contents_main", return_value={
                    "content": __import__("base64").b64encode(b"different").decode(),
                }):
            with self.assertRaisesRegex(SystemExit, "原始字节不一致"):
                publisher.publish_manifest_pointer("token", b"candidate", expected_sha="sha")
        request.assert_called_once()

    def test_ci_readback_requires_a_complete_public_branch_run_and_both_jobs(self):
        run = {"id": 1, "run_number": 3, "head_sha": "tip", "head_branch": "public-source",
               "status": "completed", "conclusion": "success"}
        with mock.patch.object(release_readback, "api", side_effect=[
                {"workflow_runs": [run]}, {"jobs": [{"name": "test-offscreen", "conclusion": "success"}]}
        ]):
            with self.assertRaisesRegex(ValueError, "两项任务"):
                release_readback.check_ci("tip")

    def test_public_history_api_rejects_truncated_tree_before_blob_requests(self):
        calls = []

        def api(path):
            calls.append(path)
            if path == "git/commits/tip":
                return {"sha": "tip", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
            return {"tree": [], "truncated": True}

        with mock.patch.object(public_release, "github_api_json", side_effect=api), \
                self.assertRaisesRegex(ValueError, "truncated"):
            public_release.audit_public_history_api("tip", "/private-home")
        self.assertEqual(calls, ["git/commits/tip", "git/trees/tree?recursive=1"])
