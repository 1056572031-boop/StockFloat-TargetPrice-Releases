import hashlib
import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from tests._base import SFCase
from tools import release_closeout


class ReleaseCloseoutTests(SFCase):
    def fixture(self, label=None):
        temp = tempfile.TemporaryDirectory(prefix="release-closeout-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "build").mkdir()
        folder_name = "v1.4.121" if label is None else "v1.4.121-%s" % label
        archive = root / "outputs/release-candidates" / folder_name
        archive.mkdir(parents=True)
        state = root / "build/release-state.json"
        quality = root / "quality-v1.4.121-complete.json"
        readback = root / "readback.json"
        click = root / "click.json"
        state.write_text('{"version":"1.4.121","stage":"complete","generation":6}', encoding="utf-8")
        quality.write_text('{"release_qualification":{"stage":"complete"}}', encoding="utf-8")
        readback.write_text('{"verified":true,"validation_mode":"frozen_published",'
                            '"checks":{"zip":{"status":"passed"}}}', encoding="utf-8")
        click.write_text('{"results":[{"status":"pass"}]}', encoding="utf-8")
        names = (
            "quality-v1.4.121.json",
            "quality-v1.4.121.manifest.json",
            "quality-v1.4.121-complete.json",
            "quality-v1.4.121-complete.manifest.json",
            "post_release.json",
            "publish.log",
            "online-manifest.json",
        )
        entries = []
        for name in names:
            path = archive / name
            if name == "post_release.json":
                path.write_text(json.dumps({"version": "1.4.121", "archive_label": label}), encoding="utf-8")
            else:
                path.write_text(name + "\n", encoding="utf-8")
            entries.append({
                "to": "outputs/release-candidates/%s/%s" % (folder_name, name),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
        index = root / "outputs/release-candidates/archive-index.json"
        index.write_text(json.dumps({"files": entries}), encoding="utf-8")
        evidence = archive / "post_release.json"
        return root, state, quality, readback, click, evidence, index

    def check(self, root, state, quality, readback, click, **extra):
        return release_closeout.check(root, "1.4.121", state=state, quality=quality,
                                      readback=readback, click=click, **extra)

    def test_check_returns_machine_readable_summary_when_all_inputs_match(self):
        root, state, quality, readback, click, _, index = self.fixture()
        result = self.check(root, state, quality, readback, click)
        self.assertEqual(result["archive"]["files"], sorted(
            entry["to"] for entry in json.loads(index.read_text(encoding="utf-8"))["files"]))

    def test_check_refuses_unreadable_non_object_and_missing_required_inputs(self):
        root, state, quality, readback, click, *_ = self.fixture()
        state.write_text("{bad", encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "cannot read"):
            self.check(root, state, quality, readback, click)
        state.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "not a JSON"):
            self.check(root, state, quality, readback, click)
        state.unlink()
        with self.assertRaisesRegex(release_closeout.CloseoutError, "missing release state"):
            self.check(root, state, quality, readback, click)

    def test_check_refuses_empty_missing_and_hash_mismatched_archive(self):
        root, state, quality, readback, click, evidence, index = self.fixture()
        data = json.loads(index.read_text(encoding="utf-8"))
        data["files"] = data["files"][:1]
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "missing required archive evidence"):
            self.check(root, state, quality, readback, click)
        index.write_text('{"files":[]}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "no entries"):
            self.check(root, state, quality, readback, click)
        data = json.loads(self.fixture()[6].read_text(encoding="utf-8"))
        data["files"][0]["sha256"] = "wrong"
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "hash mismatch"):
            self.check(root, state, quality, readback, click)
        self.assertTrue(evidence.is_file())

    def test_check_refuses_duplicate_archive_entries(self):
        root, state, quality, readback, click, _, index = self.fixture()
        data = json.loads(index.read_text(encoding="utf-8"))
        data["files"].append(dict(data["files"][0]))
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "duplicate archive evidence"):
            self.check(root, state, quality, readback, click)

    def test_check_requires_declared_followup_log_to_be_indexed_and_hash_bound(self):
        root, state, quality, readback, click, evidence, index = self.fixture()
        followup = evidence.with_name("followup.log")
        followup.write_text("followup\n", encoding="utf-8")
        receipt = {"version": "1.4.121", "archive_label": None, "followup_log": {
            "path": "followup.log", "sha256": hashlib.sha256(followup.read_bytes()).hexdigest()}}
        evidence.write_text(json.dumps(receipt), encoding="utf-8")
        data = json.loads(index.read_text(encoding="utf-8"))
        for entry in data["files"]:
            if entry["to"].endswith("post_release.json"):
                entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "missing required archive evidence"):
            self.check(root, state, quality, readback, click)
        data["files"].append({
            "to": "outputs/release-candidates/v1.4.121/followup.log",
            "sha256": hashlib.sha256(followup.read_bytes()).hexdigest(),
        })
        index.write_text(json.dumps(data), encoding="utf-8")
        result = self.check(root, state, quality, readback, click)
        self.assertIn("followup.log", " ".join(result["archive"]["files"]))

    def test_check_rejects_followup_alias_and_wrong_receipt_version(self):
        root, state, quality, readback, click, evidence, index = self.fixture()
        data = {"version": "1.4.121", "archive_label": None,
                "followup_log": {"path": "publish.log", "sha256": "0" * 64}}
        evidence.write_text(json.dumps(data), encoding="utf-8")
        index_data = json.loads(index.read_text(encoding="utf-8"))
        for entry in index_data["files"]:
            if entry["to"].endswith("post_release.json"):
                entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        index.write_text(json.dumps(index_data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe followup"):
            self.check(root, state, quality, readback, click)
        data["version"] = "1.4.120"
        data.pop("followup_log")
        evidence.write_text(json.dumps(data), encoding="utf-8")
        for entry in index_data["files"]:
            if entry["to"].endswith("post_release.json"):
                entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        index.write_text(json.dumps(index_data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "is for version"):
            self.check(root, state, quality, readback, click)

        root, state, quality, readback, click, _, index = self.fixture()
        target = root / "index-target.json"
        target.write_bytes(index.read_bytes())
        index.unlink()
        index.symlink_to(target)
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe archive index path"):
            self.check(root, state, quality, readback, click)

    def test_check_refuses_missing_index_and_invalid_or_mismatched_followup_hash(self):
        root, state, quality, readback, click, _, index = self.fixture()
        index.unlink()
        with self.assertRaisesRegex(release_closeout.CloseoutError, "missing archive index"):
            self.check(root, state, quality, readback, click)

        root, state, quality, readback, click, evidence, index = self.fixture()
        followup = evidence.with_name("followup.log")
        followup.write_text("followup\\n", encoding="utf-8")
        index_data = json.loads(index.read_text(encoding="utf-8"))

        def write_receipt(declared_sha):
            evidence.write_text(json.dumps({
                "version": "1.4.121", "archive_label": None,
                "followup_log": {"path": "followup.log", "sha256": declared_sha},
            }), encoding="utf-8")
            for entry in index_data["files"]:
                if entry["to"].endswith("post_release.json"):
                    entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
            index.write_text(json.dumps(index_data), encoding="utf-8")

        for declared_sha in (None, 7, "short"):
            with self.subTest(declared_sha=declared_sha):
                write_receipt(declared_sha)
                with self.assertRaisesRegex(release_closeout.CloseoutError,
                                            "no valid followup_log.sha256"):
                    self.check(root, state, quality, readback, click)

        index_data["files"].append({
            "to": "outputs/release-candidates/v1.4.121/followup.log",
            "sha256": hashlib.sha256(followup.read_bytes()).hexdigest(),
        })
        write_receipt("0" * 64)
        with self.assertRaisesRegex(release_closeout.CloseoutError, "followup log hash mismatch"):
            self.check(root, state, quality, readback, click)

    def test_check_uses_labeled_archive_folder(self):
        root, state, quality, readback, click, evidence, _ = self.fixture(label="stable")
        evidence.write_text('{"version":"1.4.121","archive_label":"stable"}', encoding="utf-8")
        index = root / "outputs/release-candidates/archive-index.json"
        data = json.loads(index.read_text(encoding="utf-8"))
        for entry in data["files"]:
            if entry["to"].endswith("post_release.json"):
                entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        index.write_text(json.dumps(data), encoding="utf-8")
        result = self.check(root, state, quality, readback, click, label="stable")
        self.assertTrue(all("v1.4.121-stable/" in path for path in result["archive"]["files"]))

    def test_check_rejects_mismatched_labeled_archive_receipt(self):
        root, state, quality, readback, click, evidence, index = self.fixture(label="stable")
        evidence.write_text('{"version":"1.4.121","archive_label":"beta"}', encoding="utf-8")
        data = json.loads(index.read_text(encoding="utf-8"))
        for entry in data["files"]:
            if entry["to"].endswith("post_release.json"):
                entry["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "archive label"):
            self.check(root, state, quality, readback, click, label="stable")

    def test_check_rejects_archive_path_escape_and_symlink(self):
        root, state, quality, readback, click, *_ = self.fixture()
        index = root / "outputs/release-candidates/archive-index.json"
        outside = root / "outside.json"
        outside.write_text("outside\n", encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe archived evidence path"):
            release_closeout._archive_relative_path(  # discipline-ok(R5): 收口路径校验是私有防线，必须直接验证其拒绝穿越的边界。
                root, "outputs/release-candidates/v1.4.121/../../outside.json")

        root, state, quality, readback, click, evidence, index = self.fixture()
        target = root / "outside.json"
        target.write_text("outside\n", encoding="utf-8")
        link = evidence.with_name("quality-v1.4.121.json")
        link.unlink()
        link.symlink_to(target)
        data = json.loads(index.read_text(encoding="utf-8"))
        data["files"] = [entry for entry in data["files"]
                          if not entry["to"].endswith("quality-v1.4.121.json")]
        data["files"].append({
            "to": "outputs/release-candidates/v1.4.121/quality-v1.4.121.json",
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        })
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe archived evidence path"):
            self.check(root, state, quality, readback, click)

    def test_archive_path_refuses_missing_path_and_directory(self):
        root, *_ = self.fixture()
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe archived evidence path"):
            release_closeout._archive_relative_path(  # discipline-ok(R5): 私有路径防线需要直测不存在输入。
                root, "outputs/release-candidates/v1.4.121/missing.json")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "unsafe archived evidence path"):
            release_closeout._archive_relative_path(  # discipline-ok(R5): 私有路径防线需要拒绝目录代替证据文件。
                root, "outputs/release-candidates/v1.4.121")

    def test_check_refuses_invalid_archive_label(self):
        root, state, quality, readback, click, *_ = self.fixture()
        with self.assertRaisesRegex(release_closeout.CloseoutError, "归档标签"):
            self.check(root, state, quality, readback, click, label="bad/label")

    def test_check_refuses_incomplete_state_quality_readback_and_click(self):
        root, state, quality, readback, click, *_ = self.fixture()
        state.write_text('{"version":"1.4.120","stage":"candidate_ready"}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "release state"):
            self.check(root, state, quality, readback, click)
        state.write_text('{"version":"1.4.121","stage":"complete"}', encoding="utf-8")
        quality.write_text('{"release_qualification":{"stage":"candidate_ready"}}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "quality record"):
            self.check(root, state, quality, readback, click)
        quality.write_text('{"release_qualification":{"stage":"complete"}}', encoding="utf-8")
        readback.write_text('{"verified":false,"validation_mode":"current_source","checks":{}}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "not verified"):
            self.check(root, state, quality, readback, click)
        readback.write_text('{"verified":true,"validation_mode":"frozen_published",'
                            '"checks":{"zip":{"status":"failed"}}}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "failed checks"):
            self.check(root, state, quality, readback, click)
        readback.write_text('{"verified":true,"validation_mode":"frozen_published",'
                            '"checks":{"zip":{"status":"passed"}}}', encoding="utf-8")
        click.write_text('{"results":[{"status":"failed"}]}', encoding="utf-8")
        with self.assertRaisesRegex(release_closeout.CloseoutError, "click walkthrough"):
            self.check(root, state, quality, readback, click)

    def test_check_remote_refuses_lookup_failures_missing_refs_and_drift(self):
        root, state, quality, readback, click, *_ = self.fixture()
        failure = subprocess.CompletedProcess([], 1, stdout="", stderr="offline")
        with mock.patch.object(release_closeout.subprocess, "run", return_value=failure), \
                self.assertRaisesRegex(release_closeout.CloseoutError, "lookup failed"):
            self.check(root, state, quality, readback, click, branch="main")
        missing = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(release_closeout.subprocess, "run", side_effect=[missing, missing]), \
                self.assertRaisesRegex(release_closeout.CloseoutError, "branch is missing"):
            self.check(root, state, quality, readback, click, branch="main")
        head = subprocess.CompletedProcess([], 0, stdout="a" * 40 + "\n", stderr="")
        remote = subprocess.CompletedProcess([], 0, stdout="b" * 40 + "\trefs/heads/main\n", stderr="")
        with mock.patch.object(release_closeout.subprocess, "run", side_effect=[head, remote]), \
                self.assertRaisesRegex(release_closeout.CloseoutError, "does not match"):
            self.check(root, state, quality, readback, click, branch="main")
        with mock.patch.object(release_closeout.subprocess, "run", side_effect=[head, head]):
            result = self.check(root, state, quality, readback, click, branch="main")
        self.assertEqual(result["remote_tip"], "a" * 40)

    def test_script_entrypoint_returns_success_and_refusal_codes(self):
        root, state, quality, readback, click, *_ = self.fixture()
        script = Path(release_closeout.__file__)
        args = [sys.executable, str(script), "check", "--root", str(root), "--version", "1.4.121",
                "--state", str(state), "--quality", str(quality), "--readback", str(readback),
                "--click", str(click)]
        passed = subprocess.run(args, capture_output=True, text=True, check=False)
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        state.unlink()
        refused = subprocess.run(args, capture_output=True, text=True, check=False)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)

    def test_main_module_entrypoint_returns_success_code(self):
        root, state, quality, readback, click, *_ = self.fixture()
        script = Path(release_closeout.__file__)
        old = list(sys.argv)
        try:
            sys.argv = [str(script), "check", "--root", str(root), "--version", "1.4.121",
                       "--state", str(state), "--quality", str(quality), "--readback", str(readback),
                       "--click", str(click)]
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(raised.exception.code, 0)
        finally:
            sys.argv = old

        root, state, quality, readback, click, *_ = self.fixture()
        args = ["check", "--root", str(root), "--version", "1.4.121", "--state", str(state),
                "--quality", str(quality), "--readback", str(readback), "--click", str(click)]
        self.assertEqual(release_closeout.main(args), 0)
        state.unlink()
        self.assertEqual(release_closeout.main(args), 1)
