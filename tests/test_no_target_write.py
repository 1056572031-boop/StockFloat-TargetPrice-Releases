# -*- coding: utf-8 -*-
"""F2：没有有效目标价的行情不应进入目标价持久化队列。"""

import os
import tempfile
from contextlib import nullcontext
from tests._base import SFCase
from unittest import mock
from sf_quote import QuoteData
from sf_quote_delivery import TargetTickBuffer
from sf_target_tick_store import TargetTickStore
import sf_config
from tests.test_minute_recovery_latency import _Host


def _wire(host, **members):
    for key, value in members.items():
        setattr(host, key, value)
    return host


class TestNoTargetPersistence(SFCase):
    def test_unprotected_quote_never_enters_initial_or_recovery_persistence(self):
        with tempfile.TemporaryDirectory(prefix="sf_no_target_") as directory:
            path = os.path.join(directory, "ticks.sqlite")
            quote = QuoteData({"code": "sh600519", "price": "101"}, "20261202100000")
            _wire(quote, _target_unprotected=True)
            ticks = TargetTickBuffer(persistent_path=path)

            with mock.patch("sf_quote_delivery.quote_is_current", return_value=True):
                self.assertEqual(ticks.add_ordered("sh600519", quote), ())
                self.assertIsNone(ticks.retain_unsaved("sh600519", quote))

            self.assertEqual(ticks.unsaved_count(), 0)
            with TargetTickStore(path) as store:
                self.assertEqual(store.read("sh600519"), [])

    def test_unprotected_tick_already_held_in_memory_is_not_recovered_to_sqlite(self):
        with tempfile.TemporaryDirectory(prefix="sf_no_target_recovery_") as directory:
            path = os.path.join(directory, "ticks.sqlite")
            quote = QuoteData({"code": "sh600519", "price": "101"}, "20261202100000")
            _wire(quote, _target_unprotected=True)
            ticks = TargetTickBuffer(persistent_path=path)
            _wire(ticks, _unsaved_ticks=[("sh600519", quote)])

            self.assertEqual(ticks.take("sh600519"), [])
            self.assertEqual(ticks.unsaved_count(), 0)
            with TargetTickStore(path) as store:
                self.assertEqual(store.read("sh600519"), [])

    def test_unprotected_tick_is_not_recovered_by_async_worker(self):
        with tempfile.TemporaryDirectory(prefix="sf_no_target_async_") as directory:
            path = os.path.join(directory, "ticks.sqlite")
            quote = QuoteData({"code": "sh600519", "price": "101"}, "20261202100000")
            _wire(quote, _target_unprotected=True)
            ticks = TargetTickBuffer(persistent_path=path, async_recovery=True)
            _wire(ticks, _unsaved_ticks=[("sh600519", quote)])

            with self.assertRaises(BlockingIOError):
                ticks.take("sh600519")
            self.assertTrue(ticks.wait_recovery(4))
            self.assertEqual(ticks.unsaved_count(), 0)
            with TargetTickStore(path) as store:
                self.assertEqual(store.read("sh600519"), [])


class TestNoTargetProductionEntry(_Host):
    def test_quote_without_targets_skips_save_and_preserves_database_metadata(self):
        """The real window entry must mark no-target quotes before persistence begins."""
        with tempfile.TemporaryDirectory(prefix="sf_no_target_window_") as directory:
            path = os.path.join(directory, "no-target.sqlite")
            with TargetTickStore(path):
                pass
            before = os.stat(path)
            ticks = TargetTickBuffer(persistent_path=path)
            _wire(self.win, _target_ticks=ticks)  # discipline-ok(R5): 真实生产入口从窗口持有的持久队列决定是否写盘，无公开注入口。
            quote = QuoteData({"code": self.win.code, "price": "101"}, "20261015100000")
            real_save = TargetTickStore.save

            with mock.patch.object(sf_config, "config_transaction", return_value=nullcontext()), \
                    mock.patch.object(sf_config, "alerts_revision", return_value=("epoch", 1, ())), \
                    mock.patch.object(TargetTickStore, "save", autospec=True, side_effect=real_save) as save, \
                    mock.patch.object(self.win, "_wake_ui"):
                self.win._q_put_locked(("quote", (self.win.code, quote)))  # discipline-ok(R5): 被测对象就是持久化前的真实主窗入口，无公共替代入口。

            after = os.stat(path)
            self.assertTrue(getattr(quote, "_target_unprotected", False),  # discipline-ok(R5): 该内部标记就是被测生产入口写入的防持久化状态，无公开读取口。
                            "the real no-target revision must mark the quote before queue persistence")
            self.assertEqual(save.call_count, 0,
                             "a quote with no target must not call TargetTickStore.save")
            self.assertEqual((after.st_size, after.st_mtime_ns),
                             (before.st_size, before.st_mtime_ns),
                             "a no-target quote must leave the existing SQLite file unchanged")
