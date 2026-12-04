"""Retire only finished, owned updater work; never destroy recovery material."""
import os
from pathlib import Path
import shutil
import tempfile
import time
from unittest import mock

import sf_update
from tests._base import SFCase
from tests.test_update_helper import _HelperCase


class UpdateCleanupQualityTests(SFCase):
    def test_failed_real_helper_leaves_no_unpack_app_in_staging(self):
        case = _HelperCase()
        case.setUp()
        self.addCleanup(shutil.rmtree, case.tmp, True)
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        archive = case.build_archive()
        with tempfile.TemporaryDirectory(prefix="sf_recovery_") as recovery, \
                mock.patch.dict(os.environ, {"TMPDIR": recovery}):
            self.assertEqual(case.station(archive), "new_app_signature_invalid")
            self.assertEqual(list(case.work.glob("unpack.*")), [])
            self.assertTrue(list(Path(recovery).rglob("*.app.stale")))
            self.assertTrue(case.old.is_dir())

    def test_aged_orphan_is_moved_but_active_work_and_unknown_dirs_survive(self):
        with tempfile.TemporaryDirectory() as root:
            staging, destination = Path(root) / "updates", Path(root) / "recovery"
            staging.mkdir()
            orphan = staging / "unpack.ABC123"
            active = staging / "unpack.DEF456"
            unknown = staging / "my-important-folder"
            for directory in (orphan, active, unknown):
                directory.mkdir()
                (directory / "payload").write_bytes(b"12345")
            active.with_name(active.name + ".owner").write_text(str(os.getpid()), encoding="ascii")
            old = time.time() - 7200
            for directory in (orphan, active, unknown):
                os.utime(directory, (old, old))
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)):
                report = sf_update.prune_staging_residue(grace_sec=3600, dest_root=str(destination))
            self.assertFalse(orphan.exists())
            self.assertTrue((destination / orphan.name / "payload").is_file())
            self.assertTrue(active.exists())
            self.assertTrue(unknown.exists())
            self.assertEqual(report["moved_bytes"], 5)

    def test_residue_reason_respects_grace_current_version_and_known_shapes(self):
        cases = {
            "old.zip.part": "part",
            "old.part-1-2": "legacy-part",
            "old.zip.resume.json": "resume",
            "state.json.tmp-1-2": "state-tmp",
            "Skyrocket-older.zip": "old-zip",
            "StockFloatTargetPrice-older.zip": "old-zip",
        }
        for name, reason in cases.items():
            self.assertEqual(sf_update.residue_reason(name, 3601, "current"), reason)
        self.assertIsNone(sf_update.residue_reason("Skyrocket-current.zip", 3601, "current"))
        self.assertIsNone(sf_update.residue_reason("old.zip.part", 10, "current"))
        for name in ("update-result.json", "update_helper-test.sh", "notes.txt"):
            self.assertIsNone(sf_update.residue_reason(name, 3601, "current"))

    def test_week_old_helper_and_handoff_ack_require_strict_shapes(self):
        now = 1_800_000_000.0
        week = 7 * 24 * 3600
        old_ns = int((now - week - 1) * 1_000_000_000)
        fresh_ns = int((now - 1) * 1_000_000_000)
        old_helper = "update_helper-%019d.sh" % old_ns
        fresh_helper = "update_helper-%019d.sh" % fresh_ns
        old_ack = "handoff-0123456789abcdef0123456789abcdef.ack.json"

        self.assertEqual(sf_update.residue_reason(
            old_helper, 10 ** 9, "current", now=now), "old-helper")
        self.assertIsNone(sf_update.residue_reason(
            fresh_helper, 10 ** 9, "current", now=now))
        self.assertIsNone(sf_update.residue_reason(
            old_helper, 10 ** 9, "current"),
            "without now the new helper shape must remain unrecognized")
        self.assertIsNone(sf_update.residue_reason(
            "update_helper-1234567890.sh", 10 ** 9, "current", now=now),
            "ten-digit legacy helper names must remain unrecognized")
        self.assertEqual(sf_update.residue_reason(
            old_ack, week + 1, "current", now=now), "old-handoff-ack")
        self.assertIsNone(sf_update.residue_reason(
            old_ack, week - 1, "current", now=now))

    def test_prune_uses_helper_name_time_but_ack_mtime(self):
        now = 1_800_000_000.0
        week = 7 * 24 * 3600
        old_ns = int((now - week - 1) * 1_000_000_000)
        fresh_ns = int((now - 1) * 1_000_000_000)
        old_helper = "update_helper-%019d.sh" % old_ns
        fresh_helper = "update_helper-%019d.sh" % fresh_ns
        old_ack = "handoff-0123456789abcdef0123456789abcdef.ack.json"
        with tempfile.TemporaryDirectory() as root:
            staging, destination = Path(root) / "updates", Path(root) / "recovery"
            staging.mkdir()
            for name in (old_helper, fresh_helper, old_ack):
                (staging / name).write_text("artifact", encoding="ascii")
            ancient = now - 30 * 24 * 3600
            os.utime(staging / fresh_helper, (ancient, ancient))
            os.utime(staging / old_ack, (now - week - 1, now - week - 1))
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)), \
                    mock.patch.object(sf_update.time, "time", return_value=now):
                report = sf_update.prune_staging_residue(
                    installed_version="current", dest_root=str(destination))
            self.assertTrue((staging / fresh_helper).exists(),
                            "a new helper copy is retained despite an old mtime")
            self.assertFalse((staging / old_helper).exists())
            self.assertFalse((staging / old_ack).exists())
            self.assertTrue((destination / old_helper).is_file())
            self.assertTrue((destination / old_ack).is_file())
            self.assertEqual({item["name"] for item in report["moved"]},
                             {old_helper, old_ack})

    def test_prune_preserves_sequenced_cached_package_and_resume_parts(self):
        with tempfile.TemporaryDirectory() as root:
            staging = Path(root) / "updates"
            destination = Path(root) / "recovery"
            staging.mkdir()
            names = ("Skyrocket-9.9.9-s12-abcdef12.zip",
                     "Skyrocket-9.9.9-s12-abcdef12.zip.part",
                     "Skyrocket-9.9.9-s12-abcdef12.zip.resume.json")
            for name in names:
                path = staging / name
                path.write_bytes(b"cache")
                old = time.time() - 7200
                os.utime(path, (old, old))
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)):
                sf_update.prune_staging_residue(installed_version="1.0.0", grace_sec=3600,
                                                dest_root=str(destination))
            for name in names:
                self.assertTrue((staging / name).exists(), name)

    def test_prune_reports_current_package_and_move_errors(self):
        with tempfile.TemporaryDirectory() as root:
            staging = Path(root) / "updates"
            destination = Path(root) / "recovery"
            staging.mkdir()
            current = staging / "Skyrocket-current.zip"
            old = staging / "old.zip.part"
            current.write_bytes(b"keep")
            old.write_bytes(b"move")
            old_time = time.time() - 7200
            os.utime(old, (old_time, old_time))
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)), \
                 mock.patch.object(sf_update.os, "replace", side_effect=OSError("cross-device")), \
                 mock.patch.object(sf_update.shutil, "move", side_effect=OSError("copy failed")):
                report = sf_update.prune_staging_residue(
                    installed_version="current", grace_sec=3600, dest_root=str(destination))
            self.assertTrue(current.exists())
            self.assertTrue(any("old.zip.part" in item for item in report["errors"]))
            self.assertTrue(any(item["name"] == current.name for item in report["held_back"]))

    def test_inventory_reports_staging_and_rollback_sizes(self):
        with tempfile.TemporaryDirectory() as root:
            staging = Path(root) / "updates"
            apps = Path(root) / "Applications"
            staging.mkdir()
            apps.mkdir()
            (staging / "partial.zip.part").write_bytes(b"123")
            rollback = apps / ".Skyrocket.rollback-1"
            rollback.mkdir()
            (rollback / "payload").write_bytes(b"12345")
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)):
                result = sf_update.update_storage_inventory(str(apps))
            self.assertEqual(result["staging_bytes"], 3)
            self.assertEqual(result["rollback_bytes"], 5)
            self.assertEqual(result["rollback_apps"][0]["name"], rollback.name)

    def test_peek_does_not_delete_but_consume_does(self):
        with tempfile.TemporaryDirectory() as root:
            staging = Path(root) / "updates"
            staging.mkdir()
            result = staging / "update-result.json"
            result.write_text('{"status":"installed","message":"ok"}', encoding="utf-8")
            with mock.patch.object(sf_update, "UPDATE_STAGING_DIR", str(staging)):
                self.assertEqual(sf_update.peek_install_result()["status"], "installed")
                self.assertTrue(result.exists())
                self.assertEqual(sf_update.consume_install_result()["message"], "ok")
                self.assertFalse(result.exists())
