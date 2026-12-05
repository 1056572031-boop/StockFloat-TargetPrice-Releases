"""Recovery boundaries for the local feedback outbox."""

from __future__ import annotations

import multiprocessing
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

import sf_feedback_outbox as outbox
import sf_feedback_ui as feedback_ui
from PyQt6.QtWidgets import QApplication
from tests._base import SFCase
from tests.test_feedback_pipeline import snapshot


def _hold_recovery_lock(storage_dir: str, ready, release) -> None:
    with outbox._recovery_lock(storage_dir):  # discipline-ok(R5): 进程竞争用例必须直接持有被测恢复锁。
        ready.set()
        release.wait(3)


class FeedbackOutboxRecoveryTests(SFCase):
    def setUp(self) -> None:
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory(prefix="feedback-outbox-recovery-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / "outbox.sqlite3"
        self.objects = self.root / "objects"
        self.objects.mkdir()

    def _legacy_database(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "CREATE TABLE outbox ("
                "outbox_id TEXT PRIMARY KEY, "
                "idempotency_key TEXT NOT NULL UNIQUE, "
                "archive_path TEXT NOT NULL, archive_sha256 TEXT NOT NULL, "
                "archive_size INTEGER NOT NULL, app_version TEXT NOT NULL, "
                "consent_policy_version TEXT NOT NULL, status TEXT NOT NULL, "
                "envelope_json TEXT NOT NULL, receipt_json TEXT, last_error TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute("PRAGMA user_version=2")

    def test_non_sqlite_database_is_quarantined_without_touching_objects(self) -> None:
        self.database.write_bytes(b"not sqlite")
        packet = self.objects / "preserved.zip"
        packet.write_bytes(b"keep")

        store, quarantined = outbox.open_or_recover(self.root)

        self.assertIsNotNone(quarantined)
        self.assertTrue(Path(quarantined).is_file())
        self.assertEqual(packet.read_bytes(), b"keep")
        self.assertEqual(store.pending(), [])

    def test_sidecar_defers_recovery_without_moving_database(self) -> None:
        self.database.write_bytes(b"not sqlite")
        sidecar = Path(str(self.database) + "-wal")
        sidecar.write_bytes(b"busy")

        with self.assertRaises(outbox.OutboxBusy):
            outbox.open_or_recover(self.root)

        self.assertEqual(self.database.read_bytes(), b"not sqlite")
        self.assertEqual(sidecar.read_bytes(), b"busy")
        self.assertEqual(list(self.root.glob("outbox.sqlite3.corrupt-*")), [])

    def test_sidecar_without_main_database_defers_recovery(self) -> None:
        sidecar = Path(str(self.database) + "-wal")
        sidecar.write_bytes(b"orphaned WAL")

        with self.assertRaises(outbox.OutboxBusy):
            outbox.open_or_recover(self.root)

        self.assertFalse(self.database.exists())
        self.assertEqual(sidecar.read_bytes(), b"orphaned WAL")

    def test_interrupted_recovery_runs_while_recovery_lock_is_held(self) -> None:
        store = outbox.FeedbackOutbox(self.database, self.objects)
        observed = []
        real_lock = outbox._recovery_lock  # discipline-ok(R5): 包装真实恢复锁以断言临界区覆盖。

        class TrackingLock:
            active = False

        tracking = TrackingLock()

        @contextmanager
        def tracked_lock(storage_dir):
            with real_lock(storage_dir) as storage:
                tracking.active = True
                try:
                    yield storage
                finally:
                    tracking.active = False

        def recover(*, abandoned=False):
            observed.append((tracking.active, abandoned))
            return 0

        with mock.patch.object(outbox, "_recovery_lock", tracked_lock), \
                mock.patch.object(store, "recover_interrupted", side_effect=recover), \
                mock.patch.object(outbox, "FeedbackOutbox", return_value=store):
            opened, quarantined = outbox.open_or_recover(self.root, recover_interrupted=True)

        self.assertIs(opened, store)
        self.assertIsNone(quarantined)
        self.assertEqual(observed, [(True, True)])

    def test_future_schema_is_rejected_without_quarantine(self) -> None:
        self._legacy_database()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA user_version=999")

        with self.assertRaises(outbox.FutureOutboxSchemaError):
            outbox.open_or_recover(self.root)

        self.assertTrue(self.database.exists())
        self.assertEqual(list(self.root.glob("outbox.sqlite3.corrupt-*")), [])

    def test_recovery_rejects_symlinked_storage_paths_and_missing_flock(self) -> None:
        external = self.root / "external"
        external.mkdir()
        linked = self.root / "linked-storage"
        linked.symlink_to(external, target_is_directory=True)
        with self.assertRaises(outbox.OutboxIncompatibleSchemaError):
            outbox.open_or_recover(linked)
        with mock.patch.object(outbox, "fcntl", None):
            with self.assertRaises(outbox.OutboxBusy):
                outbox.open_or_recover(self.root)

    def test_validation_classifies_bad_sqlite_shapes_without_quarantine(self) -> None:
        self.database.write_bytes(b"not SQLite")
        with self.assertRaises(outbox._ConfirmedOutboxCorruption):  # discipline-ok(R5): 直接验证非 SQLite 文件的私有分类器。
            outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证非 SQLite 文件的私有分类器。
        self.database.unlink()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        with self.assertRaises(outbox._ConfirmedOutboxCorruption):  # discipline-ok(R5): 直接验证恢复分类器对缺 outbox 表的私有结果。
            outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证恢复分类器对缺 outbox 表的私有结果。

        self.database.unlink()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE outbox (outbox_id TEXT PRIMARY KEY)")
        with self.assertRaises(outbox.OutboxIncompatibleSchemaError):  # discipline-ok(R5): 直接验证恢复分类器拒绝未知 schema。
            outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证恢复分类器拒绝未知 schema。

    def test_quarantine_constructor_failure_restores_original_database(self) -> None:
        original = b"not sqlite"
        self.database.write_bytes(original)
        with mock.patch.object(outbox, "FeedbackOutbox", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                outbox.open_or_recover(self.root)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(list(self.root.glob("outbox.sqlite3.corrupt-*")), [])

    def test_validation_rejects_failed_integrity_check(self) -> None:
        self._legacy_database()
        real_connect = outbox.sqlite3.connect

        class IntegrityFailureCursor:
            def fetchall(self):
                return [("not ok",)]

        class IntegrityFailureConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                if "integrity_check" in sql:
                    return IntegrityFailureCursor()
                return self.connection.execute(sql, *args)

            def close(self):
                self.connection.close()

        with mock.patch.object(outbox.sqlite3, "connect",
                               side_effect=lambda *args, **kwargs: IntegrityFailureConnection(
                                   real_connect(*args, **kwargs))):
            with self.assertRaises(outbox._ConfirmedOutboxCorruption):  # discipline-ok(R5): 验证完整性失败的私有恢复分类。
                outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证 immutable 完整性预检失败。

    def test_recovery_lock_rejects_unsafe_descriptor(self) -> None:
        with mock.patch.object(outbox.os, "fstat", return_value=type("Info", (), {"st_mode": 0, "st_uid": -1})()):
            with self.assertRaises(outbox.OutboxBusy):
                with outbox._recovery_lock(self.root):  # discipline-ok(R5): 直接验证私有恢复锁拒绝不安全文件。
                    pass

    def test_validation_rejects_sidecar_extra_schema_and_corrupt_error(self) -> None:
        self.database.write_bytes(b"SQLite format 3\x00" + b"x" * 32)
        sidecar = Path(str(self.database) + "-wal")
        sidecar.write_bytes(b"sidecar")
        with self.assertRaises(outbox.OutboxBusy):
            outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证私有预检的 sidecar 拒绝。
        sidecar.unlink()
        self.database.unlink()
        self._legacy_database()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("ALTER TABLE outbox ADD COLUMN unknown TEXT")
        with self.assertRaises(outbox.OutboxIncompatibleSchemaError):
            outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 直接验证私有预检拒绝未知列。
        corrupt = sqlite3.DatabaseError("corrupt")
        corrupt.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        self.assertTrue(outbox._is_corrupt_database_error(corrupt))  # discipline-ok(R5): 验证私有 SQLite 损坏码分类。

    def test_diagnostics_quarantine_scan_absorbs_directory_io_error(self) -> None:
        with mock.patch.object(Path, "iterdir", side_effect=OSError("denied")):
            self.assertEqual(outbox._quarantine_summary(self.database), ([], False))  # discipline-ok(R5): 验证私有诊断扫描 I/O 降级。

    def test_validation_maps_sqlite_corrupt_error_to_confirmed_corruption(self) -> None:
        self._legacy_database()
        real_connect = outbox.sqlite3.connect
        corrupt = sqlite3.DatabaseError("database disk image is malformed")
        corrupt.sqlite_errorcode = sqlite3.SQLITE_CORRUPT

        class CorruptConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, *_args, **_kwargs):
                raise corrupt

            def close(self):
                self.connection.close()

        with mock.patch.object(outbox.sqlite3, "connect",
                               side_effect=lambda *args, **kwargs: CorruptConnection(
                                   real_connect(*args, **kwargs))):
            with self.assertRaises(outbox._ConfirmedOutboxCorruption):  # discipline-ok(R5): 验证 SQLite 损坏码映射为私有隔离分类。
                outbox._validate_existing_outbox(self.database)  # discipline-ok(R5): 验证 SQLite 损坏码映射为私有隔离分类。

    def test_legacy_schema_migrates_without_quarantine(self) -> None:
        self._legacy_database()

        store, quarantined = outbox.open_or_recover(self.root)

        self.assertIsNone(quarantined)
        self.assertEqual(store.pending(), [])
        with closing(sqlite3.connect(self.database)) as connection:
            names = {row[1] for row in connection.execute("PRAGMA table_info(outbox)")}
        self.assertTrue(
            {"lease_token", "lease_kind", "lease_until", "lease_fence"}.issubset(names)
        )

    def test_recovery_lock_rejects_second_process(self) -> None:
        ready = multiprocessing.Event()
        release = multiprocessing.Event()
        holder = multiprocessing.Process(target=_hold_recovery_lock, args=(str(self.root), ready, release))
        holder.start()
        self.addCleanup(release.set)
        self.addCleanup(lambda: holder.join(3))
        self.assertTrue(ready.wait(3))

        with self.assertRaises(outbox.OutboxBusy):
            outbox.open_or_recover(self.root)

    def test_diagnostics_reports_limited_quarantine_metadata(self) -> None:
        self.database.write_bytes(b"not sqlite")
        _store, quarantined = outbox.open_or_recover(self.root)

        summary = outbox.read_diagnostics(self.database, self.objects)

        self.assertEqual(summary["quarantined_outboxes"], [
            {"name": Path(quarantined).name, "mtime_ns": Path(quarantined).stat().st_mtime_ns}
        ])
        self.assertFalse(summary["quarantined_outboxes_truncated"])


class FeedbackDialogRecoveryTests(SFCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory(prefix="feedback-dialog-recovery-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)

    def test_open_failure_logs_whitelisted_category_without_exception_text(self) -> None:
        with mock.patch("sf_feedback_ui.open_or_recover", side_effect=outbox.OutboxBusy("/private/secret")), \
                mock.patch("sf_feedback_ui.log_line") as logged, \
                mock.patch("sf_system_alert.show_alert", return_value=None):
            dialog = self.track_widget(feedback_ui.FeedbackDialog(
                snapshot=snapshot(), storage_dir=self.temporary.name, endpoint="https://receiver.example"))
        self.assertEqual(dialog.last_error, "configuration_or_storage_unavailable")
        records = [call.args[0] for call in logged.call_args_list]
        self.assertTrue(any("phase=outbox_open category=outbox_busy isolated=0" in item for item in records))
        self.assertFalse(any("/private/secret" in item for item in records))

    def test_open_category_maps_only_safe_allowlist(self) -> None:
        cases = [
            (outbox.OutboxBusy("busy"), "outbox_busy"),
            (outbox.FutureOutboxSchemaError("future"), "future_schema"),
            (outbox.OutboxIncompatibleSchemaError("schema"), "incompatible_schema"),
            (PermissionError("denied"), "permission"),
            (sqlite3.DatabaseError("sqlite"), "sqlite_error"),
            (OSError("io"), "io"),
            (RuntimeError("secret payload"), "unexpected"),
        ]
        for exc, category in cases:
            with self.subTest(category=category):
                self.assertEqual(feedback_ui._outbox_open_category(exc), category)  # discipline-ok(R5): 验证用户日志前的私有脱敏分类器。

    def test_successful_recovery_logs_without_quarantine_path(self) -> None:
        root = Path(self.temporary.name)
        store = outbox.FeedbackOutbox(root / "outbox.sqlite3", root / "objects")
        with mock.patch("sf_feedback_ui.open_or_recover", return_value=(store, root / "outbox.sqlite3.corrupt-private")), \
                mock.patch("sf_feedback_ui.log_line") as logged, \
                mock.patch("sf_system_alert.show_alert", return_value=None):
            dialog = self.track_widget(feedback_ui.FeedbackDialog(
                snapshot=snapshot(), storage_dir=root, endpoint="https://receiver.example"))
        self.assertNotEqual(dialog.last_error, "configuration_or_storage_unavailable")
        records = [call.args[0] for call in logged.call_args_list]
        self.assertTrue(any("phase=outbox_open category=recovered isolated=1" in item for item in records))
        self.assertFalse(any("corrupt-private" in item for item in records))
