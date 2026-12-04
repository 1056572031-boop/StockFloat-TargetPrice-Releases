"""F7/F8 RED: recover corrupt target-tick stores and atomically write config backups."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sf_config
import sf_target_tick_store
from sf_target_tick_store import TargetTickStore
from tests._base import SFCase


class TargetStoreRecoveryTests(SFCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(prefix="sf_task5_store_")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "target_ticks.sqlite"

    def test_healthy_database_is_opened_in_place(self):
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])
        before = self.path.stat().st_mtime_ns

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 读取延迟导入模块的公开恢复入口，避免启动时循环依赖。

        self.assertIsNone(recovered)
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        self.assertEqual(list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-*")), [])

    def test_corrupt_database_is_quarantined_and_recreated(self):
        self.path.write_bytes(b"not a sqlite database")

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 读取延迟导入模块的公开恢复入口，避免启动时循环依赖。

        self.assertIsNotNone(recovered)
        quarantined = list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-????????????????????????????????"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(Path(recovered), quarantined[0])
        self.assertEqual(quarantined[0].read_bytes(), b"not a sqlite database")
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])

    def test_healthy_wal_store_is_not_quarantined_or_modified(self):
        with TargetTickStore(self.path) as store:
            store._db.execute("PRAGMA journal_mode=WAL")  # discipline-ok(R5): 构造带未检查点 WAL 的真实持久库。
            store._db.execute("INSERT INTO target_ticks(code, payload, size) VALUES (?, ?, ?)",  # discipline-ok(R5): 将行写入 WAL 而不依赖业务层序列化。
                              ("sh600519", "{}", 2))  # discipline-ok(R5): 将行写入 WAL 而不依赖业务层序列化。
            sidecars = [self.path, self.path.with_name(self.path.name + "-wal")]
            before = {path: path.read_bytes() for path in sidecars if path.exists()}
            recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实健康库验证入口。
            after = {path: path.read_bytes() for path in sidecars if path.exists()}

        self.assertIsNone(recovered)
        self.assertEqual(after, before)
        self.assertEqual(list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-*")), [])

    def test_probe_checks_the_tick_table_not_only_the_schema(self):
        with TargetTickStore(self.path) as store:
            store._db.execute("DROP TABLE target_ticks")  # discipline-ok(R5): 构造 schema 可读但目标队列表缺失的损坏形态。

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实探测和隔离恢复入口。

        self.assertIsNotNone(recovered)
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])

    def test_probe_recovers_when_required_index_is_missing(self):
        with TargetTickStore(self.path) as store:
            store._db.execute("DROP INDEX target_ticks_code_id")  # discipline-ok(R5): 构造表存在但按股票读取索引缺失的专用库损坏形态。

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实只读 schema 验证与恢复入口。

        self.assertIsNotNone(recovered)
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])

    def test_probe_recovers_when_required_index_has_wrong_column_order(self):
        with TargetTickStore(self.path) as store:
            store._db.execute("DROP INDEX target_ticks_code_id")  # discipline-ok(R5): 改造索引前先移除真实队列索引。
            store._db.execute("CREATE INDEX target_ticks_code_id ON target_ticks(id, code)")  # discipline-ok(R5): 构造名称正确但列顺序错误的索引形态。

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实只读 index schema 验证与恢复入口。

        self.assertIsNotNone(recovered)
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])

    def test_probe_recovers_when_id_is_not_autoincrement_primary_key(self):
        connection = sqlite3.connect(self.path)
        connection.executescript(
            "CREATE TABLE target_ticks ("
            "id INTEGER, code TEXT NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL);"
            "CREATE INDEX target_ticks_code_id ON target_ticks(code, id);"
        )
        connection.close()

        recovered = __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实 schema 探测，覆盖 id 主键/AUTOINCREMENT 契约。

        self.assertIsNotNone(recovered)
        with TargetTickStore(self.path) as store:
            self.assertEqual(store.read_global(), [])

    def test_validator_rejects_a_missing_table_definition(self):
        self.path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 128)

        class Cursor:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return self.rows[0] if self.rows else None

        class Connection:
            def execute(self, query):
                if query.startswith("PRAGMA table_info"):
                    return Cursor([(0, "id", "INTEGER", 0, None, 1),
                                   (1, "code", "TEXT", 1, None, 0),
                                   (2, "payload", "TEXT", 1, None, 0),
                                   (3, "size", "INTEGER", 1, None, 0)])
                if query.startswith("SELECT sql FROM sqlite_master"):
                    return Cursor([])
                if query.startswith("PRAGMA index_list"):
                    return Cursor([(0, "target_ticks_code_id", 0)])
                if query.startswith("PRAGMA index_info"):
                    return Cursor([(0, 0, "code"), (1, 1, "id")])
                if query.startswith("PRAGMA integrity_check"):
                    return Cursor([("ok",)])
                return Cursor([])

            def close(self):
                pass

        with mock.patch.object(sf_target_tick_store.sqlite3, "connect", return_value=Connection()):
            with self.assertRaisesRegex(sf_target_tick_store.StoreSchemaError, "AUTOINCREMENT"):
                sf_target_tick_store._validate_existing_database(self.path)  # discipline-ok(R5): 模拟 sqlite_master 缺失目标表定义，验证 fail-closed 分支。

    def test_validator_rejects_a_non_ok_integrity_result(self):
        self.path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 128)

        class Cursor:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return self.rows[0] if self.rows else None

        class Connection:
            def execute(self, query):
                if query.startswith("PRAGMA table_info"):
                    return Cursor([(0, "id", "INTEGER", 0, None, 1),
                                   (1, "code", "TEXT", 1, None, 0),
                                   (2, "payload", "TEXT", 1, None, 0),
                                   (3, "size", "INTEGER", 1, None, 0)])
                if query.startswith("SELECT sql FROM sqlite_master"):
                    return Cursor([("CREATE TABLE target_ticks (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL)",)])
                if query.startswith("PRAGMA index_list"):
                    return Cursor([(0, "target_ticks_code_id", 0)])
                if query.startswith("PRAGMA index_info"):
                    return Cursor([(0, 0, "code"), (1, 1, "id")])
                if query.startswith("PRAGMA integrity_check"):
                    return Cursor([("corrupt page",)])
                return Cursor([])

            def close(self):
                pass

        with mock.patch.object(sf_target_tick_store.sqlite3, "connect", return_value=Connection()):
            with self.assertRaises(sf_target_tick_store.StoreSchemaError):
                sf_target_tick_store._validate_existing_database(self.path)  # discipline-ok(R5): 直接注入 integrity_check 非 ok 的只读验证边界。

    def test_locked_database_is_not_moved_or_recreated(self):
        with TargetTickStore(self.path):
            pass
        lock = sqlite3.connect(self.path, isolation_level=None, timeout=0.05)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")

        with self.assertRaises(sqlite3.OperationalError):
            __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 验证锁定库不得进入隔离路径。

        self.assertTrue(self.path.exists())
        self.assertEqual(list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-*")), [])

    def test_corrupt_database_moves_sqlite_sidecars_with_the_database(self):
        self.path.write_bytes(b"not a sqlite database")
        for suffix in ("-journal", "-wal", "-shm"):
            self.path.with_name(self.path.name + suffix).write_bytes(suffix.encode())

        __import__("sf_target_tick_store").open_or_recover(self.path)

        quarantined = list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-????????????????????????????????"))
        self.assertEqual(len(quarantined), 1)
        for suffix in ("-journal", "-wal", "-shm"):
            self.assertEqual(
                Path(str(quarantined[0]) + suffix).read_bytes(), suffix.encode())
            self.assertFalse(self.path.with_name(self.path.name + suffix).exists())

    def test_quarantine_prune_moves_sidecars_with_the_old_database(self):
        staging = Path(self.tmp.name) / sf_target_tick_store._QUARANTINE_DIRNAME  # discipline-ok(R5): 测试隔离 staging 路径使用模块常量。
        with mock.patch.object(sf_target_tick_store.tempfile, "gettempdir",
                               return_value=self.tmp.name):
            for index in range(4):
                old = self.path.with_name("target_ticks.sqlite.corrupt-%032x" % index)
                old.write_bytes(str(index).encode())
                for suffix in ("-journal", "-wal", "-shm"):
                    Path(str(old) + suffix).write_bytes((str(index) + suffix).encode())
                os.utime(old, (index + 1, index + 1))
            self.path.write_bytes(b"newly corrupt")
            __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动真实隔离与保留上限路径。

            moved = staging / "target_ticks.sqlite.corrupt-00000000000000000000000000000000"
            self.assertEqual(moved.read_bytes(), b"0")
            for suffix in ("-journal", "-wal", "-shm"):
                self.assertEqual(Path(str(moved) + suffix).read_bytes(), ("0" + suffix).encode())

            old_paths = []
            for index in range(4):
                old = self.path.with_name("target_ticks.sqlite.corrupt-%032x" % index)
                old.write_bytes(str(index).encode())
                os.utime(old, (index + 1, index + 1))
                old_paths.append(old)
            self.path.write_bytes(b"newly corrupt")
            __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动同一隔离 staging 下的第二轮保留上限路径。

            local = list(Path(self.tmp.name).glob("target_ticks.sqlite.corrupt-????????????????????????????????"))
            self.assertLessEqual(len(local), 3)
            self.assertTrue(any(p.name == old_paths[0].name for p in staging.iterdir()))

    def test_quarantine_prune_avoids_overwriting_existing_staging_name(self):
        with mock.patch.object(sf_target_tick_store.tempfile, "gettempdir",
                               return_value=self.tmp.name):
            staging = Path(self.tmp.name) / sf_target_tick_store._QUARANTINE_DIRNAME  # discipline-ok(R5): 测试隔离 staging 路径必须与模块私有常量同源。
            staging.mkdir()
            existing = staging / "target_ticks.sqlite.corrupt-00000000000000000000000000000000"
            existing.write_bytes(b"keep existing")
            for index in range(4):
                old = self.path.with_name("target_ticks.sqlite.corrupt-%032x" % index)
                old.write_bytes(str(index).encode())
                os.utime(old, (index + 1, index + 1))
            self.path.write_bytes(b"newly corrupt")
            __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动隔离目标重名时的真实恢复入口。

            self.assertEqual(existing.read_bytes(), b"keep existing")
            collision_targets = list(staging.glob(existing.name + "-*"))
            self.assertEqual(len(collision_targets), 1)
            self.assertEqual(collision_targets[0].read_bytes(), b"0")

    def test_quarantine_prune_preserves_dangling_staging_symlink(self):
        with mock.patch.object(sf_target_tick_store.tempfile, "gettempdir",
                               return_value=self.tmp.name):
            staging = Path(self.tmp.name) / sf_target_tick_store._QUARANTINE_DIRNAME  # discipline-ok(R5): 测试隔离 staging 路径必须与模块私有常量同源。
            staging.mkdir()
            existing = staging / "target_ticks.sqlite.corrupt-00000000000000000000000000000000"
            existing.symlink_to("missing-target")
            for index in range(4):
                old = self.path.with_name("target_ticks.sqlite.corrupt-%032x" % index)
                old.write_bytes(str(index).encode())
                os.utime(old, (index + 1, index + 1))
            self.path.write_bytes(b"newly corrupt")
            __import__("sf_target_tick_store").open_or_recover(self.path)  # discipline-ok(R5): 驱动悬空隔离目标重名时的真实恢复入口。

            self.assertTrue(existing.is_symlink())
            collision_targets = list(staging.glob(existing.name + "-*"))
            self.assertEqual(len(collision_targets), 1)
            self.assertEqual(collision_targets[0].read_bytes(), b"0")

class ConfigBackupAtomicTests(SFCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(prefix="sf_task5_config_")
        self.addCleanup(self.tmp.cleanup)
        self.config = os.path.join(self.tmp.name, "config.json")
        self.backup = self.config + ".bak"
        self.patches = [
            mock.patch.object(sf_config, "CONFIG_PATH", self.config),
            mock.patch.object(sf_config, "CONFIG_BACKUP_PATH", self.backup),
        ]
        for patcher in self.patches:
            patcher.start()
        self.addCleanup(lambda: [patcher.stop() for patcher in reversed(self.patches)])

    def test_replace_failure_keeps_previous_backup_intact(self):
        Path(self.config).write_text(json.dumps({"code": "sh600519"}), encoding="utf-8")
        Path(self.backup).write_text(json.dumps({"code": "sh600000"}), encoding="utf-8")

        with mock.patch.object(sf_config.os, "replace", side_effect=OSError("disk full")):
            sf_config._backup_config()  # discipline-ok(R5): direct backup fault-injection boundary.

        self.assertEqual(json.loads(Path(self.backup).read_text(encoding="utf-8")),
                         {"code": "sh600000"})
        self.assertEqual(list(Path(self.tmp.name).glob("config.json.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
