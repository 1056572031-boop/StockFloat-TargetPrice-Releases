"""Offline end-to-end rehearsal for the bound release flow.

This test deliberately uses a temporary Git release root and injects only the
external seams: the public-snapshot command, OTA readback, and local step
performer.  It never contacts a remote, installs an app, or calls a publisher.
"""
from __future__ import annotations

import hashlib
import json
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from tests._base import SFCase

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

from tools import ota_protocol  # noqa: E402
from tools import public_release  # noqa: E402
from tools import release_anchor  # noqa: E402
from tools import release_resume  # noqa: E402
from tools import release_state  # noqa: E402


PRODUCTION_BUILD_RELEASE_SHA256 = "8002b7d89a2c93328818428f9bb8b60f841fef2b4067062381705f57906ddc23"


def _ignore_copy(_directory: str, names: list[str]) -> set[str]:
    # .qoder（并行工作树，可达数百 MB）与 dist（打包产物）都不进版本库、夹具也不用；
    # 带上它们时满载回归下复制 + git add + 清理会超过单用例 60 秒上限（2026-11-30 两轮实测）。
    ignored = {".git", ".venv", "build", "dist", "outputs", ".qoder", "__pycache__", "node_modules", ".wrangler"}
    return ignored.intersection(names)


class ReleaseFlowE2E(SFCase):
    """Exercise the existing release functions without external release actions."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="sf-release-flow-e2e-")
        self.root = (Path(self.temp.name) / "release-root").resolve()
        shutil.copytree(REPO, self.root, ignore=_ignore_copy)
        self.env = release_state.gate_stamp.git_env()
        self.env.update(
            GIT_AUTHOR_NAME="Offline fixture",
            GIT_AUTHOR_EMAIL="offline@example.test",
            GIT_COMMITTER_NAME="Offline fixture",
            GIT_COMMITTER_EMAIL="offline@example.test",
        )
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "offline release fixture")
        self.version = public_release.APP_VERSION
        self.state_path = self.root / "build" / "release-state.json"
        self.anchor_path = self.root / "build" / "release-anchor.json"
        self.root.joinpath("build").mkdir(exist_ok=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )

    def make_snapshot_receipt(self) -> Path:
        receipt = self.root / "build" / "public-snapshot-receipt.json"
        snapshot = self.root / "build" / "offline-public-snapshot"
        snapshot.mkdir(parents=True)
        (snapshot / "snapshot.txt").write_text("offline public snapshot\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "public-source"], cwd=snapshot,
                       env=self.env, check=True, capture_output=True, text=True)
        subprocess.run(["git", "add", "snapshot.txt"], cwd=snapshot, env=self.env,
                       check=True, capture_output=True, text=True)
        subprocess.run(["git", "commit", "-qm", "offline public snapshot"], cwd=snapshot,
                       env=self.env, check=True, capture_output=True, text=True)
        command = [sys.executable, "-c", "print('offline snapshot regression')"]
        result = subprocess.run(command, cwd=snapshot, env=self.env,
                                check=True, capture_output=True, text=True)
        log_path = receipt.with_suffix(".log")
        log_path.write_text(result.stdout, encoding="utf-8")
        anchor = release_anchor.load_anchor(self.anchor_path, root=self.root)
        now = "2026-01-01T00:00:00+00:00"
        public_release._atomic_json(  # discipline-ok(R5): 构造离线快照回执必须复用生产原子写入边界
            receipt,
            {
                "schema_version": 1,
                "status": "passed",
                "anchor_id": anchor["anchor_id"],
                "anchor_digest": release_anchor.anchor_digest(anchor),
                "source_identity": anchor["source_identity"],
                "snapshot_tree_token": subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=snapshot, env=self.env,
                    check=True, capture_output=True, text=True,
                ).stdout.strip(),
                "snapshot_path": str(snapshot.resolve()),
                "export_policy_token": public_release._snapshot_export_policy_token(),  # discipline-ok(R5): 回执必须绑定生产快照导出策略 token
                "argv": command,
                "environment": {
                    "required": {"SF_PUBLIC_REGRESSION": "1", "QT_QPA_PLATFORM": "offscreen"},
                    "scrubbed": list(public_release.SNAPSHOT_SCRUBBED_ENV),
                    "git_prefix_excluded": True,
                    "forwarded": {},
                },
                "log_path": str(log_path.resolve()),
                "log_sha256": release_state.evidence.sha256_file(log_path),
                "started_at": now,
                "ended_at": now,
                "exit_code": result.returncode,
                "inflight": False,
            },
        )
        return receipt

    def make_candidate_assets(self) -> dict[str, Path]:
        app = self.root / "build" / "Skyrocket.app"
        contents = app / "Contents"
        contents.mkdir(parents=True)
        (contents / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": self.version})
        )
        (app / "payload").write_bytes(b"offline app")
        dmg = self.root / "build" / f"Skyrocket-{self.version}.dmg"
        dmg.write_bytes(b"offline dmg")
        archive = self.root / "build" / f"Skyrocket-{self.version}-macos.zip"
        archive.write_bytes(b"offline zip")
        manifest = self.root / "build" / "online-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": self.version,
                    "archive": {
                        "sha256": release_state.evidence.sha256_file(archive),
                        "size": archive.stat().st_size,
                        "url": "https://offline.invalid/" + archive.name,
                    },
                }
            ),
            encoding="utf-8",
        )
        return {"app": app, "dmg": dmg, "zip": archive, "ota_manifest": manifest}

    def make_quality_record(self, state: dict) -> Path:
        record = self.root / "build" / "quality.json"
        roles = {}
        for role, item in state["artifacts"].items():
            roles[role] = {"path": item["path"]}
            roles[role].update(
                {
                    key: item[key]
                    for key in ("sha256", "entries", "kind", "content_sha256")
                    if key in item
                }
            )
        record.write_text(
            json.dumps(
                {
                    "version": self.version,
                    "release_artifacts": {"version": self.version, "roles": roles},
                    "release_qualification": {"stage": "pre_release"},
                }
            ),
            encoding="utf-8",
        )
        record.with_suffix(".manifest.json").write_text("{}\n", encoding="utf-8")
        return record

    def qualify_and_freeze_candidate(self) -> tuple[dict, dict[str, Path]]:
        release_state.init_state(
            self.root,
            self.state_path,
            self.version,
            anchor_path=self.anchor_path,
        )
        receipt = self.make_snapshot_receipt()
        with mock.patch.object(release_state.gate_stamp, "check", return_value=(True, "offline")), \
                mock.patch.object(release_state, "check_coverage"), \
                mock.patch.object(release_state.public_docs_check, "problems", return_value=[]):
            qualified = release_state.prepare_source(
                self.root, self.state_path, self.version, receipt
            )
        artifacts = self.make_candidate_assets()
        pending = release_state.begin_candidate(
            self.root, self.state_path, self.version, artifacts
        )
        ready = release_state.commit_candidate(
            self.root, self.state_path, pending["transaction_id"]
        )
        self.assertEqual(ready["stage"], "candidate_ready")
        self.assertEqual(qualified["stage"], "source_qualified")
        return ready, artifacts

    def test_e2e_snapshot_fixture_does_not_run_public_history_audit(self):
        with mock.patch.object(
            public_release,
            "export_source",
            side_effect=AssertionError("E2E must use the lightweight offline snapshot path"),
        ), mock.patch.object(
            public_release,
            "audit_history",
            side_effect=AssertionError("E2E must not repeat public history auditing"),
        ):
            self.qualify_and_freeze_candidate()

    def test_offline_release_flow_binds_snapshot_candidate_recovery_ota_and_pending_report(self):
        state, artifacts = self.qualify_and_freeze_candidate()

        evidence_dir = self.root / "build" / "resume-evidence"
        steps = [("offline-step", True, [sys.executable, "-c", "print('offline step')"])]
        marker, _token = release_resume._start_inflight(  # discipline-ok(R5): only the private inflight seam can create a crash-recovery marker
            evidence_dir, "offline-step", {"anchor_id": state["anchor_id"]}
        )
        runner = mock.Mock(
            return_value=SimpleNamespace(returncode=0, stdout=b"offline step\n")
        )
        with self.assertRaisesRegex(ValueError, "inflight"):
            release_resume.run_steps(
                self.root,
                evidence_dir,
                steps,
                "offline",
                apply=True,
                runner=runner,
                out=lambda _line: None,
                binding={"anchor_id": state["anchor_id"]},
            )
        runner.assert_not_called()
        self.assertTrue(marker.exists())
        marker.unlink()
        self.assertEqual(
            release_resume.run_steps(
                self.root,
                evidence_dir,
                steps,
                "offline",
                apply=True,
                runner=runner,
                out=lambda _line: None,
                binding={"anchor_id": state["anchor_id"]},
            ),
            0,
        )
        self.assertEqual(release_resume.step_rc(evidence_dir, "offline-step"), 0)

        anchor = {"id": state["anchor_id"], "digest": state["anchor_digest"]}
        candidate = {
            "digest": state["candidate_identity"]["candidate_digest"],
            "zip": artifacts["zip"].read_bytes(),
        }
        same_receipt = self.root / "build" / "ota-same.json"
        same_store = ota_protocol.OtaReceiptStore(
            same_receipt, anchor, candidate["digest"]
        )
        same_store.begin("zip_upload_or_reuse", str(artifacts["zip"]), ["offline", "upload"], "offline")
        same_store.finish("zip_upload_or_reuse", candidate_bytes=candidate["zip"])
        performed: list[str] = []
        resumed = ota_protocol.resume_ota_substep(
            anchor,
            candidate,
            same_store,
            remote_reader=lambda _step: candidate["zip"],
            perform=performed.append,
        )
        self.assertEqual(resumed["resume_from"], "zip_readback")
        self.assertEqual(performed, ["zip_readback"])

        for remote, message in ((b"different zip", "different"), (None, "unknown")):
            receipt = self.root / "build" / f"ota-{message}.json"
            store = ota_protocol.OtaReceiptStore(receipt, anchor, candidate["digest"])
            store.begin("zip_upload_or_reuse", str(artifacts["zip"]), ["offline", "upload"], "offline")
            store.finish("zip_upload_or_reuse", candidate_bytes=candidate["zip"])
            reader = (lambda _step, value=remote: value)
            if remote is None:
                reader = lambda _step: (_ for _ in ()).throw(TimeoutError("offline"))
            with self.assertRaisesRegex(ValueError, message):
                ota_protocol.resume_ota_substep(
                    anchor,
                    candidate,
                    store,
                    remote_reader=reader,
                    perform=lambda _step: self.fail("OTA write must not run"),
                )

        record = self.make_quality_record(state)
        freeze_receipt = self.root / "build" / "candidate-freeze-receipt.json"
        freeze_receipt.write_text("offline candidate freeze\n", encoding="utf-8")
        quality_ref = release_state.reference(record)
        frozen_ref = release_state.reference(freeze_receipt)
        with mock.patch.object(release_state.evidence, "verify_release_candidate", return_value=[]), \
                mock.patch.object(release_state, "candidate_evidence", return_value=(quality_ref, frozen_ref)):
            bound = release_state.bind_candidate_evidence(
                self.root, self.state_path, record
            )
            pending = release_state.begin_publish(
                self.root, self.state_path, record
            )
        self.assertEqual(bound["stage"], "candidate_ready")
        self.assertEqual(pending["stage"], "released_pending_acceptance")
        self.assertEqual(pending["observations"]["publish_quality"], quality_ref)
        self.assertEqual(
            pending["observations"]["publish_manifest"],
            release_state.reference(record.with_suffix(".manifest.json")),
        )

        report = release_state.report(self.root, self.state_path, record)
        self.assertEqual(report["recorded_stage"], "released_pending_acceptance")
        self.assertFalse(report["complete"])
        self.assertIn("publish_quality", report["observations"])
        self.assertIn("publish_manifest", report["observations"])
        self.assertNotIn("complete", [item["to"] for item in pending["history"]])

    def _production_qualification_guard(self) -> str:
        """Extract the pinned production qualification stage for offline execution."""
        source = (REPO / "build_release.sh").read_text(encoding="utf-8")
        stage_start = source.index(
            'if [ "$LOCAL_ONLY" -eq 0 ]; then\n',
            source.index('step_begin "正式资格检查与发布状态切换"'),
        )
        stage_end = source.index("\n# BEGIN publish_desktop_dmg", stage_start)
        return source[stage_start:stage_end]

    def test_production_qualification_stage_matches_reviewed_baseline(self):
        """Extract only a production script whose full reviewed baseline matches."""
        source_bytes = (REPO / "build_release.sh").read_bytes()
        self.assertEqual(
            hashlib.sha256(source_bytes).hexdigest(),
            PRODUCTION_BUILD_RELEASE_SHA256,
            "update the reviewed production baseline before changing this offline harness",
        )
        fragment = self._production_qualification_guard()
        self.assertIn('tools/quality_evidence.py qualify "$QUALITY_RECORD"', fragment)

    def test_failed_qualification_blocks_all_irreversible_steps(self):
        """A failed qualification stops the actual production stage before each seam."""
        fragment = self._production_qualification_guard()
        stubs = self.root / "offline-stubs"
        stubs.mkdir()
        qualification = stubs / "python"
        qualification.write_text(
            "#!/bin/sh\n"
            "if [ \"$2\" = qualify ]; then\n"
            "  touch \"$SF_OFFLINE_ROOT/qualification-called\"\n"
            "  exit 1\n"
            "fi\n"
            "if [ \"$2\" = candidate ]; then\n"
            "  touch \"$SF_OFFLINE_ROOT/candidate-called\"\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        qualification.chmod(0o755)
        downstream = {}
        for name in ("candidate", "install", "publish"):
            stub = stubs / name
            stub.write_text(
                "#!/bin/sh\n"
                "touch \"$SF_OFFLINE_ROOT/" + name + "-called\"\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            downstream[name] = stub

        quality_record = self.root / "incomplete-quality.json"
        limitations = self.root / "limitations.json"
        limitations.write_text("offline limitations\n", encoding="utf-8")
        old_app = self.root / "old.app"
        old_app.mkdir()
        harness = self.root / "build" / "production-qualification-boundary.sh"
        harness.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "LOCAL_ONLY=0\n"
            "VENV_PY=\"$SF_QUALIFICATION_EXECUTOR\"\n"
            "QUALITY_RECORD=\"$SF_OFFLINE_ROOT/incomplete-quality.json\"\n"
            "USE_PREPARED=0\n"
            "RELEASE_STATE=\"$SF_OFFLINE_ROOT/release-state.json\"\n"
            "VERSION=offline\n"
            "PROJ=\"$SF_OFFLINE_ROOT\"\n"
            "APP_BUNDLE=Skyrocket.app\n"
            "DMG_OUT=\"$SF_OFFLINE_ROOT/offline.dmg\"\n"
            "UPDATE_ZIP=\"$SF_OFFLINE_ROOT/offline.zip\"\n"
            "UPDATE_JSON=\"$SF_OFFLINE_ROOT/offline.json\"\n"
            + fragment
            + "\"$SF_CANDIDATE\"\n"
            + "\"$SF_INSTALL\"\n"
            + "\"$SF_PUBLISH\"\n",
            encoding="utf-8",
        )
        harness.chmod(0o755)
        env = release_state.gate_stamp.git_env()
        env.update(
            HOME=str(self.root / "home"),
            TMPDIR=str(self.root / "tmp"),
            SF_OFFLINE_ROOT=str(self.root),
            SF_QUALIFICATION_EXECUTOR=str(qualification),
            SF_RELEASE_LIMITATIONS=str(limitations),
            SF_RELEASE_OLD_APP=str(old_app),
            SF_CANDIDATE=str(downstream["candidate"]),
            SF_INSTALL=str(downstream["install"]),
            SF_PUBLISH=str(downstream["publish"]),
        )
        result = subprocess.run(
            ["/bin/bash", str(harness)], cwd=self.root, env=env,
            capture_output=True, text=True,
        )
        self.assertTrue((self.root / "qualification-called").exists())
        self.assertFalse((self.root / "candidate-called").exists())
        self.assertFalse((self.root / "install-called").exists())
        self.assertFalse((self.root / "publish-called").exists())
        self.assertEqual(result.returncode, 1, result.stderr)


if __name__ == "__main__":
    import unittest

    unittest.main()
