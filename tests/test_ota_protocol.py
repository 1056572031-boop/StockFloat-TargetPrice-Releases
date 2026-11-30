"""OTA 本地协议：远端三态、分步 receipt 与安全续做。"""
import hashlib
import json
import subprocess
import tempfile  # discipline-ok(R7): local receipt protocol tests use isolated temporary evidence storage
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._base import SFCase
from tools import ota_protocol as ota


class OtaProtocolTests(SFCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sf-ota-protocol-")
        self.receipt_path = Path(self.temp.name) / "ota-receipts.json"
        self.anchor = {"id": "REL-0123456789ab", "digest": "a" * 64}
        self.candidate = {
            "digest": "b" * 64,
            "zip": b"zip-candidate",
            "manifest": b"manifest-candidate",
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_direct_mypy_check_accepts_protocol_module_import(self):
        root = Path(__file__).resolve().parents[1]
        check = subprocess.run(
            [str(root / ".venv" / "bin" / "python3"), "-m", "mypy", "--ignore-missing-imports", "--disable-error-code", "var-annotated", "tools/ota_protocol.py"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_legacy_publisher_path_without_receipt_runs_operation(self):
        from tools import publish_update_release as publish

        calls = []
        self.assertEqual(
            publish.run_ota_step(
                None, "zip_upload_or_reuse", "/fixture/archive.zip", ["publish"],
                "upload", self.candidate["zip"], lambda: calls.append("ran"),
            ),
            None,
        )
        self.assertEqual(calls, ["ran"])

        from tools import publish_update_release as publish

        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        result = publish.run_ota_step(
            store, "zip_upload_or_reuse", "/fixture/archive.zip", ["publish", "upload"],
            "upload", self.candidate["zip"], lambda: "uploaded",
        )
        self.assertEqual(result, "uploaded")
        self.assertEqual(store.confirmed_steps(), ("zip_upload_or_reuse",))
        receipt = store.value["receipts"]["zip_upload_or_reuse"]
        self.assertEqual(receipt["raw_sha256"], hashlib.sha256(self.candidate["zip"]).hexdigest())
        self.assertEqual(receipt["exit_code"], 0)

        with self.assertRaisesRegex(RuntimeError, "offline"):
            publish.run_ota_step(
                store, "zip_readback", "/fixture/archive.zip", ["publish", "readback"],
                "readback", self.candidate["zip"], lambda: (_ for _ in ()).throw(RuntimeError("offline")),
            )
        self.assertEqual(store.value["receipts"]["zip_readback"]["exit_code"], 1)
        self.assertIsNone(store.value["inflight"])

        with self.assertRaises(KeyboardInterrupt):
            publish.run_ota_step(
                store, "release_body_update_readback", "/fixture/release", ["publish", "body"],
                "release body", None, lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
            )
        self.assertEqual(store.value["inflight"]["step"], "release_body_update_readback")

    def test_publisher_rejects_unknown_or_different_completed_receipt_before_a_write(self):
        from tools import publish_update_release as publish

        for remote, message in ((None, "unknown"), (b"different", "different")):
            with self.subTest(remote=remote):
                self.receipt_path.unlink(missing_ok=True)
                store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
                store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["publish", "upload"], "upload")
                store.finish("zip_upload_or_reuse", candidate_bytes=self.candidate["zip"])
                with self.assertRaisesRegex(SystemExit, message):
                    publish.run_ota_step(
                        store, "zip_upload_or_reuse", "/fixture/archive.zip", ["publish", "upload"],
                        "upload", self.candidate["zip"], lambda: self.fail("must not write"),
                        remote_reader=lambda: remote,
                    )

        self.assertEqual(ota.remote_asset_status(b"candidate", lambda: b"candidate"), ota.RemoteAssetStatus.SAME)
        self.assertEqual(ota.remote_asset_status(b"candidate", lambda: b"other"), ota.RemoteAssetStatus.DIFFERENT)
        for failure in (TimeoutError(), PermissionError(), ValueError("missing summary")):
            with self.subTest(failure=type(failure).__name__):
                self.assertEqual(
                    ota.remote_asset_status(b"candidate", lambda failure=failure: (_ for _ in ()).throw(failure)),
                    ota.RemoteAssetStatus.UNKNOWN,
                )

    def test_receipts_bind_all_fixed_step_identity_and_use_atomic_json(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        for step in ota.OTA_SUBSTEPS:
            store.begin(step, "/fixture/target", ["fixture", step], "fixture action")
            store.finish(step, candidate_bytes=b"candidate", remote_digest="d" * 64)

        value = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(set(value["receipts"]), set(ota.OTA_SUBSTEPS))
        for step in ota.OTA_SUBSTEPS:
            receipt = value["receipts"][step]
            self.assertEqual(receipt["anchor_id"], self.anchor["id"])
            self.assertEqual(receipt["anchor_digest"], self.anchor["digest"])
            self.assertEqual(receipt["candidate_digest"], self.candidate["digest"])
            self.assertEqual(receipt["target"], "/fixture/target")
            self.assertEqual(receipt["argv"], ["fixture", step])
            self.assertEqual(receipt["action"], "fixture action")
            self.assertIsInstance(receipt["started_at"], str)
            self.assertIsInstance(receipt["ended_at"], str)
            self.assertEqual(receipt["exit_code"], 0)
            self.assertEqual(receipt["raw_sha256"], hashlib.sha256(b"candidate").hexdigest())
            self.assertEqual(receipt["remote_digest"], "d" * 64)
            self.assertFalse(receipt["inflight"])

    def test_failed_receipt_can_retry_same_identity_without_becoming_confirmed(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        failed = store.finish(step="zip_upload_or_reuse", candidate_bytes=self.candidate["zip"], exit_code=23)

        retry = store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload", "retry"], "upload")
        self.assertEqual(retry["candidate_digest"], self.candidate["digest"])
        self.assertEqual(store.confirmed_steps(), ())
        history = store.value["receipt_history"]["zip_upload_or_reuse"]
        self.assertEqual(history[0]["exit_code"], 23)
        self.assertEqual(history[0]["anchor_id"], failed["anchor_id"])

        store.finish("zip_upload_or_reuse", candidate_bytes=self.candidate["zip"])
        self.assertEqual(store.confirmed_steps(), ("zip_upload_or_reuse",))

    def test_each_ota_step_has_a_remote_observation_path_for_receipt_resume(self):
        from tools import publish_update_release as publish

        calls = []
        for step in ota.OTA_SUBSTEPS:
            receipt_path = self.receipt_path.with_name(step + ".json")
            store = ota.OtaReceiptStore(receipt_path, self.anchor, self.candidate["digest"])
            store.begin(step, "/fixture/" + step, ["publish", step], step)
            store.finish(
                step,
                candidate_bytes=self.candidate["zip"] if step in {"zip_upload_or_reuse", "zip_readback"} else None,
            )
            publish.run_ota_step(
                store,
                step,
                "/fixture/" + step,
                ["publish", step],
                step,
                self.candidate["zip"] if step in {"zip_upload_or_reuse", "zip_readback"} else None,
                lambda step=step: calls.append(step),
                remote_reader=(lambda: self.candidate["zip"]),
                observation=(lambda: ota.RemoteAssetStatus.SAME),
            )
        self.assertEqual(calls, [])

    def test_failed_receipt_records_its_exit_code_but_cannot_be_skipped(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        receipt = store.finish("zip_upload_or_reuse", candidate_bytes=self.candidate["zip"], exit_code=23)
        self.assertEqual(receipt["exit_code"], 23)
        self.assertEqual(store.confirmed_steps(), ())

    def test_inflight_owner_is_recorded_and_active_owner_blocks_reconciliation(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        inflight = store.value["inflight"]
        self.assertIn("owner_pid", inflight)
        self.assertIn("owner_started_at", inflight)
        self.assertIn("owner_token", inflight)
        self.assertEqual(inflight["target"], "/fixture/archive.zip")
        with self.assertRaisesRegex(ValueError, "owner|inflight"):
            ota.reconcile_inflight(
                store,
                owner_alive=lambda _record: True,
                remote_reader=lambda: ota.RemoteAssetStatus.SAME,
            )

    def test_dead_inflight_owner_same_remote_atomically_finishes_and_other_states_stop(self):
        for remote, expected in (
            (ota.RemoteAssetStatus.SAME, "finished"),
            (ota.RemoteAssetStatus.DIFFERENT, "different"),
            (ota.RemoteAssetStatus.UNKNOWN, "unknown"),
        ):
            with self.subTest(remote=remote):
                self.receipt_path.unlink(missing_ok=True)
                store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
                store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
                if remote is ota.RemoteAssetStatus.SAME:
                    result = ota.reconcile_inflight(
                        store, owner_alive=lambda _record: False, remote_reader=lambda: remote
                    )
                    self.assertEqual(result, "finished")
                    self.assertEqual(store.confirmed_steps(), ("zip_upload_or_reuse",))
                else:
                    with self.assertRaisesRegex(ValueError, expected):
                        ota.reconcile_inflight(
                            store, owner_alive=lambda _record: False, remote_reader=lambda remote=remote: remote
                        )
                    self.assertIsNotNone(store.value["inflight"])

        with self.assertRaisesRegex(ValueError, "inflight"):
            store.begin("zip_readback", "/fixture/archive.zip", ["read"], "read")

    def test_inflight_step_is_not_closed_or_reusable(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        value = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(value["inflight"]["step"], "zip_upload_or_reuse")
        self.assertTrue(value["inflight"]["inflight"])
        with self.assertRaisesRegex(ValueError, "inflight"):
            store.begin("zip_readback", "/fixture/archive.zip", ["read"], "read")

    def test_reconcile_online_unknown_never_completes_caches_or_prepares_publish(self):
        result = ota.reconcile_online_release(
            {**self.anchor, "candidate_bytes": b"candidate"},
            read_only=True,
            ledger={"status": "published"},
            reader=lambda: (_ for _ in ()).throw(TimeoutError("offline")),
        )
        self.assertEqual(result["status"], "online_unknown")
        self.assertFalse(result["complete"])
        self.assertFalse(result["cache_hit"])
        self.assertFalse(result["publish_prepared"])
        self.assertFalse(result["write_attempted"])

    def test_reconcile_is_pure_read_and_refuses_write_mode(self):
        writes = []
        with self.assertRaisesRegex(ValueError, "read_only"):
            ota.reconcile_online_release(
                {**self.anchor, "candidate_bytes": b"candidate"},
                read_only=False,
                reader=lambda: b"candidate",
                writer=lambda: writes.append("write"),
            )
        self.assertEqual(writes, [])

    def test_resume_uploaded_zip_manifest_not_switched_checks_same_then_continues(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        store.finish("zip_upload_or_reuse", candidate_bytes=self.candidate["zip"])
        calls = []
        result = ota.resume_ota_substep(
            self.anchor,
            self.candidate,
            store,
            remote_reader=lambda _step: self.candidate["zip"],
            perform=lambda step: calls.append(step),
        )
        self.assertEqual(result["resume_from"], "zip_readback")
        self.assertEqual(calls[0], "zip_readback")
        self.assertNotIn("zip_upload_or_reuse", calls)

    def test_resume_different_or_unknown_zip_refuses_to_continue(self):
        for remote, message in ((b"other", "different"), (TimeoutError("timeout"), "unknown")):
            with self.subTest(message=message):
                self.receipt_path.unlink(missing_ok=True)
                store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
                store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
                store.finish("zip_upload_or_reuse", candidate_bytes=self.candidate["zip"])

                def read(_step, remote=remote):
                    if isinstance(remote, Exception):
                        raise remote
                    return remote

                with self.assertRaisesRegex(ValueError, message):
                    ota.resume_ota_substep(self.anchor, self.candidate, store,
                                           remote_reader=read, perform=lambda _step: self.fail("write"))

    def test_resume_manifest_switched_legacy_missing_skips_confirmed_same_byte_steps(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        for step in ota.OTA_SUBSTEPS[:5]:
            store.begin(step, "/fixture/target", [step], step)
            store.finish(step, candidate_bytes=self.candidate["zip"])
        calls = []
        result = ota.resume_ota_substep(
            self.anchor,
            self.candidate,
            store,
            remote_reader=lambda _step: self.candidate["zip"],
            perform=lambda step: calls.append(step),
        )
        self.assertEqual(result["resume_from"], "legacy_manifest_update_readback")
        self.assertEqual(calls, ["legacy_manifest_update_readback"])

    def test_legacy_published_ledger_with_online_unknown_is_not_a_new_publish_prepared_state(self):
        result = ota.reconcile_online_release(
            {**self.anchor, "candidate_bytes": b"candidate"},
            ledger={"status": "published", "version": "9.9.9"},
            reader=lambda: None,
        )
        self.assertEqual(result["status"], "online_unknown")
        self.assertNotIn("published", result.get("allowed_transitions", []))
        self.assertFalse(result["cache_hit"])
    def test_receipt_load_rejects_bad_schema_identity_collections_and_inflight_shapes(self):
        base = {
            "schema_version": 1,
            "anchor_id": self.anchor["id"],
            "anchor_digest": self.anchor["digest"],
            "candidate_digest": self.candidate["digest"],
            "receipts": {},
            "receipt_history": {},
            "inflight": None,
        }
        cases = (
            ({"schema_version": 2}, "schema"),
            ({"anchor_id": "other"}, "身份"),
            ({"receipts": []}, "receipts"),
            ({"receipt_history": []}, "history"),
            ({"inflight": []}, "inflight"),
            ({"inflight": {}}, "inflight"),
        )
        for mutation, message in cases:
            with self.subTest(message=message):
                value = dict(base)
                value.update(mutation)
                self.receipt_path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])

    def test_identity_step_and_receipt_validation_reject_bad_inputs(self):
        for anchor, digest, message in (
            ({}, self.candidate["digest"], "anchor id"),
            ({"id": self.anchor["id"]}, self.candidate["digest"], "anchor digest"),
            (self.anchor, "", "candidate digest"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                ota.OtaReceiptStore(self.receipt_path, anchor, digest)
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        with self.assertRaisesRegex(ValueError, "未知"):
            store.begin("unknown", "/fixture", ["run"], "action")
        with self.assertRaisesRegex(ValueError, "目标或 argv"):
            store.begin("zip_upload_or_reuse", "", ["run"], "action")
        with self.assertRaisesRegex(ValueError, "目标或 argv"):
            store.begin("zip_upload_or_reuse", "/fixture", [], "action")

    def test_owner_probe_distinguishes_dead_pid_and_os_error_from_live_owner(self):
        with patch.object(ota.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(ota._owner_alive({"owner_pid": 123}))  # discipline-ok(R5): 直接测试 owner 存活探针的进程错误边界
        with patch.object(ota.os, "kill", side_effect=OSError("permission")):
            self.assertTrue(ota._owner_alive({"owner_pid": 123}))  # discipline-ok(R5): 直接测试 owner 存活探针的 fail-closed 语义
        with patch.object(ota.os, "kill", return_value=None):
            self.assertTrue(ota._owner_alive({"owner_pid": 123}))  # discipline-ok(R5): 直接测试 owner 存活探针的成功路径
        self.assertTrue(ota._owner_alive({"owner_pid": 0}))  # discipline-ok(R5): 直接测试无效 PID 的保守存活判定
        self.assertTrue(ota._owner_alive({"owner_pid": "123"}))  # discipline-ok(R5): 直接测试持久化 PID 字符串的兼容路径

    def test_resume_all_eight_confirmed_steps_reports_complete_without_performing(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        for step in ota.OTA_SUBSTEPS:
            store.begin(step, "/fixture/" + step, ["fixture", step], step)
            store.finish(step)
        performed = []
        result = ota.resume_ota_substep(
            self.anchor, self.candidate, store,
            remote_reader=lambda _step: self.candidate["zip"],
            perform=performed.append,
        )
        self.assertEqual(result["resume_from"], None)
        self.assertEqual(result["confirmed"], list(ota.OTA_SUBSTEPS))
        self.assertEqual(result["remote_status"], "same")
        self.assertEqual(performed, [])

    def test_receipt_validation_rejects_identity_inflight_exit_and_time_shapes(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        receipt = store.finish("zip_upload_or_reuse")
        for key, value, message in (
            ("anchor_id", "other", "身份"),
            ("inflight", True, "inflight"),
            ("exit_code", 7, "退出码"),
            ("started_at", None, "时间"),
        ):
            with self.subTest(key=key):
                changed = dict(receipt)
                changed[key] = value
                store.value["receipts"]["zip_upload_or_reuse"] = changed
                with self.assertRaisesRegex(ValueError, message):
                    if key == "exit_code":
                        ota._validate_receipt(changed, store.identity)  # discipline-ok(R5): 直接测试 receipt 校验器的退出码边界
                    else:
                        store.value["receipts"]["zip_upload_or_reuse"] = changed
                        store.confirmed_steps()
        self.receipt_path.unlink(missing_ok=True)

    def test_receipt_store_reopens_valid_saved_receipt_and_retries_closed_failure(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        store.finish("zip_upload_or_reuse", exit_code=7)
        reopened = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        reopened.begin("zip_upload_or_reuse", "/fixture", ["retry"], "action")
        self.assertEqual(len(reopened.value["receipt_history"]["zip_upload_or_reuse"]), 1)

    def test_finish_rejects_unmatched_step_and_non_integer_exit_code(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        with self.assertRaisesRegex(ValueError, "没有匹配"):
            store.finish("zip_upload_or_reuse")
        store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        with self.assertRaisesRegex(ValueError, "exit_code"):
            store.finish("zip_upload_or_reuse", exit_code=True)

    def test_reconcile_without_inflight_and_resume_without_zip_bytes_fail_closed(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        with self.assertRaisesRegex(ValueError, "没有 inflight"):
            ota.reconcile_inflight(store, remote_reader=lambda: ota.RemoteAssetStatus.SAME)
        store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        store.finish("zip_upload_or_reuse")
        candidate = dict(self.candidate)
        candidate["zip"] = None
        with self.assertRaisesRegex(ValueError, "缺少 ZIP"):
            ota.resume_ota_substep(
                self.anchor, candidate, store,
                remote_reader=lambda _step: b"candidate", perform=lambda _step: None,
            )

    def test_online_reconcile_without_candidate_bytes_or_reader_is_unknown(self):
        for anchor in ({}, {**self.anchor, "candidate_bytes": b"candidate"}):
            with self.subTest(anchor=anchor):
                result = ota.reconcile_online_release(anchor, reader=None)
                self.assertEqual(result["remote_asset_status"], "unknown")
                self.assertFalse(result["complete"])
    def test_completed_step_cannot_begin_again_and_reconcile_rejects_writer(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        store.finish("zip_upload_or_reuse")
        with self.assertRaisesRegex(ValueError, "已收口"):
            store.begin("zip_upload_or_reuse", "/fixture", ["run"], "action")
        with self.assertRaisesRegex(ValueError, "写入动作"):
            ota.reconcile_online_release(
                {**self.anchor, "candidate_bytes": b"candidate"},
                reader=lambda: b"candidate", writer=lambda: None,
            )

    def test_resume_rejects_identity_and_inflight_before_remote_read(self):
        store = ota.OtaReceiptStore(self.receipt_path, self.anchor, self.candidate["digest"])
        with self.assertRaisesRegex(ValueError, "身份"):
            ota.resume_ota_substep(
                {"id": "other", "digest": self.anchor["digest"]}, self.candidate, store,
                remote_reader=lambda _step: self.fail("must not read"), perform=lambda _step: None,
            )
        store.begin("zip_upload_or_reuse", "/fixture/archive.zip", ["upload"], "upload")
        with self.assertRaisesRegex(ValueError, "inflight"):
            ota.resume_ota_substep(
                self.anchor, self.candidate, store,
                remote_reader=lambda _step: self.fail("must not read"), perform=lambda _step: None,
            )


if __name__ == "__main__":
    unittest.main()
