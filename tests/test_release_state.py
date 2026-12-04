"""临时 Git 仓库中的阶段/失效判断；夹具资格不冒充正式关卡通过。"""
import contextlib
import copy
import datetime as dt
import io
import json
import os
import plistlib
import runpy
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import mock  # discipline-ok(R5): state transition tests inject gate/evidence seams without external release actions

from tests._base import SFCase
from tools import release_state as release
from tools import release_resume as resume


class ReleaseStateCase(SFCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory(prefix="sf_release_state_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "build/state.json"
        self.env = release.gate_stamp.git_env()
        self.env.update(GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test")
        self.git("init", "-q")
        for name in release.DOCS:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        (self.root / "x.py").write_text("value = 1\n")
        (self.root / ".gitignore").write_text("build/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.version = "9.9.9"
        self.console = contextlib.redirect_stdout(io.StringIO())
        self.console.__enter__()
        self.addCleanup(self.console.__exit__, None, None, None)
        release.init_state(self.root, self.state, self.version)
        self.app = self.root / "build/Skyrocket.app"
        (self.app / "Contents").mkdir(parents=True)
        (self.app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleShortVersionString": self.version,
        }))
        (self.app / "payload").write_bytes(b"candidate")
        self.dmg = self.root / "build/candidate.dmg"
        self.dmg.write_bytes(b"dmg")
        self.archive = self.root / "build/candidate.zip"
        self.archive.write_bytes(b"archive")
        self.ota = self.root / "build/manifest.json"
        self.ota.write_text(json.dumps({"version": self.version, "archive": {
            "sha256": release.evidence.sha256_file(self.archive), "size": self.archive.stat().st_size}}))

    def test_explicit_frozen_readback_accepts_maintenance_but_rejects_changed_evidence(self):
        from tools import release_readback
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            self.begin_bound_candidate(record)
        (self.root / "x.py").write_text("value = 2\n")
        self.git("add", "x.py")
        self.git("commit", "-qm", "maintenance fixture")
        with self.assertRaises(ValueError):
            release_readback.validate_readback_state(self.root, self.state, frozen=False)
        result = release_readback.validate_readback_state(self.root, self.state, frozen=True)
        self.assertEqual(result["stage"], "released_pending_acceptance")
        self.archive.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            release_readback.validate_readback_state(self.root, self.state, frozen=True)

    def test_explicit_frozen_readback_rejects_changed_bound_quality(self):
        from tools import release_readback
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            self.begin_bound_candidate(record)
        record.write_text("tampered")
        with self.assertRaises(ValueError):
            release_readback.validate_readback_state(self.root, self.state, frozen=True)

    def test_explicit_frozen_readback_rejects_state_identity_drift(self):
        from tools import release_readback
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            self.begin_bound_candidate(record)
        original = json.loads(self.state.read_text())
        changes = (("source", "head", "wrong"), ("source", "gate_fingerprint", "wrong"),
                   ("source", "gate_input_count", -1),
                   (None, "version", "wrong"), (None, "generation", -1),
                   ("candidate_identity", "candidate_generation", -1))
        for group, key, value in changes:
            with self.subTest(group=group, key=key):
                changed = json.loads(json.dumps(original))
                (changed[group] if group else changed)[key] = value
                release.release_anchor.write_atomic(self.state, changed)
                with self.assertRaises(ValueError):
                    release_readback.validate_readback_state(self.root, self.state, frozen=True)
        release.release_anchor.write_atomic(self.state, original)

    def test_finish_can_use_explicit_frozen_identity_after_maintenance_commit(self):
        state = self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        value = json.loads(complete.read_text())
        value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        (self.root / "maintenance.py").write_text("maintenance = True\n")
        self.git("add", "maintenance.py")
        self.git("commit", "-qm", "maintenance after published candidate")
        with mock.patch.object(release, "validate", side_effect=ValueError("current source drift")):
            with self.assertRaises(ValueError):
                release.finish(self.root, self.state, complete, readback, walkthrough, frozen=False)
        with mock.patch.object(release, "validate", side_effect=ValueError("current source drift")):
            result = release.finish(self.root, self.state, complete, readback, walkthrough, frozen=True)
        self.assertEqual(result["stage"], "complete")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], env=self.env, check=True,
                              capture_output=True, text=True)

    def public_snapshot_receipt(self, *, status="passed", path=None, state=None, **extra):
        state = state or release.validate(self.root, self.state, "source_open")
        anchor = release.release_anchor.load_anchor(Path(state["anchor_path"]), root=self.root)
        path = path or self.root / "build/public-snapshot-receipt.json"
        log = path.with_suffix(".log")
        log.write_text("snapshot log\n", encoding="utf-8")
        import public_release

        snapshot_tree = self.git("rev-parse", "HEAD").stdout.strip()
        value = {
            "schema_version": 1,
            "status": status,
            "anchor_id": anchor["anchor_id"],
            "anchor_digest": release.release_anchor.anchor_digest(anchor),
            "source_identity": anchor["source_identity"],
            "snapshot_tree_token": snapshot_tree,
            "snapshot_path": str(self.root),
            "export_policy_token": public_release._snapshot_export_policy_token(),  # discipline-ok(R5): fixture receipt must use the internal policy-token seam
            "argv": ["./run_tests.sh"],
            "environment": {"required": {"SF_PUBLIC_REGRESSION": "1", "QT_QPA_PLATFORM": "offscreen"},
                            "scrubbed": ["SF_GUARD_PROBE"], "git_prefix_excluded": True, "forwarded": {}},
            "log_path": str(log),
            "log_sha256": release.evidence.sha256_file(log),
            "started_at": "2026-11-27T00:00:00+00:00",
            "ended_at": "2026-11-27T00:00:01+00:00",
            "exit_code": 0 if status == "passed" else 1,
            "inflight": False,
        }
        value.update(extra)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def qualify(self):
        return self.qualify_with_receipt(self.public_snapshot_receipt())

    def qualify_with_receipt(self, receipt):
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]):
            return release.qualify_source(self.root, self.state, receipt)

    def candidate(self):
        self.qualify()
        return release.make_candidate(self.root, self.state, self.version, self.app, self.dmg,
                                      self.archive, self.ota)

    def record(self, complete=False):
        path = self.root / ("build/complete.json" if complete else "build/quality.json")
        state = release.validate(self.root, self.state)
        roles = {}
        for role, item in state["artifacts"].items():
            artifact = Path(item["path"])
            roles[role] = {"path": str(artifact.relative_to(path.parent)),
                           **{key: item[key] for key in ("sha256", "entries", "kind", "content_sha256")
                              if key in item}}
        value = {"release_artifacts": {"version": self.version, "roles": roles},
                 "release_qualification": {"stage": "complete" if complete else "pre_release"}}
        path.write_text(json.dumps(value))
        path.with_suffix(".manifest.json").write_text("{}")
        return path

    def begin_bound_candidate(self, record):
        state = release.validate(self.root, self.state, "candidate_ready")
        receipt = self.root / "build/candidate-freeze-receipt.json"
        receipt.write_text("fixture", encoding="utf-8")
        quality_ref, frozen_ref = release.reference(record), release.reference(receipt)
        state["observations"].update(candidate_quality=quality_ref, candidate_frozen=frozen_ref)
        release.release_anchor.write_atomic(self.state, state)
        with mock.patch.object(release, "candidate_evidence", return_value=(quality_ref, frozen_ref)):
            return release.begin_publish(self.root, self.state, record)

    def acceptance_value(self, state):
        source_zip = self.root / "build/source.zip"
        source_zip.write_bytes(b"source archive fixture")
        sums = self.root / "build/SHA256SUMS.txt"
        sums.write_bytes(b"checksum fixture")
        public = self.root / "build/publication.json"
        public.write_text(json.dumps({"source": state["source"], "version": state["version"],
                          "public_commit": "public-fixture", "source_zip": release.reference(source_zip),
                          "checksums": release.reference(sums)}))
        folder = self.root / "build/downloads"
        folder.mkdir(exist_ok=True)
        files = {}
        for name, original in ((self.archive.name, self.archive), (self.dmg.name, self.dmg),
                               ("online-manifest.json", self.ota), (source_zip.name, source_zip), (sums.name, sums)):
            target = folder / name
            target.write_bytes(original.read_bytes())
            files[name] = release.reference(target)
        value = {key: state[key] for key in ("version", "source", "artifacts")}
        value.update(verified=True, generated_at=state["updated_at"], publication=release.reference(public),
                     downloaded_files=files, checks={name: {"status": "passed"} for name in
                     ("ota_manifest", "zip", "dmg", "public_source", "checksums", "public_ci", "final_startup")})
        value["checks"]["public_source"]["observation"] = {"commit": "public-fixture"}
        value["checks"]["public_ci"]["observation"] = {"head_sha": "public-fixture"}
        return value

    def walkthrough(self, state, *, passed=True, same_app=True):
        walked = self.app if same_app else self.root / "build/other.app"
        if not walked.exists():
            walked.mkdir()
            (walked / "payload").write_bytes(b"other")
        path = self.root / "build/click-result.json"
        path.write_text(json.dumps({
            "app": str(walked), "version": self.version,
            "summary": {"ok": passed, "ran": 6, "passed": 6 if passed else 5,
                        "failed": 0 if passed else 1, "skipped": 0},
            "user_data": {"ok": passed, "changed": [] if passed else ["config.json"]},
        }))
        return path

    def test_released_pending_resume_identity_keeps_frozen_anchor_when_head_advances(self):
        state = self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        anchor = release.release_anchor.load_anchor(Path(pending["anchor_path"]), root=self.root)

        (self.root / "post-publication.py").write_text("post = True\n")
        self.git("add", ".")
        self.git("commit", "-qm", "advance after publication")

        identity = resume.resume_identity(self.root, self.state, pending)
        self.assertEqual(identity["anchor_id"], anchor["anchor_id"])
        self.assertEqual(identity["anchor_digest"], release.release_anchor.anchor_digest(anchor))
        self.assertEqual(identity["candidate_digest"], pending["candidate_identity"]["candidate_digest"])
        self.assertEqual(identity["frozen_commit"], pending["source"]["head"])

    def test_released_pending_resume_identity_rejects_candidate_artifact_drift(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        self.archive.write_bytes(b"drifted after pending")

        with self.assertRaisesRegex(ValueError, "candidate|artifact|drift|产物|漂移"):
            resume.resume_identity(self.root, self.state, pending)

    def test_source_qualification_requires_current_successful_public_snapshot_receipt(self):
        with self.assertRaisesRegex(ValueError, "公开快照"):
            release.qualify_source(self.root, self.state)

        failed = self.public_snapshot_receipt(status="failed")
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]), \
                self.assertRaisesRegex(ValueError, "公开快照"):
            self.qualify_with_receipt(failed)

        passed = self.public_snapshot_receipt()
        qualified = self.qualify_with_receipt(passed)
        self.assertEqual(qualified["stage"], "source_qualified")
        self.assertEqual(qualified["observations"]["public_snapshot"]["path"], str(passed.resolve()))

    def test_source_qualification_rejects_incomplete_or_drifted_snapshot_receipts(self):
        cases = (
            ({"snapshot_tree_token": {}}, "快照树"),
            ({"snapshot_tree_token": "b" * 40}, "快照.*树"),
            ({"snapshot_path": str(self.root / "build/missing-snapshot")}, "快照目录"),
            ({"export_policy_token": ""}, "导出策略"),
            ({"export_policy_token": "changed-policy"}, "导出策略"),
            ({"argv": []}, "argv"),
            ({"inflight": True}, "inflight"),
            ({"exit_code": 1}, "退出码"),
            ({"log_sha256": "b" * 64}, "日志"),
            ({"log_path": str(self.root / "build/missing.log")}, "日志"),
        )
        original_state = self.state.read_bytes()
        for extra, message in cases:
            self.state.write_bytes(original_state)
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.qualify_with_receipt(self.public_snapshot_receipt(**extra))
        self.state.write_bytes(original_state)
        self.assertEqual(release.validate(self.root, self.state)["stage"], "source_open")

    def test_public_snapshot_receipt_bound_to_anchor_cannot_be_reused_after_anchor_drift(self):
        receipt = self.public_snapshot_receipt()
        state = release.validate(self.root, self.state, "source_open")
        anchor = release.release_anchor.load_anchor(Path(state["anchor_path"]), root=self.root)
        changed = copy.deepcopy(anchor)
        changed["source_identity"] = copy.deepcopy(changed["source_identity"])
        changed["source_identity"]["head"] = "changed-anchor-source"
        release.release_anchor.write_atomic(Path(state["anchor_path"]), changed)
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]), \
                self.assertRaisesRegex(ValueError, "锚点|anchor|源码身份|公开快照"):
            release.qualify_source(self.root, self.state, receipt)

    def test_concurrent_initialization_same_state_path_has_one_winner(self):
        import concurrent.futures

        def initialize():
            try:
                return release.init_state(self.root, self.state.with_name("concurrent-state.json"), self.version)
            except (FileExistsError, ValueError):
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: initialize(), range(2)))
        self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual(json.loads((self.state.parent / "concurrent-state.json").read_text())["generation"], 0)

    def test_public_advance_cannot_bypass_source_qualification(self):
        before = self.state.read_bytes()

        with self.assertRaisesRegex(ValueError, "qualify_source|资格"):
            release.advance(self.root, self.state, "source_open", 0, "source_qualified")

        self.assertEqual(self.state.read_bytes(), before)

    def test_legacy_report_preserves_each_recorded_stage_after_source_changes(self):
        legacy = json.loads(self.state.read_text(encoding="utf-8"))
        for field in ("anchor_id", "anchor_path", "anchor_digest", "generation"):
            legacy.pop(field, None)
        (self.root / "x.py").write_text("changed after legacy release")
        self.git("add", "x.py")
        self.git("commit", "-qm", "advance HEAD after legacy release")

        for stage in release.STAGES:
            legacy["stage"] = stage
            self.state.write_text(json.dumps(legacy), encoding="utf-8")

            summary = release.report(self.root, self.state)

            self.assertEqual(summary["recorded_stage"], stage)
            self.assertEqual(summary["effective_stage"], stage)
            self.assertNotIn("源码或文档已变化", " ".join(summary["blockers"]))

    def test_cas_stage_and_generation_mismatch_does_not_write_state(self):
        before = self.state.read_bytes()
        with self.assertRaises(ValueError):
            release.advance(self.root, self.state, "source_open", 99, "source_qualified")
        self.assertEqual(self.state.read_bytes(), before)
        with self.assertRaises(ValueError):
            release.advance(self.root, self.state, "source_qualified", 0, "candidate_ready")
        self.assertEqual(self.state.read_bytes(), before)

    def test_historical_report_does_not_require_current_source_identity(self):
        legacy = json.loads(self.state.read_text(encoding="utf-8"))
        legacy["stage"] = "complete"
        legacy.pop("anchor_id", None)
        legacy.pop("anchor_path", None)
        legacy.pop("anchor_digest", None)
        legacy.pop("generation", None)
        self.state.write_text(json.dumps(legacy), encoding="utf-8")
        (self.root / "x.py").write_text("changed after release")
        result = release.report(self.root, self.state)
        self.assertEqual(result["recorded_stage"], "complete")
        self.assertNotIn("源码或文档已变化", " ".join(result["blockers"]))

    def test_old_state_cannot_advance_as_active_state(self):
        legacy = json.loads(self.state.read_text(encoding="utf-8"))
        legacy.pop("anchor_id", None)
        legacy.pop("anchor_path", None)
        legacy.pop("anchor_digest", None)
        legacy.pop("generation", None)
        legacy["stage"] = "source_qualified"
        self.state.write_text(json.dumps(legacy), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "anchor|历史"):
            release.advance(self.root, self.state, "source_qualified", 0, "candidate_ready")

    def test_walkthrough_rejects_wrong_version_incomplete_or_unisolated_evidence(self):
        state = self.candidate()
        evidence_path = self.walkthrough(state)
        for mutate, message in (
                (lambda value: value.update(version="wrong"), "版本"),
                (lambda value: value.update(summary={"ok": False, "ran": 6, "passed": 5,
                                                     "failed": 1, "skipped": 0}), "完整通过"),
                (lambda value: value.update(user_data={"ok": False, "changed": ["config.json"]}), "隔离")):
            self.walkthrough(state)
            value = json.loads(evidence_path.read_text())
            mutate(value)
            evidence_path.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, message):
                release.check_walkthrough(state["artifacts"]["app"], evidence_path)
        bad_app = self.root / "build/no-version.app"
        contents = bad_app / "Contents"
        contents.mkdir(parents=True)
        (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "fixture"}))
        value = json.loads(evidence_path.read_text())
        value.update(app=str(bad_app), version=self.version,
                     summary={"ok": True, "ran": 6, "passed": 6, "failed": 0, "skipped": 0},
                     user_data={"ok": True, "changed": []})
        evidence_path.write_text(json.dumps(value))
        bad_item = {"path": str(bad_app), **release.evidence.artifact_token(bad_app)}
        with self.assertRaisesRegex(ValueError, "版本不可读"):
            release.check_walkthrough(bad_item, evidence_path)
        malformed_app = self.root / "build/malformed-version.app"
        malformed_contents = malformed_app / "Contents"
        malformed_contents.mkdir(parents=True)
        (malformed_contents / "Info.plist").write_bytes(b"not a plist")
        malformed_value = json.loads(evidence_path.read_text())
        malformed_value["app"] = str(malformed_app)
        evidence_path.write_text(json.dumps(malformed_value))
        malformed_item = {"path": str(malformed_app),
                          **release.evidence.artifact_token(malformed_app)}
        with self.assertRaisesRegex(ValueError, "版本不可读"):
            release.check_walkthrough(malformed_item, evidence_path)

    def test_state_writes_use_release_anchor_atomic_primitive(self):
        state_path = self.state.with_name("safe-state.json")
        release.init_state(self.root, state_path, self.version)
        self.assertEqual(json.loads(state_path.read_text())["generation"], 0)

    def test_snapshot_and_duplicate_init(self):
        state = release.validate(self.root, self.state, "source_open")
        self.assertEqual(state["source"]["head"], self.git("rev-parse", "HEAD").stdout.strip())
        self.assertIsInstance(state["source"]["gate_input_count"], int)
        with self.assertRaisesRegex(ValueError, "不覆盖"):
            release.init_state(self.root, self.state, self.version)

    def test_state_lock_uses_descriptor_relative_no_follow_primitive(self):
        with mock.patch.object(release.release_anchor, "open_lock_descriptor", side_effect=AssertionError("unsafe lock primitive unused")):  # discipline-ok(R5): 直接替身内部锁入口以验证安全接线
            with self.assertRaises(AssertionError):
                release._state_lock(self.state)  # discipline-ok(R5): 验证 state 锁必须调用安全文件描述符入口


    def test_persisted_anchor_identity_must_match_active_state_version(self):
        state = release.validate(self.root, self.state, "source_open")  # discipline-ok(R5): 必须直接调用活动状态校验以证明持久化 anchor 身份绑定
        anchor = release.release_anchor.load_anchor(Path(state["anchor_path"]), root=self.root)
        anchor["version"] = "8.8.8"
        anchor["source_identity"]["version"] = "8.8.8"
        release.release_anchor.write_atomic(Path(state["anchor_path"]), anchor)
        with self.assertRaisesRegex(ValueError, "发布状态与发布锚点身份|版本/源码身份"):
            release.validate(self.root, self.state, "source_open")

    def test_state_stores_session_identity_and_candidate_roles(self):
        session_path = self.state.with_name("release-session.json")
        self.assertFalse(session_path.exists())
        state = release.validate(self.root, self.state, "source_open")
        self.assertNotIn("session_id", state)
        self.assertNotIn("session_path", state)
        session_path.write_text("not a session")
        candidate = self.candidate()
        self.assertEqual(session_path.read_text(), "not a session")
        self.assertEqual(set(candidate["artifacts"]), {"app", "dmg", "zip", "ota_manifest"})

    def test_open_state_initialization_can_retry_without_replacing_anchor(self):
        original_state = self.state.read_bytes()
        original_anchor = Path(release.validate(self.root, self.state)["anchor_path"]).read_bytes()
        resumed = release.prepare_open(self.root, self.state, self.version, baseline=None)
        self.assertEqual(resumed["stage"], "source_open")
        self.assertEqual(self.state.read_bytes(), original_state)
        self.assertEqual(Path(resumed["anchor_path"]).read_bytes(), original_anchor)

    def test_preflight_rejects_prequalified_state(self):
        self.qualify()
        with self.assertRaises(ValueError):
            release.prepare_open(self.root, self.state, self.version)

    def test_open_state_initialization_rejects_different_baseline(self):
        baseline = self.git("rev-parse", "HEAD").stdout.strip()
        with self.assertRaisesRegex(ValueError, "基线|baseline"):
            release.prepare_open(self.root, self.state, self.version, baseline=baseline)

    def test_init_cli_binds_explicit_release_baseline(self):
        state_path = self.root / "build" / "new-release" / "baseline-state.json"
        baseline = self.git("rev-parse", "HEAD").stdout.strip()
        result = release.main(["init", "--root", str(self.root), "--state", str(state_path),
                               "--version", self.version, "--baseline", baseline])
        self.assertEqual(result, 0)
        state = json.loads(state_path.read_text())
        anchor = release.release_anchor.load_anchor(Path(state["anchor_path"]))
        self.assertEqual(anchor["baseline"], baseline)

    def test_init_rejects_existing_anchor_with_different_baseline(self):
        state_path = self.root / "build" / "another-state.json"
        baseline = self.git("rev-parse", "HEAD").stdout.strip()
        with self.assertRaisesRegex(ValueError, "基线|baseline"):
            release.init_state(self.root, state_path, self.version, baseline=baseline)
        self.assertFalse(state_path.exists())

    def test_init_ignores_existing_session_and_accepts_explicit_anchor(self):
        session_path = self.state.with_name("release-session.json")
        session_path.write_text("invalid legacy draft")
        other = self.state.with_name("other-state.json")
        anchor = self.state.with_name("custom-anchor.json")
        state = release.init_state(self.root, other, self.version, anchor_path=anchor)
        self.assertEqual(state["anchor_path"], str(anchor))
        self.assertEqual(session_path.read_text(), "invalid legacy draft")
        release.validate(self.root, other)

    def test_legacy_finish_after_source_changes(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        value = json.loads(complete.read_text())
        value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        for field in ("anchor_id", "anchor_path", "anchor_digest", "generation"):
            pending.pop(field, None)
        self.state.write_text(json.dumps(pending))
        (self.root / "x.py").write_text("changed after release")
        with self.assertRaises(ValueError):
            release.finish(self.root, self.state, complete, readback, walkthrough)
        self.assertEqual(release.validate_historical(self.state)["stage"], "released_pending_acceptance")

    def test_new_state_binds_an_immutable_anchor_and_zero_generation(self):
        state = release.validate(self.root, self.state, "source_open")

        self.assertRegex(state["anchor_id"], r"^REL-[0-9a-f]{12}$")
        self.assertEqual(state["anchor_path"], str(self.state.with_name("release-anchor.json")))
        self.assertEqual(state["generation"], 0)
        anchor = release.release_anchor.load_anchor(Path(state["anchor_path"]))
        self.assertEqual(anchor["anchor_id"], state["anchor_id"])
        self.assertEqual(release.release_anchor.anchor_digest(anchor), state["anchor_digest"])

    def test_absolute_paths_using_tmp_alias_remain_bound_to_release_root(self):
        real_prefix = "/private/var/"
        self.assertTrue(str(self.root).startswith(real_prefix), "fixture requires macOS /var alias")
        alias_root = Path(str(self.root).replace(real_prefix, "/var/", 1))
        alias_state = alias_root / "build" / "alias-state.json"

        state = release.init_state(alias_root, alias_state, self.version)

        self.assertEqual(state["stage"], "source_open")
        self.assertEqual(release.validate(alias_root, alias_state)["anchor_id"], state["anchor_id"])

    def test_relative_anchor_path_resolves_from_state_directory_not_cwd(self):
        import os

        state_path = self.root / "nested" / "state.json"
        cwd = self.root / "unrelated-cwd"
        cwd.mkdir()
        previous = Path.cwd()
        os.chdir(cwd)
        self.addCleanup(lambda: os.chdir(previous))

        state = release.init_state(self.root, state_path, self.version,
                                   anchor_path=Path("relative-anchor.json"))

        self.assertEqual(Path(state["anchor_path"]), state_path.parent / "relative-anchor.json")
        self.assertTrue((state_path.parent / "relative-anchor.json").is_file())
        self.assertFalse((cwd / "relative-anchor.json").exists())
        release.validate(self.root, state_path, "source_open")

    def test_external_quality_record_can_be_bound_and_revalidated(self):
        state = self.candidate()
        external = Path(tempfile.mkdtemp(prefix="sf-quality-external-"))
        self.addCleanup(shutil.rmtree, external, ignore_errors=True)
        record = external / "quality.json"
        receipt = external / "candidate-freeze-receipt.json"
        receipt.write_text("fixture", encoding="utf-8")
        roles = {}
        for role, item in state["artifacts"].items():
            roles[role] = {"path": item["path"],
                           **{key: item[key] for key in ("sha256", "entries", "kind", "content_sha256") if key in item}}
        record.write_text(json.dumps({
            "release_artifacts": {"version": self.version, "roles": roles},
            "release_qualification": {"stage": "pre_release"},
            "timeline": {"events": [{"event": "candidate_frozen", "status": "verified",
                                        "evidence_path": str(receipt)}]},
        }), encoding="utf-8")
        timeline = {"errors": [], "events": [{"event": "candidate_frozen", "status": "verified",
                                               "evidence_path": receipt.name}]}
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                mock.patch.object(release.evidence, "release_timeline", return_value=timeline):
            bound = release.bind_candidate_evidence(self.root, self.state, record)
        self.assertEqual(bound["stage"], "candidate_ready")
        self.assertEqual(bound["observations"]["candidate_quality"]["path"], str(record.resolve()))
        validated = release.validate(self.root, self.state, "candidate_ready")
        self.assertEqual(validated["observations"]["candidate_frozen"]["path"], str(receipt.resolve()))

    def test_bind_candidate_rejects_freeze_receipt_drift_before_cas_write(self):
        state = self.candidate()
        record = self.record()
        receipt = self.root / "build/candidate-freeze-receipt.json"
        receipt.write_text("before", encoding="utf-8")
        timeline = {
            "errors": [],
            "events": [{"event": "candidate_frozen", "status": "verified",
                         "evidence_path": receipt.name}],
        }
        original = release.candidate_evidence
        calls = 0

        def drift_after_preflight(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                receipt.write_text("after", encoding="utf-8")
            return original(*args, **kwargs)

        with mock.patch.object(release, "quality", return_value={}), \
                mock.patch.object(release.evidence, "release_timeline", return_value=timeline), \
                mock.patch.object(release, "candidate_evidence", side_effect=drift_after_preflight), \
                self.assertRaisesRegex(ValueError, "候选冻结|变化"):
            release.bind_candidate_evidence(self.root, self.state, record)

        current = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(current["stage"], state["stage"])
        self.assertEqual(current["generation"], state["generation"])
        self.assertNotIn("candidate_quality", current["observations"])

    def test_begin_publish_rejects_quality_or_receipt_drift_before_cas_write(self):
        state = self.candidate()
        record = self.record()
        receipt = self.root / "build/candidate-freeze-receipt.json"
        receipt.write_text("before", encoding="utf-8")
        quality_ref, frozen_ref = release.reference(record), release.reference(receipt)
        bound = json.loads(self.state.read_text(encoding="utf-8"))
        bound["observations"].update(candidate_quality=quality_ref, candidate_frozen=frozen_ref)
        release.release_anchor.write_atomic(self.state, bound)
        timeline = {
            "errors": [],
            "events": [{"event": "candidate_frozen", "status": "verified",
                         "evidence_path": receipt.name}],
        }
        original = release.candidate_evidence
        calls = 0

        def drift_after_preflight(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                receipt.write_text("after", encoding="utf-8")
            return original(*args, **kwargs)

        with mock.patch.object(release, "quality", return_value={}), \
                mock.patch.object(release.evidence, "release_timeline", return_value=timeline), \
                mock.patch.object(release, "candidate_evidence", side_effect=drift_after_preflight), \
                self.assertRaisesRegex(ValueError, "候选冻结|变化"):
            release.begin_publish(self.root, self.state, record)

        current = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(current["stage"], state["stage"])
        self.assertEqual(current["generation"], state["generation"])

    def test_finish_rejects_each_locked_acceptance_input_drift(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        value = json.loads(complete.read_text())
        value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(value))
        readback = self.root / "build/readback.json"
        report = self.acceptance_value(pending)
        readback.write_text(json.dumps(report))
        walkthrough = self.walkthrough(pending)
        original_reference = release.reference
        original_load = release.evidence.load
        original_walkthrough = release.check_walkthrough
        original_cas = release._cas_transition  # discipline-ok(R5): inject drift only after locked acceptance update begins
        for mode, message in (("readback", "发布后读回"), ("publication", "公开发布回执"),
                              ("download", "下载证据"), ("walkthrough", "装机点击走查")):
            locked = False

            def enter_locked(*args, **kwargs):
                nonlocal locked
                locked = True
                return original_cas(*args, **kwargs)

            def changed_reference(path, *args, **kwargs):
                result = original_reference(path, *args, **kwargs)
                if locked and ((mode == "publication" and str(path) == report["publication"]["path"])
                               or (mode == "download" and str(path) in {
                                   item["path"] for item in report["downloaded_files"].values()})):
                    return dict(result, sha256="changed")
                return result

            def changed_load(path):
                result = original_load(path)
                return dict(result, changed=True) if locked and mode == "readback" and Path(path) == readback else result

            def changed_walkthrough(*args):
                result = original_walkthrough(*args)
                return dict(result, sha256="changed") if locked and mode == "walkthrough" else result

            with self.subTest(mode=mode), \
                    mock.patch.object(release, "_cas_transition", side_effect=enter_locked), \
                    mock.patch.object(release, "reference", side_effect=changed_reference), \
                    mock.patch.object(release.evidence, "load", side_effect=changed_load), \
                    mock.patch.object(release, "check_walkthrough", side_effect=changed_walkthrough):
                with self.assertRaisesRegex(ValueError, message):
                    release.finish(self.root, self.state, complete, readback, walkthrough)
            self.assertEqual(json.loads(self.state.read_text())["stage"], pending["stage"])

    def test_public_snapshot_policy_log_and_locked_receipt_rejection(self):
        receipt = self.public_snapshot_receipt()
        import public_release
        with mock.patch.object(public_release, "_snapshot_export_policy_token", side_effect=OSError("policy unavailable")):
            with self.assertRaisesRegex(ValueError, "导出策略"):
                self.qualify_with_receipt(receipt)
        payload = json.loads(receipt.read_text())
        receipt.write_text(json.dumps(dict(payload, log_path=None)))
        with self.assertRaisesRegex(ValueError, "日志身份"):
            self.qualify_with_receipt(receipt)
        receipt.write_text(json.dumps(payload))
        original = release._public_snapshot_receipt  # discipline-ok(R5): simulate replacement between preflight and locked receipt recheck
        calls = 0

        def changed_receipt(*args):
            nonlocal calls
            result = original(*args)
            calls += 1
            return dict(result, sha256="changed") if calls > 1 else result

        with mock.patch.object(release, "_public_snapshot_receipt", side_effect=changed_receipt):
            with self.assertRaisesRegex(ValueError, "提交前发生变化"):
                self.qualify_with_receipt(receipt)

    def test_finish_legacy_routes_to_historical_cas_without_forging_generation(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        value = json.loads(complete.read_text())
        value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        legacy = dict(pending)
        legacy.pop("generation")
        with mock.patch.object(release, "validate", return_value=legacy), \
                mock.patch.object(release, "_legacy_state", return_value=legacy) as historical, \
                mock.patch.object(release, "_cas_transition", return_value={"stage": "complete"}) as transition:
            self.assertEqual(release.finish(self.root, self.state, complete, readback, walkthrough)["stage"], "complete")
            historical.assert_called_once_with(self.state, "released_pending_acceptance")
            self.assertTrue(transition.call_args.kwargs["historical"])
            self.assertIsNone(transition.call_args.args[3])

    def test_prepared_publish_keeps_frozen_candidate_after_head_advances(self):
        state = self.candidate()
        record = self.record()
        receipt = self.root / "build/frozen-receipt.json"
        receipt.write_text("frozen", encoding="utf-8")
        refs = release.reference(record), release.reference(receipt)
        state["observations"].update(candidate_quality=refs[0], candidate_frozen=refs[1])
        release.release_anchor.write_atomic(self.state, state)
        (self.root / "x.py").write_text("value = 2\n")
        self.git("add", "x.py")
        self.git("commit", "-qm", "maintenance after candidate freeze")
        with mock.patch.object(release, "quality", return_value={}), \
                mock.patch.object(release, "candidate_evidence", return_value=refs):
            with self.assertRaisesRegex(ValueError, "已失效|变化"):
                release.begin_publish(self.root, self.state, record, prepared=False)
            pending = release.begin_publish(self.root, self.state, record, prepared=True)
        self.assertEqual(pending["stage"], "released_pending_acceptance")
        self.assertEqual(pending["source"], state["source"])
        self.assertEqual(pending["candidate_identity"], state["candidate_identity"])

    def test_finish_rejects_quality_manifest_drift_before_cas_write(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        complete_value = json.loads(complete.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(complete_value))
        manifest = complete.with_suffix(".manifest.json")
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        original = release._cas_transition  # discipline-ok(R5): 必须在提交边界注入真实文件漂移

        def mutate_before_commit(*args, **kwargs):
            manifest.write_text('{"changed": true}')
            return original(*args, **kwargs)

        with mock.patch.object(release, "_cas_transition", side_effect=mutate_before_commit):
            with self.assertRaisesRegex(ValueError, "质量|变化"):
                release.finish(self.root, self.state, complete, readback, walkthrough)
        current = json.loads(self.state.read_text())
        self.assertEqual(current["stage"], pending["stage"])
        self.assertEqual(current["generation"], pending["generation"])

    def test_finish_rejects_walkthrough_drift_before_cas_write(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        complete_value = json.loads(complete.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(complete_value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        original = release.check_walkthrough
        calls = 0

        def drift_after_preflight(app, evidence_path):
            nonlocal calls
            result = original(app, evidence_path)
            calls += 1
            if calls == 1:
                value = json.loads(evidence_path.read_text(encoding="utf-8"))
                value["summary"]["ok"] = False
                value["summary"]["passed"] = 5
                value["summary"]["failed"] = 1
                evidence_path.write_text(json.dumps(value), encoding="utf-8")
            return result

        with mock.patch.object(release, "check_walkthrough", side_effect=drift_after_preflight), \
                self.assertRaisesRegex(ValueError, "走查|完整通过"):
            release.finish(self.root, self.state, complete, readback, walkthrough)

        current = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(current["stage"], pending["stage"])
        self.assertEqual(current["generation"], pending["generation"])

    def test_advance_serializes_concurrent_cas_writers(self):
        import concurrent.futures
        import threading
        self.qualify()
        barrier = threading.Barrier(2)
        original = release.validate

        def delayed(*args):
            result = original(*args)
            try:
                barrier.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            return result

        def run():
            try:
                return release.advance(self.root, self.state, "source_qualified", 1, "candidate_ready")
            except ValueError:
                return None

        with mock.patch.object(release, "validate", side_effect=delayed), \
                concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_advance_uses_stage_and_generation_cas_without_changing_anchor(self):
        qualified = self.qualify()
        anchor_before = Path(qualified["anchor_path"]).read_bytes()

        advanced = release.advance(self.root, self.state, "source_qualified", 1, "candidate_ready")

        self.assertEqual(advanced["stage"], "candidate_ready")
        self.assertEqual(advanced["generation"], 2)
        self.assertEqual(Path(advanced["anchor_path"]).read_bytes(), anchor_before)
        with self.assertRaisesRegex(ValueError, "source_qualified"):
            release.advance(self.root, self.state, "source_qualified", 1, "candidate_ready")
        with self.assertRaisesRegex(ValueError, "source_open"):
            release.advance(self.root, self.state, "source_open", 2, "candidate_ready")

    def test_active_state_rejects_invalid_generation_and_anchor_source_drift(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        for generation in (None, True, -1):
            changed = copy.deepcopy(state)
            changed["generation"] = generation
            self.state.write_text(json.dumps(changed), encoding="utf-8")
            with self.assertRaises(ValueError):
                release.validate(self.root, self.state)
        self.state.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(ValueError):
            release.advance(self.root, self.state, "source_open", None, "source_qualified")
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_open")

        (self.root / "x.py").write_text("changed source")
        other = self.root / "build/other-state.json"
        with self.assertRaises(ValueError):
            release.init_state(self.root, other, self.version, anchor_path=Path(state["anchor_path"]))
        self.assertFalse(other.exists())

    def test_historical_validation_accepts_legacy_state_but_active_validation_rejects_it(self):
        legacy = json.loads(self.state.read_text(encoding="utf-8"))
        for field in ("anchor_id", "anchor_path", "anchor_digest", "generation"):
            legacy.pop(field, None)
        self.state.write_text(json.dumps(legacy), encoding="utf-8")

        for stage in release.STAGES:
            legacy["stage"] = stage
            self.state.write_text(json.dumps(legacy), encoding="utf-8")
            historical = release.validate_historical(self.state, stage)
            self.assertEqual(historical["stage"], stage)
            with self.assertRaisesRegex(ValueError, "anchor|历史发布状态"):
                release.validate(self.root, self.state, stage)
            summary = release.report(self.root, self.state)
            self.assertEqual(summary["recorded_stage"], stage)
            self.assertFalse(summary["complete"])

    def _candidate_artifacts(self):
        return {"app": self.app, "dmg": self.dmg, "zip": self.archive, "ota_manifest": self.ota}

    def test_recover_candidate_cli_accepts_only_anchor_bound_transaction(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        result = release.main(["recover-candidate", "--root", str(self.root),
                               "--state", str(self.state)])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(self.state.read_text())["stage"], "candidate_ready")
        self.assertFalse(Path(pending["pending_path"]).exists())

    def test_prepare_candidate_recovers_pending_transaction_before_creating_another(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        recovered = release.make_candidate(self.root, self.state, self.version, self.app, self.dmg,
                                           self.archive, self.ota)
        self.assertEqual(recovered["stage"], "candidate_ready")
        self.assertEqual(recovered["candidate_identity"]["transaction_id"], pending["transaction_id"])

    def test_begin_candidate_writes_pending_without_advancing_state(self):
        qualified = self.qualify()

        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())

        self.assertEqual(pending["status"], "candidate_pending")
        self.assertEqual(set(pending["artifacts"]), {"app", "dmg", "zip", "ota_manifest"})
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_qualified")
        self.assertEqual(json.loads(self.state.read_text())["generation"], qualified["generation"])
        self.assertTrue(Path(pending["pending_path"]).is_file())
        self.assertFalse(Path(pending["candidate_path"]).exists())

    def test_begin_candidate_requires_all_roles_and_exact_ota_zip_binding(self):
        self.qualify()
        for missing in ("app", "dmg", "zip", "ota_manifest"):
            artifacts = self._candidate_artifacts()
            artifacts.pop(missing)
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "角色|role"):
                release.begin_candidate(self.root, self.state, self.version, artifacts)

        invalid_manifest = json.loads(self.ota.read_text())
        invalid_manifest["archive"]["sha256"] = "0" * 64
        self.ota.write_text(json.dumps(invalid_manifest))
        with self.assertRaisesRegex(ValueError, "OTA|ZIP"):
            release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())

    def test_commit_candidate_writes_child_then_state_and_cleans_pending(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())

        committed = release.commit_candidate(self.root, self.state, pending["transaction_id"])

        self.assertEqual(committed["stage"], "candidate_ready")
        self.assertEqual(committed["candidate_identity"]["transaction_id"], pending["transaction_id"])
        self.assertTrue(Path(pending["candidate_path"]).is_file())
        self.assertFalse(Path(pending["pending_path"]).exists())
        self.assertEqual(release.validate_candidate(self.root, committed)["parent_anchor_id"],
                         committed["anchor_id"])
        child = json.loads(Path(pending["candidate_path"]).read_text())
        self.assertEqual(child["candidate_generation"], pending["generation"] + 1)
        self.assertEqual(committed["candidate_identity"]["candidate_generation"],
                         child["candidate_generation"])
        self.assertEqual(committed["generation"], child["candidate_generation"])

    def test_active_candidate_validation_rechecks_child_and_state_bindings(self):
        self.candidate()
        state_before = json.loads(self.state.read_text())
        child_path = Path(state_before["candidate_identity"]["candidate_path"])
        child_before = child_path.read_bytes()
        self.assertEqual(release.validate(self.root, self.state, "candidate_ready")["stage"],
                         "candidate_ready")

        child_path.unlink()
        with self.assertRaisesRegex(ValueError, "candidate child"):
            release.validate(self.root, self.state, "candidate_ready")
        child_path.write_bytes(child_before)

        tampered = json.loads(child_before)
        tampered["candidate_generation"] += 1
        child_path.write_text(json.dumps(tampered))
        state_with_new_digest = json.loads(self.state.read_text())
        state_with_new_digest["candidate_identity"]["candidate_digest"] = release.release_anchor.candidate_digest(tampered)
        state_with_new_digest["candidate_identity"]["candidate_generation"] = tampered["candidate_generation"]
        self.state.write_text(json.dumps(state_with_new_digest))
        with self.assertRaisesRegex(ValueError, "generation"):
            release.validate(self.root, self.state, "candidate_ready")
        self.state.write_text(json.dumps(state_before))
        child_path.write_bytes(child_before)

        alternate = self.root / "build/alternate.zip"
        alternate.write_bytes(b"alternate archive")
        state_with_different_artifact = json.loads(self.state.read_text())
        state_with_different_artifact["artifacts"]["zip"] = release.reference(alternate, self.root)
        self.state.write_text(json.dumps(state_with_different_artifact))
        with self.assertRaisesRegex(ValueError, "candidate.*artifact|候选产物|发布状态 artifacts"):
            release.validate(self.root, self.state, "candidate_ready")

        self.state.write_text(json.dumps(state_before))
        child_path.write_bytes(child_before)

    def test_commit_candidate_rejects_tampered_pending_before_child_write(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        pending_path = Path(pending["pending_path"])
        before_state = self.state.read_bytes()
        tampered = json.loads(pending_path.read_text())
        tampered["candidate"]["candidate_generation"] += 1
        pending_path.write_text(json.dumps(tampered))

        with self.assertRaisesRegex(ValueError, "generation|pending payload"):
            release.commit_candidate(self.root, self.state, pending["transaction_id"])

        self.assertFalse(Path(pending["candidate_path"]).exists())
        self.assertEqual(self.state.read_bytes(), before_state)
        self.assertTrue(pending_path.exists())

    def test_begin_candidate_fails_closed_when_an_orphan_pending_exists(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        before_state = self.state.read_bytes()

        with self.assertRaisesRegex(ValueError, "pending|候选事务"):
            release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())

        self.assertEqual(self.state.read_bytes(), before_state)
        self.assertEqual(list(self.state.parent.glob("candidate-*.pending.json")),
                         [Path(pending["pending_path"])])

    def test_recover_candidate_transaction_cleans_pending_after_state_cas(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        with mock.patch.object(release, "_remove_pending", side_effect=OSError("cleanup interrupted")):
            with self.assertRaisesRegex(OSError, "cleanup"):
                release.commit_candidate(self.root, self.state, pending["transaction_id"])
        self.assertEqual(release.validate(self.root, self.state)["stage"], "candidate_ready")
        self.assertTrue(Path(pending["pending_path"]).exists())

        recovered = release.recover_candidate_transaction(self.root, self.state)

        self.assertEqual(recovered["stage"], "candidate_ready")
        self.assertFalse(Path(pending["pending_path"]).exists())

    def test_recover_candidate_transaction_finishes_child_and_state_two_phase_gap(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        original = release._cas_transition  # discipline-ok(R5): inject an interruption at the state CAS boundary
        with mock.patch.object(release, "_cas_transition", side_effect=OSError("simulated interruption")):
            with self.assertRaisesRegex(OSError, "interruption"):
                release.commit_candidate(self.root, self.state, pending["transaction_id"])
        self.assertTrue(Path(pending["candidate_path"]).is_file())
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_qualified")

        recovered = release.recover_candidate_transaction(self.root, self.state)

        self.assertEqual(recovered["stage"], "candidate_ready")
        self.assertFalse(Path(pending["pending_path"]).exists())

    def test_recover_candidate_transaction_rejects_transaction_and_generation_mismatch(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        for transaction_id in ("wrong", pending["transaction_id"]):
            value = json.loads(Path(pending["pending_path"]).read_text())
            if transaction_id == "wrong":
                with self.assertRaisesRegex(ValueError, "transaction"):
                    release.commit_candidate(self.root, self.state, transaction_id)
            else:
                value["generation"] += 1
                Path(pending["pending_path"]).write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError, "generation"):
                    release.recover_candidate_transaction(self.root, self.state)
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_qualified")

    def test_old_candidate_child_is_never_overwritten(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        child = Path(pending["candidate_path"])
        child.parent.mkdir(parents=True, exist_ok=True)
        child.write_text(json.dumps({"old": True}))
        before = child.read_bytes()

        with self.assertRaisesRegex(ValueError, "candidate|候选"):
            release.commit_candidate(self.root, self.state, pending["transaction_id"])

        self.assertEqual(child.read_bytes(), before)
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_qualified")

    def test_candidate_atomic_pending_write_failure_leaves_no_pending_or_state_change(self):
        self.qualify()
        before = self.state.read_bytes()
        with mock.patch.object(release.release_anchor, "_create_no_replace", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(list(self.state.parent.glob("*.pending.json")))

    def test_validate_candidate_rejects_artifact_drift_and_manifest_zip_raw_mismatch(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        release.commit_candidate(self.root, self.state, pending["transaction_id"])
        self.archive.write_bytes(b"changed archive bytes")

        with self.assertRaisesRegex(ValueError, "漂移|OTA|ZIP|artifact"):
            release.validate_candidate(self.root, json.loads(self.state.read_text()))

    def test_make_candidate_rejects_intermediate_symlink_inside_release_root(self):
        self.qualify()
        link = self.root / "linked-build"
        link.symlink_to(self.root / "build", target_is_directory=True)
        self.addCleanup(link.unlink, missing_ok=True)

        with self.assertRaisesRegex(ValueError, "symlink|软链接|路径"):
            release.make_candidate(self.root, self.state, self.version,
                                   link / "Skyrocket.app", self.dmg, self.archive, self.ota)

        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["stage"], "source_qualified")
        self.assertEqual(state["artifacts"], {})

    def test_make_candidate_rejects_zip_drift_before_locked_commit(self):
        qualified = self.qualify()
        original = release._cas_transition  # discipline-ok(R5): 注入锁外预检后产物变化以验证提交边界

        def drift_then_commit(*args, **kwargs):
            self.archive.write_bytes(b"changed after preflight")
            return original(*args, **kwargs)

        with mock.patch.object(release, "_cas_transition", side_effect=drift_then_commit):
            with self.assertRaisesRegex(ValueError, "OTA 清单未绑定|漂移|OTA manifest|artifact"):
                release.make_candidate(self.root, self.state, self.version, self.app, self.dmg,
                                       self.archive, self.ota)

        current = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(current["stage"], "source_qualified")
        self.assertEqual(current["generation"], qualified["generation"])
        self.assertEqual(current["artifacts"], {})

    def test_make_candidate_commits_artifacts_and_stage_in_one_cas_write(self):
        self.qualify()
        writes = []
        original = release.release_anchor.write_atomic

        def record_write(path, value):
            writes.append(copy.deepcopy(value))
            return original(path, value)

        with mock.patch.object(release.release_anchor, "write_atomic", side_effect=record_write):
            candidate = release.make_candidate(self.root, self.state, self.version, self.app, self.dmg,
                                               self.archive, self.ota)

        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["stage"], "candidate_ready")
        self.assertEqual(writes[0]["generation"], 2)
        self.assertEqual(candidate["artifacts"], writes[0]["artifacts"])

    def test_begin_publish_commits_observations_and_stage_in_one_cas_write(self):
        state = self.candidate()
        record = self.record()
        receipt = self.root / "build/candidate-freeze-receipt.json"
        receipt.write_text("fixture", encoding="utf-8")
        quality_ref, frozen_ref = release.reference(record), release.reference(receipt)
        state["observations"].update(candidate_quality=quality_ref, candidate_frozen=frozen_ref)
        release.release_anchor.write_atomic(self.state, state)
        writes = []
        original = release.release_anchor.write_atomic
        with mock.patch.object(release, "candidate_evidence", return_value=(quality_ref, frozen_ref)), \
                mock.patch.object(release, "quality", return_value={}), \
                mock.patch.object(release.release_anchor, "write_atomic",
                                   side_effect=lambda path, value: (writes.append(copy.deepcopy(value)),
                                                                    original(path, value))[1]):
            published = release.begin_publish(self.root, self.state, record)

        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["stage"], "released_pending_acceptance")
        self.assertEqual(writes[0]["generation"], state["generation"] + 1)
        self.assertEqual(published["observations"]["publish_quality"], quality_ref)
        self.assertEqual(published["observations"]["publish_manifest"],
                         release.reference(record.with_suffix(".manifest.json")))

    def test_finish_commits_observations_and_stage_under_state_lock(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        complete_value = json.loads(complete.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(complete_value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        lock_calls = []
        original_flock = release.fcntl.flock
        with mock.patch.object(release.fcntl, "flock",
                               side_effect=lambda lock, operation: (lock_calls.append(operation),
                                                                    original_flock(lock, operation))[1]):
            finished = release.finish(self.root, self.state, complete, readback, walkthrough)

        self.assertEqual(finished["stage"], "complete")
        self.assertIn(release.fcntl.LOCK_EX, lock_calls)
        self.assertEqual(finished["generation"], pending["generation"] + 1)

    def test_legacy_finish_does_not_forge_generation(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        complete_value = json.loads(complete.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(complete_value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        legacy = copy.deepcopy(pending)
        for field in ("anchor_id", "anchor_path", "anchor_digest", "generation"):
            legacy.pop(field, None)
        self.state.write_text(json.dumps(legacy))

        with self.assertRaises(ValueError):
            release.finish(self.root, self.state, complete, readback, walkthrough)

        self.assertNotIn("generation", json.loads(self.state.read_text()))

    def test_prepare_source_qualifies_precreated_source_open_state(self):
        self.state.unlink()
        release.init_state(self.root, self.state, self.version)
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]):
            prepared = release.prepare_source(self.root, self.state, self.version,
                                              self.public_snapshot_receipt())
        self.assertEqual(prepared["stage"], "source_qualified")
        self.assertEqual(len(prepared["history"]), 1)

    def test_prepare_source_resumes_matching_qualified_state(self):
        self.qualify()
        resumed = release.prepare_source(self.root, self.state, self.version)
        self.assertEqual(resumed["stage"], "source_qualified")
        self.assertEqual(len(resumed["history"]), 1)

    def test_prepare_source_creates_and_qualifies_missing_state(self):
        receipt = self.public_snapshot_receipt()
        self.state.unlink()
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]):
            prepared = release.prepare_source(self.root, self.state, self.version, receipt)
        self.assertEqual(prepared["stage"], "source_qualified")
        self.assertEqual(len(prepared["history"]), 1)

    def test_prepare_source_qualifies_newly_initialized_source_open_state(self):
        self.state.unlink()
        release.init_state(self.root, self.state, self.version)
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]):
            prepared = release.prepare_source(self.root, self.state, self.version,
                                              self.public_snapshot_receipt())
        self.assertEqual(prepared["stage"], "source_qualified")
        self.assertEqual(len(prepared["history"]), 1)

    def test_prepare_source_rejects_drift_version_and_nonqualified_stages(self):
        self.qualify()
        with self.assertRaisesRegex(ValueError, "版本"):
            release.prepare_source(self.root, self.state, "other-version")
        original = (self.root / "README.md").read_bytes()
        (self.root / "README.md").write_bytes(original + b"changed")
        with self.assertRaisesRegex(ValueError, "已失效"):
            release.prepare_source(self.root, self.state, self.version)
        (self.root / "README.md").write_bytes(original)
        state_value = json.loads(self.state.read_text())
        for stage in ("candidate_ready", "released_pending_acceptance", "complete"):
            state_value["stage"] = stage
            self.state.write_text(json.dumps(state_value))
            with self.assertRaisesRegex(ValueError, "source_qualified"):
                release.prepare_source(self.root, self.state, self.version)

    def test_malformed_state_and_coverage_command_environment_are_rejected(self):
        original = self.state.read_bytes()
        self.state.write_text('{"schema_version": 2, "stage": "complete"}')
        with self.assertRaisesRegex(ValueError, "结构无效"):
            release.validate(self.root, self.state)
        self.state.write_bytes(original)
        with mock.patch.dict(os.environ, {"GIT_DIR": "bad-route"}), \
                mock.patch.object(release.subprocess, "run") as runner:
            release.check_coverage(self.root)
        self.assertNotIn("GIT_DIR", runner.call_args.kwargs["env"])
        self.assertIn("tools/coverage_provenance.py", runner.call_args.args[0])

    def test_source_change_during_qualification_never_advances(self):
        def mutate(root):
            (root / "README.md").write_text("changed during qualification")
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage", side_effect=mutate), \
                mock.patch.object(release.public_docs_check, "problems", return_value=[]), \
                self.assertRaisesRegex(ValueError, "检查期间"):
            release.qualify_source(self.root, self.state, self.public_snapshot_receipt())
        self.assertEqual(json.loads(self.state.read_text())["stage"], "source_open")

    def test_changes_invalidate_source_even_while_already_dirty(self):
        for name in ("x.py", "release_notes.txt", "docs/INSTALL.md", "README.md"):
            path = self.root / name
            original = path.read_bytes()
            path.write_bytes(original + b"changed")
            with self.assertRaisesRegex(ValueError, "已失效"):
                release.validate(self.root, self.state)
            path.write_bytes(original)
        (self.root / "new.py").write_text("new = True")
        with self.assertRaisesRegex(ValueError, "已失效"):
            release.validate(self.root, self.state)

    def test_unqualified_source_cannot_make_candidate(self):
        with self.assertRaisesRegex(ValueError, "source_qualified"):
            release.make_candidate(self.root, self.state, self.version, self.app, self.dmg,
                                   self.archive, self.ota)
        with mock.patch.object(release.gate_stamp, "check", return_value=(False, "missing")), \
                self.assertRaisesRegex(ValueError, "完整回归"):
            release.qualify_source(self.root, self.state, self.public_snapshot_receipt())
        self.assertEqual(release.validate(self.root, self.state)["stage"], "source_open")

    def test_provenance_and_docs_failure_do_not_advance(self):
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage", side_effect=subprocess.CalledProcessError(1, "fixture")), \
                self.assertRaises(subprocess.CalledProcessError):
            release.qualify_source(self.root, self.state, self.public_snapshot_receipt())
        with mock.patch.object(release.gate_stamp, "check", return_value=(True, "fixture")), \
                mock.patch.object(release, "check_coverage"), \
                mock.patch.object(release.public_docs_check, "problems", return_value=["stale"]), \
                self.assertRaisesRegex(ValueError, "公开资料"):
            release.qualify_source(self.root, self.state, self.public_snapshot_receipt())
        self.assertEqual(release.validate(self.root, self.state)["stage"], "source_open")

    def test_candidate_hashes_directory_content_permissions_and_files(self):
        state = self.candidate()
        self.assertEqual(set(state["artifacts"]), {"app", "zip", "dmg", "ota_manifest"})
        for path in (self.app / "payload", self.dmg, self.archive, self.ota):
            original = path.read_bytes()
            path.write_bytes(b"replaced")
            with self.assertRaisesRegex(ValueError, "发生变化"):
                release.validate(self.root, self.state)
            path.write_bytes(original)
        (self.app / "payload").chmod(0o755)
        with self.assertRaisesRegex(ValueError, "发生变化"):
            release.validate(self.root, self.state)

    def test_candidate_requires_bound_freeze_receipt_before_publish(self):
        state = self.candidate()
        record_path = self.root / "build/quality.json"
        receipt_path = record_path.parent / "candidate-receipt.json"
        receipt_path.write_text("candidate receipt", encoding="utf-8")
        record = {
            "release_timeline": {
                "candidate_frozen": {
                    "at": "2030-01-01T00:00:00+00:00",
                    "version": self.version,
                    "status": "verified",
                    "evidence_path": receipt_path.name,
                    "evidence_sha256": release.evidence.sha256_file(receipt_path),
                }
            }
        }
        record_path.write_text(json.dumps(record), encoding="utf-8")
        record_path.with_suffix(".manifest.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(release, "quality", return_value=record):
            with self.assertRaisesRegex(ValueError, "候选冻结"):
                release.begin_publish(self.root, self.state, record_path)

        timeline = {
            "errors": [],
            "events": [{"event": "candidate_frozen", "at": "2030-01-01T00:00:00+00:00",
                        "version": self.version, "status": "verified",
                        "evidence_path": receipt_path.name}],
        }
        with mock.patch.object(release.evidence, "release_timeline", return_value=timeline), \
                mock.patch.object(release, "quality", return_value=record):
            bound = release.bind_candidate_evidence(self.root, self.state, record_path)
        self.assertEqual("candidate_ready", bound["stage"])
        self.assertEqual(release.reference(record_path), bound["observations"]["candidate_quality"])
        self.assertEqual(release.reference(receipt_path), bound["observations"]["candidate_frozen"])
        self.assertEqual(state["artifacts"], bound["artifacts"])
        incomplete = copy.deepcopy(record)
        incomplete["release_timeline"]["candidate_frozen"]["status"] = "unverified"
        with mock.patch.object(release, "quality", return_value=incomplete), \
                self.assertRaisesRegex(ValueError, "候选冻结"):
            release.bind_candidate_evidence(self.root, self.state, record_path)
        state_value = release.validate(self.root, self.state)
        alternate_record = self.root / "build/alternate-quality.json"
        alternate_record.write_text("alternate quality", encoding="utf-8")
        state_value["observations"]["candidate_quality"] = release.reference(alternate_record)
        release.release_anchor.write_atomic(self.state, state_value)
        with mock.patch.object(release, "quality", return_value=record), \
                mock.patch.object(release.evidence, "release_timeline", return_value=timeline), \
                self.assertRaisesRegex(ValueError, "尚未绑定"):
            release.begin_publish(self.root, self.state, record_path)
        with mock.patch.object(release, "quality", return_value=record), \
                mock.patch.object(release.evidence, "release_timeline", return_value={
                    "errors": ["时间线事件缺失: candidate_frozen"], "events": [],
                }), \
                self.assertRaisesRegex(ValueError, "事件缺失"):
            release.candidate_evidence(self.root, state_value, record_path, record)
        with mock.patch.object(release, "quality", return_value=record), \
                mock.patch.object(release.evidence, "release_timeline", return_value={
                    "errors": [],
                    "events": [{"event": "candidate_frozen", "status": "unverified", "evidence_path": None}],
                }), \
                self.assertRaisesRegex(ValueError, "未验证"):
            release.candidate_evidence(self.root, state_value, record_path, record)

    def test_wrong_version_and_ota_binding_reject(self):
        self.qualify()
        with self.assertRaisesRegex(ValueError, "版本"):
            release.make_candidate(self.root, self.state, "other", self.app, self.dmg, self.archive, self.ota)
        with self.assertRaisesRegex(ValueError, "类型错误"):
            release.make_candidate(self.root, self.state, self.version, self.archive, self.dmg, self.archive, self.ota)
        self.ota.write_text("{}")
        with self.assertRaisesRegex(ValueError, "OTA"):
            release.make_candidate(self.root, self.state, self.version, self.app, self.dmg, self.archive, self.ota)
        self.assertEqual(release.validate(self.root, self.state)["stage"], "source_qualified")

    def test_quality_accepts_same_artifact_fingerprints_from_another_tree(self):
        with tempfile.TemporaryDirectory() as other:
            other_root = Path(other)
            copied = other_root / self.archive.name
            copied.write_bytes(self.archive.read_bytes())
            copied.chmod(self.archive.stat().st_mode & 0o777)
            self.candidate()
            state = json.loads(self.state.read_text(encoding="utf-8"))
            record_path = self.record()
            record = json.loads(record_path.read_text(encoding="utf-8"))
            record["release_artifacts"]["roles"]["zip"]["path"] = str(copied)  # discipline-ok(R5): 直接构造跨树产物路径以验证指纹绑定而非路径绑定
            quality_path = self.root / "build/quality-cross-tree.json"
            quality_path.write_text(json.dumps(record), encoding="utf-8")
            with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
                checked = release.quality(self.root, state, quality_path)
            self.assertEqual(record["release_artifacts"]["version"], checked["release_artifacts"]["version"])
            record["release_artifacts"]["roles"]["zip"]["path"] = None  # discipline-ok(R5): 构造非法协议字段以验证路径解析拒绝
            quality_path.write_text(json.dumps(record), encoding="utf-8")
            with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                    self.assertRaisesRegex(ValueError, "产物指纹"):
                release.quality(self.root, state, quality_path)


    def test_quality_rejects_missing_or_mismatched_artifact_fingerprints(self):
        self.candidate()
        record_path = self.record()
        record = json.loads(record_path.read_text(encoding="utf-8"))
        roles = record["release_artifacts"]["roles"]
        roles["zip"] = None
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                self.assertRaisesRegex(ValueError, "候选产物角色"):
            release.begin_publish(self.root, self.state, record_path)
        record = json.loads(self.record().read_text(encoding="utf-8"))
        record["release_artifacts"]["roles"]["zip"]["sha256"] = "changed"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                self.assertRaisesRegex(ValueError, "产物指纹"):
            release.begin_publish(self.root, self.state, record_path)

    def test_complete_quality_rejects_incomplete_or_unbound_frozen_record(self):
        self.candidate()
        record_path = self.record(complete=True)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["release_qualification"]["stage"] = "pre_release"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "尚未完成"):
            release._complete_quality(record_path, release.validate(self.root, self.state))  # discipline-ok(R5): 直接测试冻结质量记录的内部校验边界
        with self.assertRaisesRegex(ValueError, "尚未完成"):
            release.quality(self.root, release.validate(self.root, self.state), record_path, complete=True)
        record["release_qualification"]["stage"] = "complete"
        record["release_artifacts"]["version"] = "wrong-version"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "版本不匹配"):
            release._complete_quality(record_path, release.validate(self.root, self.state))  # discipline-ok(R5): 直接测试冻结质量记录的内部校验边界
        record["release_artifacts"]["version"] = self.version
        record["artifact_fingerprint"] = {"source": "wrong"}
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "冻结发布源码"):
            release._complete_quality(record_path, release.validate(self.root, self.state))  # discipline-ok(R5): 直接测试冻结质量记录的内部校验边界
        record["artifact_fingerprint"] = {"source": release.validate(self.root, self.state)["source"]["gate_fingerprint"]}
        record["release_artifacts"]["roles"]["zip"] = None
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "候选产物角色"):
            release._complete_quality(record_path, release.validate(self.root, self.state))  # discipline-ok(R5): 直接测试冻结质量记录的内部校验边界
        record["release_artifacts"]["roles"]["zip"] = self.record().read_text() and json.loads(self.record().read_text())["release_artifacts"]["roles"]["zip"]
        record["release_artifacts"]["roles"]["zip"]["sha256"] = "changed"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "产物指纹"):
            release._complete_quality(record_path, release.validate(self.root, self.state))  # discipline-ok(R5): 直接测试冻结质量记录的内部校验边界

    def test_publish_requires_authoritative_quality_and_exact_artifact_paths(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=["missing rollback"]), \
                self.assertRaisesRegex(ValueError, "missing rollback"):
            release.begin_publish(self.root, self.state, record)
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=["missing rollback"]):
            self.assertIn("missing rollback", release.report(self.root, self.state, record)["blockers"][0])
        changed = json.loads(record.read_text())
        changed["release_artifacts"]["version"] = "other-release"
        record.write_text(json.dumps(changed))
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                self.assertRaisesRegex(ValueError, "版本不匹配"):
            release.begin_publish(self.root, self.state, record)
        changed["release_artifacts"]["version"] = self.version
        record.write_text(json.dumps(changed))
        changed = json.loads(record.read_text())
        changed["release_artifacts"]["roles"]["zip"]["path"] = self.dmg.name
        record.write_text(json.dumps(changed))
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]), \
                self.assertRaisesRegex(ValueError, "指纹"):
            release.begin_publish(self.root, self.state, record)

    def test_finish_rejects_invalid_pending_state_and_post_release_bindings(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
        complete = self.record(complete=True)
        complete_value = json.loads(complete.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete.write_text(json.dumps(complete_value))
        readback = self.root / "build/final-readback.json"
        readback.write_text("{}")
        state_value = json.loads(self.state.read_text())
        state_value["stage"] = "source_open"
        self.state.write_text(json.dumps(state_value))
        with self.assertRaisesRegex(ValueError, "released_pending_acceptance"):
            release.finish(self.root, self.state, complete, readback)
        self.state.write_text(json.dumps(pending))
        valid = self.acceptance_value(pending)
        start = dt.datetime.fromisoformat(pending["updated_at"])
        for timestamp, message in (("bad-time", "读回时间无效"),
                                   (start.replace(tzinfo=None).isoformat(), "读回时间无效"),
                                   ((start - dt.timedelta(seconds=1)).isoformat(), "实际观察"),
                                   ((start + dt.timedelta(days=1)).isoformat(), "实际观察")):
            value = copy.deepcopy(valid)
            value["generated_at"] = timestamp
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, message):
                release.finish(self.root, self.state, complete, readback)
        value = self.acceptance_value(pending)
        value["checks"]["public_ci"]["observation"]["head_sha"] = "other-commit"
        readback.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "公开发布回执、源码与 CI"):
            release.finish(self.root, self.state, complete, readback)
        value = self.acceptance_value(pending)
        publication = Path(value["publication"]["path"])
        original_publication = publication.read_bytes()
        body = json.loads(original_publication)
        body["source_zip"] = None
        publication.write_text(json.dumps(body))
        value["publication"] = release.reference(publication)
        readback.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "缺少源码或校验文件身份"):
            release.finish(self.root, self.state, complete, readback)
        publication.write_bytes(original_publication)
        value = self.acceptance_value(pending)
        value["downloaded_files"].pop("online-manifest.json")
        readback.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "完整下载证据缺失"):
            release.finish(self.root, self.state, complete, readback)
        value = self.acceptance_value(pending)
        downloaded = Path(value["downloaded_files"][self.archive.name]["path"])
        downloaded.write_bytes(b"wrong downloaded bytes")
        value["downloaded_files"][self.archive.name] = release.reference(downloaded)
        readback.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "实际下载内容"):
            release.finish(self.root, self.state, complete, readback)
        self.assertEqual(release.validate(self.root, self.state)["stage"], "released_pending_acceptance")

    def test_complete_requires_separate_complete_record_and_all_channel_checks(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
            self.assertEqual(release.report(self.root, self.state)["recorded_stage"], "released_pending_acceptance")
            readback = self.root / "build/readback.json"
            readback.write_text("{}")
            with self.assertRaisesRegex(ValueError, "真实验收"):
                release.finish(self.root, self.state, record, readback)
            complete_record = self.record(complete=True)
            complete_value = json.loads(complete_record.read_text())
            complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
            complete_record.write_text(json.dumps(complete_value))
            with self.assertRaisesRegex(ValueError, "独立读回"):
                release.finish(self.root, self.state, complete_record, readback)
            value = {key: pending[key] for key in ("version", "source", "artifacts")}
            value.update(verified=True, checks={}, generated_at=pending["updated_at"])
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "渠道或最终启动"):
                release.finish(self.root, self.state, complete_record, readback)
            value["checks"] = {name: {"status": "passed"} for name in
                               ("ota_manifest", "zip", "dmg", "public_source", "checksums", "public_ci", "final_startup")}
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "缺少实际下载"):
                release.finish(self.root, self.state, complete_record, readback)
            value = self.acceptance_value(pending)
            value["publication"]["sha256"] = "changed"
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "公开发布回执已变化"):
                release.finish(self.root, self.state, complete_record, readback)
            value = self.acceptance_value(pending)
            value["downloaded_files"][self.archive.name]["sha256"] = "changed"
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "发布后下载证据已变化"):
                release.finish(self.root, self.state, complete_record, readback)
            value = self.acceptance_value(pending)
            readback.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "缺少装机点击走查证据"):
                release.finish(self.root, self.state, complete_record, readback)
            for walkthrough in (self.walkthrough(pending, passed=False),
                                self.walkthrough(pending, same_app=False)):
                with self.assertRaises(ValueError):
                    release.finish(self.root, self.state, complete_record, readback, walkthrough)
            valid_walkthrough = self.walkthrough(pending)
            result = release.finish(self.root, self.state, complete_record, readback, valid_walkthrough)
            self.assertEqual(result["stage"], "complete")
            self.assertIn("click_walkthrough", result["observations"])
            self.assertEqual([item["to"] for item in result["history"]], list(release.STAGES[1:]))
            readback.write_text("{}")
            self.assertFalse(release.report(self.root, self.state)["complete"])

    def test_complete_rejects_stale_or_incomplete_downloads_and_wrong_public_commit(self):
        self.candidate()
        record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(record)
            complete = self.record(complete=True)
            valid = self.acceptance_value(pending)
            path = self.root / "build/final-readback.json"
            start = dt.datetime.fromisoformat(pending["updated_at"])
            cases = []
            for timestamp in ("bad-time", start.replace(tzinfo=None).isoformat(),
                              (start - dt.timedelta(seconds=1)).isoformat(),
                              (start + dt.timedelta(days=1)).isoformat()):
                bad = copy.deepcopy(valid)
                bad["generated_at"] = timestamp
                cases.append(bad)
            bad = copy.deepcopy(valid)
            bad["downloaded_files"].pop("online-manifest.json")
            cases.append(bad)
            bad = copy.deepcopy(valid)
            bad["checks"]["public_ci"]["observation"]["head_sha"] = "other-commit"
            cases.append(bad)
            for value in cases:
                path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    release.finish(self.root, self.state, complete, path)
                self.assertEqual(release.validate(self.root, self.state)["stage"], "released_pending_acceptance")
            publication = Path(valid["publication"]["path"])
            original = publication.read_bytes()
            body = json.loads(original)
            for broken in (dict(body, version="other-version"), dict(body, source={}),
                           dict(body, source_zip=None),
                           dict(body, source_zip=dict(body["source_zip"], path=str(self.archive)))):
                publication.write_text(json.dumps(broken))
                bad = copy.deepcopy(valid)
                bad["publication"] = release.reference(publication)
                path.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    release.finish(self.root, self.state, complete, path)
            publication.write_bytes(original)
            valid["publication"] = release.reference(publication)
            downloaded = Path(valid["downloaded_files"][self.archive.name]["path"])
            downloaded.write_bytes(b"wrong downloaded bytes")
            valid["downloaded_files"][self.archive.name] = release.reference(downloaded)
            path.write_text(json.dumps(valid))
            with self.assertRaises(ValueError):
                release.finish(self.root, self.state, complete, path)

    def test_report_keeps_unverified_and_writes_json_markdown(self):
        out = self.root / "build/report.json"
        result = release.write_report(self.root, self.state, out)
        self.assertFalse(result["complete"])
        self.assertEqual(set(result["pending"]), set(release.evidence.RELEASE_REQUIRED_SCENARIOS))
        self.assertIn("不等于通过", out.with_suffix(".md").read_text())
        self.assertTrue(release.report(self.root, self.state, self.root / "build/missing-quality.json")["blockers"])
        (self.root / "x.py").write_text("changed")
        invalid = release.report(self.root, self.state)
        self.assertTrue(invalid["blockers"])
        self.assertEqual("source_open", invalid["effective_stage"])

    def test_report_downgrades_invalid_candidate_to_source_open(self):
        self.candidate()
        (self.root / "x.py").write_text("changed")

        report = release.report(self.root, self.state)

        self.assertEqual("candidate_ready", report["recorded_stage"])
        self.assertEqual("source_open", report["effective_stage"])
        self.assertTrue(report["blockers"])

    def test_report_preserves_completed_history_after_archive_only_commit(self):
        self.candidate()
        pre_record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(pre_record)
        complete_record = self.record(complete=True)
        complete_value = json.loads(complete_record.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete_record.write_text(json.dumps(complete_value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        release.finish(self.root, self.state, complete_record, readback, walkthrough)
        (self.root / "outputs/release-candidates/archive-index.json").parent.mkdir(parents=True)
        (self.root / "outputs/release-candidates/archive-index.json").write_text("archive only")
        self.git("add", "outputs/release-candidates/archive-index.json")
        self.git("commit", "-qm", "archive release evidence")

        report = release.report(self.root, self.state, complete_record, readback)
        out = self.root / "build/history-report.json"
        release.write_report(self.root, self.state, out, complete_record, readback)

        self.assertEqual("complete", report["recorded_stage"])
        self.assertEqual("complete", report["effective_stage"])
        self.assertTrue(report["complete"])
        self.assertTrue(report["current_tree_advanced"])
        self.assertEqual([], report["blockers"])
        self.assertIn("当前源码树已前进", out.with_suffix(".md").read_text())

    def test_report_rejects_unbound_complete_quality_or_readback(self):
        self.candidate()
        pre_record = self.record()
        with mock.patch.object(release.evidence, "verify_release_candidate", return_value=[]):
            pending = self.begin_bound_candidate(pre_record)
        complete_record = self.record(complete=True)
        complete_value = json.loads(complete_record.read_text())
        complete_value["artifact_fingerprint"] = {"source": pending["source"]["gate_fingerprint"]}
        complete_record.write_text(json.dumps(complete_value))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps(self.acceptance_value(pending)))
        walkthrough = self.walkthrough(pending)
        release.finish(self.root, self.state, complete_record, readback, walkthrough)
        copied_record = self.root / "build/copied-complete.json"
        copied_record.write_bytes(complete_record.read_bytes())
        copied_record.with_suffix(".manifest.json").write_bytes(complete_record.with_suffix(".manifest.json").read_bytes())
        copied_readback = self.root / "build/copied-readback.json"
        copied_readback.write_bytes(readback.read_bytes())

        for quality, report in ((copied_record, readback), (complete_record, copied_readback)):
            result = release.report(self.root, self.state, quality, report)
            self.assertFalse(result["complete"])
            self.assertTrue(result["blockers"])
        state_value = json.loads(self.state.read_text())
        state_value["observations"].pop("acceptance_quality")
        self.state.write_text(json.dumps(state_value))
        missing = release.report(self.root, self.state, None, readback)
        self.assertFalse(missing["complete"])
        self.assertIn("完成状态缺少已绑定证据: acceptance_quality", missing["blockers"])

    def test_report_uses_bound_readback_for_active_state(self):
        state = self.candidate()
        readback = self.root / "build/bound-readback.json"
        readback.write_text(json.dumps({"source": state["source"], "artifacts": state["artifacts"],
                                       "checks": {"public_ci": {"status": "passed"}}}))
        state_value = json.loads(self.state.read_text())
        state_value["observations"]["readback"] = release.reference(readback)
        self.state.write_text(json.dumps(state_value))

        report = release.report(self.root, self.state)

        self.assertEqual("passed", report["channels"]["public_ci"]["status"])

    def test_cli_validates_required_arguments_and_errors(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (['stage'], ['init', '--state', str(self.state)],
                         ['prepare-source', '--state', str(self.state)],
                         ['report', '--state', str(self.state)],
                         ['complete', '--state', str(self.state), '--quality', 'q', '--readback', 'r']):
                with self.assertRaises(SystemExit) as raised:
                    release.main(args)
                self.assertEqual(raised.exception.code, 2)
            self.assertEqual(release.main(["validate", "--root", str(self.root), "--state", str(self.state)]), 0)
            self.assertEqual(release.main(["validate", "--root", str(self.root), "--state", str(self.state),
                                           "--stage", "complete"]), 1)
            with mock.patch.object(release.sys, "argv", [release.__file__]), self.assertRaises(SystemExit) as raised:
                runpy.run_path(release.__file__, run_name="__main__")
            self.assertEqual(raised.exception.code, 2)

    def test_cli_dispatches_guarded_actions_without_generic_stage_setter(self):
        common = ["--root", str(self.root), "--state", str(self.state)]
        operations = [
                      ("init", "init_state", ["--version", self.version]),
                      ("qualify-source", "qualify_source", []),
                      ("prepare-source", "prepare_source", ["--version", self.version]),
                      ("candidate", "make_candidate", ["--version", self.version, "--app", str(self.app),
                        "--dmg", str(self.dmg), "--zip", str(self.archive), "--ota", str(self.ota)]),
                      ("begin-publish", "begin_publish", ["--quality", "quality.json"]),
                      ("complete", "finish", ["--quality", "complete.json", "--readback", "readback.json",
                        "--walkthrough", "click-result.json"]),
                      ("report", "write_report", ["--out", "report.json"])]
        for command, function, arguments in operations:
            with mock.patch.object(release, function, return_value={"blockers": []}) as runner:
                self.assertEqual(release.main([command, *common, *arguments]), 0)
                runner.assert_called_once()
        with mock.patch.object(release, "self_test", return_value=0) as runner:
            self.assertEqual(release.main(["--self-test"]), 0)
            runner.assert_called_once()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            release.main(["--self-test", "validate", *common])
        self.assertEqual(raised.exception.code, 2)

    def test_selftest_has_real_negative_controls(self):
        self.assertEqual(release.self_test(), 0)
        with mock.patch.object(release, "begin_publish"):
            self.assertEqual(release.self_test(), 1, "种掉跳阶段防线时自检必须失败")

    def test_report_binds_candidate_delivery_and_independent_channels(self):
        state = self.candidate()
        delivery = self.root / "build/delivery.json"
        delivery.write_text(json.dumps({"artifacts": {role: {key: data for key, data in value.items() if key != "path"}
                                        for role, value in state["artifacts"].items()},
                                       "matrix": {"fresh_install": {"status": "passed"}}}))
        readback = self.root / "build/readback.json"
        readback.write_text(json.dumps({"source": state["source"], "artifacts": state["artifacts"],
                                       "checks": {"public_ci": {"status": "failed", "reason": "pending"}}}))
        result = release.report(self.root, self.state, readback=readback, delivery=delivery)
        self.assertEqual(result["candidate_delivery"]["fresh_install"]["status"], "passed")
        self.assertEqual(result["channels"]["public_ci"]["status"], "failed")
        self.assertFalse(result["complete"])
        readback.write_text("{}")
        delivery.write_text("{}")
        self.assertEqual(len(release.report(self.root, self.state, readback=readback, delivery=delivery)["blockers"]), 2)

    def test_validate_frozen_and_ota_preflight_reject_state_and_binding_errors(self):
        ready = self.candidate()
        for stage in ("source_open", "source_qualified"):
            value = copy.deepcopy(ready)
            value["stage"] = stage
            self.state.write_text(json.dumps(value))
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                release.validate_frozen(self.root, self.state)
        self.state.write_text(json.dumps(ready))
        with self.assertRaisesRegex(ValueError, "OTA ZIP"):
            release.ota_preflight(self.root, self.state, self.ota, self.dmg)
        with self.assertRaisesRegex(ValueError, "OTA manifest"):
            release.ota_preflight(self.root, self.state, self.dmg, self.archive)
        bad = json.loads(self.ota.read_text())
        bad["version"] = "8.8.8"
        bad["archive"] = {"sha256": release.evidence.sha256_file(self.archive),
                           "size": self.archive.stat().st_size}
        self.ota.write_text(json.dumps(bad))
        self.state.write_text(json.dumps(ready))
        candidate = {"artifacts": ready["candidate_identity"]["artifacts"]}
        with mock.patch.object(release, "validate_frozen", return_value=ready), \
                mock.patch.object(release.release_anchor, "validate_frozen_candidate", return_value=candidate):
            with self.assertRaisesRegex(ValueError, "版本"):
                release.ota_preflight(self.root, self.state, self.ota, self.archive)

    def test_candidate_input_rejects_wrong_types_and_candidate_state_helper_rejects_non_ready(self):
        self.qualify()
        artifacts = self._candidate_artifacts()
        for role in ("app", "dmg", "zip", "ota_manifest"):
            broken = dict(artifacts)
            broken[role] = self.archive if role == "app" else self.app
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "类型错误"):
                release.begin_candidate(self.root, self.state, self.version, broken)
        with self.assertRaisesRegex(ValueError, "candidate state"):
            release.validate_candidate(self.root, json.loads(self.state.read_text()))
        with self.assertRaisesRegex(ValueError, "版本"):
            release.begin_candidate(self.root, self.state, "8.8.8", artifacts)

    def test_candidate_transaction_validation_rejects_bad_status_paths_and_payload(self):
        self.qualify()
        pending = release.begin_candidate(self.root, self.state, self.version, self._candidate_artifacts())
        pending_path = Path(pending["pending_path"])
        for mutation, message in (
                ({"status": "done"}, "status"),
                ({"transaction_id": "other"}, "transaction"),
                ({"pending_path": str(self.root / "other.pending.json")}, "path"),
                ({"candidate": {}}, "payload"),
        ):
            value = json.loads(pending_path.read_text())
            value.update(mutation)
            pending_path.write_text(json.dumps(value))
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, message):
                release.commit_candidate(self.root, self.state, pending["transaction_id"])
            pending_path.write_text(json.dumps(pending))

    def test_report_and_complete_state_boundary_handlers_record_blockers(self):
        value = json.loads(self.state.read_text())
        value["stage"] = "complete"
        value["observations"] = {}
        self.state.write_text(json.dumps(value))
        result = release.report(self.root, self.state)
        self.assertFalse(result["complete"])
        self.assertTrue(any("完成状态缺少已绑定证据" in item for item in result["blockers"]))
        with self.assertRaisesRegex(ValueError, "完成状态缺少已绑定证据"):
            release._bound_complete_observation(value, "readback", None)  # discipline-ok(R5): 直接测试完成态证据绑定边界

    def test_public_snapshot_receipt_rejects_git_policy_environment_and_time_edges(self):
        state = release.validate(self.root, self.state, "source_open")
        receipt = self.public_snapshot_receipt()
        base = json.loads(receipt.read_text())
        cases = (
            ({"snapshot_tree_token": "b" * 40}, "快照.*树"),
            ({"environment": {"required": {}, "scrubbed": [], "git_prefix_excluded": True, "forwarded": {}}}, "环境"),
            ({"started_at": "not-time"}, "时间"),
            ({"ended_at": "2026-11-27T00:00:00"}, "时间"),
        )
        for mutation, message in cases:
            value = copy.deepcopy(base)
            value.update(mutation)
            receipt.write_text(json.dumps(value))
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, message):
                release._public_snapshot_receipt(self.root, state, self.state, receipt)  # discipline-ok(R5): 直接测试公开快照回执校验边界
        receipt.write_text(json.dumps(base))
        with mock.patch.object(release.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "git")), \
                self.assertRaisesRegex(ValueError, "快照目录"):
            release._public_snapshot_receipt(self.root, state, self.state, receipt)  # discipline-ok(R5): 直接测试公开快照目录错误边界
