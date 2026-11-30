"""Behavioral release-document and public-history guard tests; never use real network."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch  # discipline-ok(R5): network and subprocess seams are required for offline release evidence tests

from tests._base import SFCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import public_docs_check as docs  # noqa: E402
import sf_constants as C  # noqa: E402
import release_identity  # noqa: E402
import public_release as public  # noqa: E402


class ArchiveLabelRule(SFCase):
    """同版本号再发布的归档标签：全仓只有 release_identity 一处决定文件夹叫什么。"""

    def test_folder_name_is_unchanged_without_a_label_and_suffixed_with_one(self):
        sample = "sample"  # the helper joins strings; it does not parse the version
        self.assertEqual(release_identity.archive_folder_name(sample), "vsample")
        self.assertEqual(release_identity.archive_folder_name(sample, "stable"), "vsample-stable")
        self.assertEqual(release_identity.archive_folder_name(sample, "re-2"), "vsample-re-2")

    def test_labels_that_could_escape_or_collide_are_rejected(self):
        bad = ("", "Stable", "a/b", "..", "../x", "a b", "-x", "x-", "a--b", "a.b", "中文", "ａｂ", "x" * 25, None, 5)
        for label in bad:
            with self.subTest(label=label), self.assertRaises(ValueError):
                release_identity.validate_archive_label(label)
        self.assertEqual(release_identity.validate_archive_label("x" * release_identity.ARCHIVE_LABEL_MAX),
                         "x" * release_identity.ARCHIVE_LABEL_MAX)


class PublicReleaseCase(SFCase):
    def test_current_document_resource_checks_match_the_documents_before_packaging(self):
        import release_feature_check as features

        parsed = features.parse_checks(ROOT / "release_checks.txt")
        self.assertEqual(parsed["errors"], [])
        paths = {"Contents/Resources/docs/README.md": "README.md",
                 "Contents/Resources/docs/INSTALL.md": "docs/INSTALL.md"}
        checks = [spec for spec in parsed["checkfile"] if spec.split("::", 1)[0] in paths]
        self.assertGreaterEqual(len(checks), len(paths))
        app = self.root / "candidate.app"
        for destination, source in paths.items():
            target = app / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / source).read_bytes())
        document_checks = {"checkfile": checks, "forbidfile": []}
        self.assertEqual(features.resource_problems(str(app), document_checks), [])
        (app / "Contents/Resources/docs/README.md").write_text("outdated documents")
        self.assertTrue(features.resource_problems(str(app), document_checks))

    def test_feedback_namespaces_are_exact_and_never_mask_other_secrets(self):
        repo = b"1056572031-boop/Skyrocket-Private-Feedback"
        origin = b"https://skyrocket-feedback-1056572031.pages.dev"
        for value in (repo, origin + b"/v1/feedback", origin + b"/health"):
            with self.subTest(value=value):
                self.assertEqual(public.privacy_problems(value, "unused"), [])
        for value in (repo + b"-evil", b"prefix-" + repo, origin + b".evil/x",
                      origin + b"@evil.invalid", b"http:" + origin[6:],
                      origin + b"/phone/" + repo.split(b"-", 1)[0],
                      repo + b" ghp_" + b"a" * 30,
                      origin + b" " + b"-----BEGIN " + b"PRIVATE KEY-----",
                      origin + b" phone=138" + b"00138000"):
            with self.subTest(value=value):
                self.assertTrue(public.privacy_problems(value, "unused"))
        self.assertTrue(public.privacy_problems(repo, "unused", (repo,)))

    def test_actual_feedback_source_passes_the_public_privacy_guard(self):
        names = ["sf_constants.py", "tests/test_public_release.py"]
        names += [str(p.relative_to(ROOT)) for p in ROOT.glob("sf_feedback*.py")]
        names += [str(p.relative_to(ROOT)) for p in (ROOT / "tools").glob("*feedback*.py")]
        names += [str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_feedback*.py")]
        names += [str(p.relative_to(ROOT)) for p in (ROOT / "services/feedback-worker").rglob("*.mjs")
                  if not any(part in ("node_modules", "dist", ".wrangler") for part in p.parts)]
        for name in names:
            with self.subTest(name=name):
                data = public.sanitize((ROOT / name).read_text(), str(Path.home())).encode()
                self.assertEqual(public.privacy_problems(data, str(Path.home())), [])

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="sfpub_test_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "repo"
        self.root.mkdir()
        for name in public.DOCS + ("release_notes.txt", "fonts/OFL-D-DIN.txt"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)

    def init_repo(self):
        public.run(["git", "init", "-q"], self.root)
        public.run(["git", "add", "."], self.root)
        public.run(["git", "commit", "-qm", "fixture"], self.root)

    def document_problems(self):
        return docs.problems(self.root, docs.APP_VERSION)

    def test_current_documents_and_cli_pass(self):
        self.assertEqual(self.document_problems(), [])
        self.assertEqual(docs.main(["--root", str(self.root)]), 0)

    def test_selftest_rejects_real_missing_and_stale_documents(self):
        self.assertEqual(docs.self_test(), 0)
        with patch.object(docs, "problems", return_value=[]):
            self.assertEqual(docs.self_test(), 1)

    def test_old_readme_and_stale_change_text_are_rejected(self):
        readme = self.root / "README.md"
        body = readme.read_text()
        readme.write_text(body.replace("v" + docs.APP_VERSION, "v0.0.0", 1))
        self.assertTrue(self.document_problems())
        notes = (self.root / "release_notes.txt").read_text()
        section = re.search(r"^V%s\s+[^\n]+\n(.*?)(?=^V\d+\.\d+\.\d+\s|\Z)"
                            % re.escape(docs.APP_VERSION), notes, re.M | re.S)
        self.assertIsNotNone(section)
        change_text = section[1].strip()
        self.assertIn(change_text, body)
        stale_body = body.replace(change_text, "old changes", 1)
        self.assertNotEqual(stale_body, body, "The stale-change injection must modify the public document")
        readme.write_text(stale_body)
        self.assertTrue(self.document_problems())

    def test_missing_and_empty_release_notes_fail(self):
        notes = self.root / "release_notes.txt"
        notes.unlink()
        self.assertTrue(self.document_problems())
        notes.write_text("V%s 发布说明\n" % docs.APP_VERSION)
        self.assertTrue(self.document_problems())

    def test_numbering_length_and_install_artifact_names_fail_before_packaging(self):
        notes = self.root / "release_notes.txt"
        original = notes.read_text()
        # 越界样本按唯一来源 NOTES_MAX_CHARS 推算（上限现为 200），不写死字数：上限再调时本用例跟着走。
        for body in ("2. missing first item", "1. " + "x" * (docs.NOTES_MAX_CHARS + 1)):
            notes.write_text("V%s release\n%s\n" % (docs.APP_VERSION, body))
            self.assertTrue(any("release_notes.txt:" in item for item in self.document_problems()))
        notes.write_text(original)
        guide = self.root / "docs/INSTALL.md"
        guide_text = guide.read_text()
        # 完整回归可能由本机打包模式驱动，根仓库的 INSTALL.md 此时刻意是本机说明，
        # 不含公开下载产物名。这里显式补入公开校验名，再单独验证缺少当前校验文件名会被拦住。
        guide_text += "\nSkyrocket-V%s.dmg\nSkyrocket-%s-SHA256SUMS.txt\n" % (docs.APP_VERSION, docs.APP_VERSION)
        guide.write_text(guide_text.replace("本构建仅用于本机覆盖安装", "公开构建")
                                   .replace("Skyrocket-%s-SHA256SUMS.txt" % docs.APP_VERSION,
                                            "old-checksums.txt"))
        self.assertTrue(any("missing current artifact" in item for item in self.document_problems()))

    def test_over_limit_report_names_the_real_count_and_how_far_over(self):
        # 期望字数在这里按构造独立算出（标题 + 编号 + 正文），不调用被测的计数函数：
        # 否则计数口径错了，报错里的数字和断言会一起错、判据照样绿。
        notes = self.root / "release_notes.txt"
        title = "V%s release" % docs.APP_VERSION
        extra = 7
        title_chars = len(title.replace(" ", ""))
        filler = "x" * (docs.NOTES_MAX_CHARS - title_chars - len("1.") + extra)
        notes.write_text("%s\n1. %s\n" % (title, filler))
        expected = title_chars + len("1.") + len(filler)
        self.assertEqual(expected, docs.NOTES_MAX_CHARS + extra)
        report = [item for item in self.document_problems() if "release_notes.txt:" in item and "limit" in item]
        self.assertEqual(len(report), 1, report)
        self.assertIn("%d characters" % expected, report[0])
        self.assertIn("limit %d" % docs.NOTES_MAX_CHARS, report[0])
        self.assertIn("over by %d" % extra, report[0])
        self.assertIn("title line", report[0])
        # 刚好在限的说明不报：证明上面那条红的是字数，而不是别的缺陷。
        notes.write_text("%s\n1. %s\n" % (title, filler[:-extra]))
        self.assertEqual([item for item in self.document_problems() if "limit" in item], [])

    def test_notes_count_ignores_every_kind_of_whitespace_and_counts_the_rest(self):
        self.assertEqual(release_identity.count_notes_chars("甲 乙\t丙\n丁\u3000戊\u00a0己"), 6)
        self.assertEqual(release_identity.count_notes_chars(" \n\t\u3000 "), 0)
        # V 1 . 4 . 9（6）+ 发布说明（4）+ 冒号（1）+ 编号“1.”（2）+ 甲（1）= 14
        self.assertEqual(release_identity.count_notes_chars("V1.4.9 发布说明:\n1. 甲"), 14)

    def test_asset_gate_message_carries_the_same_count_and_the_overshoot(self):
        # 打包闸门（make_update_assets）与公开资料检查必须是同一个数：同一份说明不许一处过、一处红。
        import make_update_assets as assets
        extra = 3
        title = "V1.4.46 发布说明:"
        filler = "甲" * (release_identity.NOTES_MAX_CHARS - len(title.replace(" ", "")) - len("1.") + extra)
        raw = "%s\n1. %s\n" % (title, filler)
        with self.assertRaises(SystemExit) as caught:
            assets.require_own_section(raw, "1.4.46")
        message = str(caught.exception)
        self.assertIn("%d 字，上限 %d 字，超出 %d 字" % (release_identity.NOTES_MAX_CHARS + extra,
                                                  release_identity.NOTES_MAX_CHARS, extra), message)
        self.assertIn("至少删掉 %d 字" % extra, message)

    def test_cli_fails_on_missing_license_and_unknown_arguments(self):
        (self.root / "LICENSE").unlink()
        self.assertEqual(docs.main(["--root", str(self.root)]), 1)
        with self.assertRaises(SystemExit) as raised:
            docs.main(["--unknown"])
        self.assertEqual(raised.exception.code, 2)

    def test_git_subprocesses_clear_hook_environment(self):
        with patch.dict(os.environ, {"GIT_DIR": "/bad", "GIT_INDEX_FILE": "/bad-index"}):
            self.assertNotIn("GIT_DIR", public.git_env())
            self.assertNotIn("GIT_INDEX_FILE", public.git_env())
            self.init_repo()
        self.assertTrue((self.root / ".git").is_dir())

    def test_public_git_identity_is_field_scoped_and_preserves_other_findings(self):
        owner = public.REPO.split("/", 1)[0].encode()
        identity = owner + b" <" + public.SUPPORT_EMAIL.encode() + b"> 1792169467 +0800"
        commit = b"tree " + b"a" * 40 + b"\nauthor " + identity + b"\ncommitter " + identity + b"\n\nsafe\n"
        self.assertTrue(public.privacy_problems(commit, "/private-home"))
        self.assertEqual(public.object_privacy_problems(commit, "/private-home", kind="commit"), [])
        rejected = [
            (commit, "blob", ()),
            (commit + b"old owner " + owner, "commit", ()),
            (commit.replace(b"author " + owner, b"author prefix" + owner), "commit", ()),
            (commit.replace(public.SUPPORT_EMAIL.encode(), b"someone@" + b"gmail.com"), "commit", ()),
            (commit + b"ghp_" + b"a" * 30, "commit", ()),
            (commit + b"phone=" + b"138" + b"00138000", "commit", ()),
            (commit, "commit", (owner,)),
            (commit.replace(b"+0800", b"+08x0"), "commit", ()),
            (commit.replace(b"\n\n", b"\n"), "commit", ()),
            (commit + b"/private-home/data", "commit", ()),
        ]
        for data, kind, secrets in rejected:
            with self.subTest(kind=kind, data=data[-60:]):
                self.assertTrue(public.object_privacy_problems(data, "/private-home", secrets, kind))
        tag = b"object " + b"a" * 40 + b"\ntagger " + identity + b"\n\nsafe tag\n"
        self.assertEqual(public.object_privacy_problems(tag, "/private-home", kind="tag"), [])
        self.assertEqual(public.object_privacy_problems(b"tree x\nauthor safe <public@example.invalid> 1 +0000\n\nsafe\n",
                                                      "/private-home", kind="commit"), [])

    def test_real_history_keeps_approved_git_identity_without_rewriting_objects(self):
        self.init_repo()
        tree = public.run(["git", "rev-parse", "HEAD^{tree}"], self.root).strip()
        parent = public.run(["git", "rev-parse", "HEAD"], self.root).strip()
        owner = public.REPO.split("/", 1)[0]
        env = public.git_env()
        env.update(GIT_AUTHOR_NAME=owner, GIT_COMMITTER_NAME=owner,
                   GIT_AUTHOR_EMAIL=public.SUPPORT_EMAIL, GIT_COMMITTER_EMAIL=public.SUPPORT_EMAIL)
        commit = subprocess.run(["git", "commit-tree", tree, "-p", parent, "-m", "public identity"],
                                cwd=self.root, env=env, text=True, capture_output=True, check=True).stdout.strip()
        public.run(["git", "update-ref", "HEAD", commit], self.root)
        before = public.run(["git", "cat-file", "-p", commit], self.root, binary=True)
        tag_env = public.git_env()
        tag_env["GIT_COMMITTER_DATE"] = "2001-01-01T00:00:00+0000"
        tag_env["GIT_AUTHOR_DATE"] = "2001-01-01T00:00:00+0000"
        subprocess.run(["git", "tag", "-a", "public-fixture", "-m", "safe tag"],
                       cwd=self.root, env=tag_env, check=True)
        public.audit_history(self.root, "/private-home")
        self.assertEqual(before, public.run(["git", "cat-file", "-p", commit], self.root, binary=True))
        public.run(["git", "commit", "--allow-empty", "-qm", "old owner " + owner], self.root)
        with self.assertRaisesRegex(ValueError, "outside GitHub namespace"):
            public.audit_history(self.root, "/private-home")

    def test_api_history_fallback_walks_commits_trees_and_blobs(self):
        commits = {
            "new": {"sha": "new", "parents": [{"sha": "old"}],
                    "tree": {"sha": "tree-new"}, "message": "safe new"},
            "old": {"sha": "old", "parents": [],
                    "tree": {"sha": "tree-old"}, "message": "safe old"},
        }
        trees = {
            "tree-new": [{"path": "README.md", "type": "blob", "sha": "blob-new"}],
            "tree-old": [{"path": "README.md", "type": "blob", "sha": "blob-old"}],
        }
        blobs = {"blob-new": b"safe new", "blob-old": b"safe old"}

        def api(path):
            if path.startswith("git/commits/"):
                return commits[path.rsplit("/", 1)[1]]
            if path.startswith("git/trees/"):
                tree_id = path.rsplit("/", 1)[1].split("?", 1)[0]
                return {"tree": trees[tree_id], "truncated": False}
            if path.startswith("git/blobs/"):
                return {"encoding": "base64", "content": __import__("base64").b64encode(
                    blobs[path.rsplit("/", 1)[1]]).decode()}
            raise AssertionError(path)

        with patch.object(public, "github_api_json", side_effect=api):
            self.assertTrue(public.audit_public_history_api("new", "/private-home"))

    def test_api_history_fallback_accepts_wrapped_base64_blob_content(self):
        base = {"sha": "new", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
        payload = b"safe blob content that crosses a wrapped base64 line boundary " * 4
        encoded = __import__("base64").b64encode(payload).decode()
        wrapped = "\n".join(encoded[index:index + 60] for index in range(0, len(encoded), 60)) + "\n"

        def api(path):
            if path == "git/commits/new":
                return base
            if path.startswith("git/trees/"):
                return {"tree": [{"path": "README.md", "type": "blob", "sha": "blob"}], "truncated": False}
            if path == "git/blobs/blob":
                return {"encoding": "base64", "content": wrapped}
            raise AssertionError(path)

        with patch.object(public, "github_api_json", side_effect=api):
            self.assertTrue(public.audit_public_history_api("new", "/private-home"))

    def test_api_history_fallback_rejects_sensitive_historical_blob(self):
        def api(path):
            if path == "git/commits/new":
                return {"sha": "new", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
            if path.startswith("git/trees/"):
                return {"tree": [{"path": "README.md", "type": "blob", "sha": "blob"}], "truncated": False}
            if path == "git/blobs/blob":
                return {"encoding": "base64", "content": __import__("base64").b64encode(
                    b"ghp_" + b"a" * 30).decode()}
            raise AssertionError(path)

        with patch.object(public, "github_api_json", side_effect=api), self.assertRaisesRegex(
                ValueError, "credential"):
            public.audit_public_history_api("new", "/private-home")

    def test_github_api_json_uses_authenticated_gh_after_api_rate_limit(self):
        from urllib.error import HTTPError

        error = HTTPError("https://api.github.com/test", 403, "rate limit", {}, None)
        with patch.object(public, "urlopen", side_effect=error), \
                patch.object(public.subprocess, "run") as run:
            expected = "repos/%s/test" % public.REPO
            run.return_value = subprocess.CompletedProcess(
                ["gh", "api", expected], 0, '{"ok": true}\n', "")
            self.assertEqual(public.github_api_json("test"), {"ok": True})
            self.assertEqual(run.call_args.args[0], ["gh", "api", expected])

    def test_github_api_json_preserves_non_rate_limit_http_errors(self):
        from urllib.error import HTTPError

        error = HTTPError("https://api.github.com/test", 500, "server error", {}, None)
        with patch.object(public, "urlopen", side_effect=error), \
                patch.object(public.subprocess, "run") as run:
            with self.assertRaises(HTTPError):
                public.github_api_json("test")
            run.assert_not_called()

    def test_github_api_json_reports_authenticated_gh_failure(self):
        from urllib.error import HTTPError

        error = HTTPError("https://api.github.com/test", 403, "rate limit", {}, None)
        with patch.object(public, "urlopen", side_effect=error), \
                patch.object(public.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["gh", "api", "test"], 1, "", "permission denied")
            with self.assertRaises(HTTPError):
                public.github_api_json("test")

    def test_github_api_json_reads_json_and_rejects_non_object(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"ok": true}'

        with patch.object(public, "urlopen", return_value=Response()) as open_url:
            self.assertEqual(public.github_api_json("git/ref/heads/public-source"), {"ok": True})
            request = open_url.call_args.args[0]
            self.assertIn("api.github.com", request.full_url)
            self.assertEqual(request.headers["X-github-api-version"], "2022-11-28")

        class BadResponse(Response):
            def read(self): return b'[]'

        with patch.object(public, "urlopen", return_value=BadResponse()), self.assertRaisesRegex(
                ValueError, "must be an object"):
            public.github_api_json("git/ref/heads/public-source")

    def test_api_history_fallback_rejects_truncated_tree_invalid_blob_and_bad_encoding(self):
        base = {"sha": "new", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
        with patch.object(public, "github_api_json", side_effect=lambda path: base if path == "git/commits/new"
                          else {"tree": [], "truncated": True}), self.assertRaisesRegex(ValueError, "truncated"):
            public.audit_public_history_api("new", "/private-home")

        with patch.object(public, "github_api_json", side_effect=lambda path: base if path == "git/commits/new"
                          else {"tree": "invalid", "truncated": False}), self.assertRaisesRegex(ValueError, "invalid"):
            public.audit_public_history_api("new", "/private-home")

        def bad_encoding(path):
            if path == "git/commits/new": return base
            if path.startswith("git/trees/"): return {"tree": [{"path": "x", "type": "blob", "sha": "blob"}], "truncated": False}
            return {"encoding": "utf-8", "content": "not-base64"}

        with patch.object(public, "github_api_json", side_effect=bad_encoding), self.assertRaisesRegex(ValueError, "encoding"):
            public.audit_public_history_api("new", "/private-home")

        def bad_blob(path):
            if path == "git/commits/new": return base
            if path.startswith("git/trees/"): return {"tree": [{"path": "x", "type": "blob", "sha": "blob"}], "truncated": False}
            return {"encoding": "base64", "content": "%%%"}

        with patch.object(public, "github_api_json", side_effect=bad_blob), self.assertRaisesRegex(ValueError, "invalid"):
            public.audit_public_history_api("new", "/private-home")

    def test_api_history_fallback_rejects_parent_cycle_and_skips_non_blob_entries(self):
        cycle = {"sha": "new", "parents": [{"sha": "new"}], "tree": {"sha": "tree"}, "message": "safe"}
        def cyclic_api(path):
            if path == "git/commits/new": return cycle
            return {"tree": [], "truncated": False}
        with patch.object(public, "github_api_json", side_effect=cyclic_api), self.assertRaisesRegex(ValueError, "parent cycle"):
            public.audit_public_history_api("new", "/private-home")

        base = {"sha": "new", "parents": [], "tree": {"sha": "tree"}, "message": "safe"}
        def entries(path):
            if path == "git/commits/new": return base
            if path.startswith("git/blobs/"):
                return {"encoding": "base64", "content": __import__("base64").b64encode(b"safe").decode()}
            return {"tree": [{"path": "AGENTS.md", "type": "blob", "sha": "blob"},
                             {"path": "folder", "type": "tree"}, {"path": "missing", "type": "blob"}],
                    "truncated": False}
        with patch.object(public, "github_api_json", side_effect=entries):
            self.assertRaisesRegex(ValueError, "internal history entry: AGENTS.md", public.audit_public_history_api,
                                   "new", "/private-home")

        with patch.object(public, "run", side_effect=subprocess.CalledProcessError(128, "git")), \
                patch.object(public, "github_api_json", return_value={"object": {"sha": "tip"}}), \
                patch.object(public, "audit_public_history_api", return_value=True) as audit:
            self.assertTrue(public.audit_public_history(self.root))
        audit.assert_called_once_with("tip", str(Path.home()), [])

    def test_api_history_fallback_requires_a_tip_sha(self):
        with patch.object(public, "run", side_effect=subprocess.CalledProcessError(128, "git")), \
                patch.object(public, "github_api_json", return_value={"object": {}}), \
                self.assertRaisesRegex(ValueError, "no commit SHA"):
            public.audit_public_history(self.root)

    def test_history_preflight_uses_local_remote_and_does_not_push_or_move_private_head(self):
        self.init_repo()
        remote = self.root.parent / "public.git"
        public.run(["git", "init", "--bare", "-q", str(remote)], self.root)
        public.run(["git", "push", "-q", str(remote), "HEAD:refs/heads/public-source"], self.root)
        before = public.run(["git", "rev-parse", "HEAD"], self.root)
        refs = public.run(["git", "ls-remote", "--heads", str(remote)], self.root)
        (self.root / "untracked-private.py").write_text("private local fixture\n")
        self.assertTrue(public.audit_public_history(self.root, str(remote)))
        self.assertEqual(before, public.run(["git", "rev-parse", "HEAD"], self.root))
        self.assertEqual(refs, public.run(["git", "ls-remote", "--heads", str(remote)], self.root))
        self.assertTrue((self.root / "untracked-private.py").is_file())
        empty = self.root.parent / "empty-public.git"
        public.run(["git", "init", "--bare", "-q", str(empty)], self.root)
        self.assertFalse(public.audit_public_history(self.root, str(empty)))

    def test_history_preflight_cli_is_separate_from_publish_and_export(self):
        with patch.object(public, "audit_public_history", return_value=True) as audit, \
                patch.object(public, "export_source") as export, patch.object(public, "push_source") as push:
            self.assertEqual(public.main(["--audit-public-history"]), 0)
        audit.assert_called_once_with()
        export.assert_not_called()
        push.assert_not_called()
        for flag in ("--publish", "--source-only", "--self-test"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit), \
                    patch.object(public, "audit_public_history") as audit:
                public.main(["--audit-public-history", flag])
            audit.assert_not_called()

    def test_export_excludes_internal_pointer_guard_tests(self):
        self.assertTrue(public.export_excluded("tests/test_agents_pointers.py"))

    def test_history_audit_tolerates_pointer_guard_test_published_before_it_was_excluded(self):
        # v1.4.111 的公开快照带出过 tests/test_agents_pointers.py，它留在公开历史里。
        # 后来改成"导出时丢弃"，不能因此让历史审计把今后每一次发布都拦下
        # （v1.4.112 的 --prepare-only 实测：internal history entry）。
        self.assertTrue(public.export_excluded("tests/test_agents_pointers.py"))
        self.write_docs_dir_files(["tests/test_agents_pointers.py"])
        self.init_repo()
        public.audit_history(self.root, "/Users/" + "fixture-owner")
        # 真正的内部清单进了历史仍然必须被拦：放宽的只是这一条已公开过的路径。
        (self.root / "AGENTS.md").write_text("internal overview\n")
        public.run(["git", "add", "AGENTS.md"], self.root)
        public.run(["git", "commit", "-qm", "internal file by mistake"], self.root)
        with self.assertRaisesRegex(ValueError, "internal history entry: AGENTS.md"):
            public.audit_history(self.root, "/Users/" + "fixture-owner")

    def test_adding_an_export_only_path_never_blocks_the_history_audit(self):
        # 守的是一整类：往“导出时丢弃”的表里加路径，不许因此让历史审计拦住此后每一次发布。
        # v1.4.112 的 --prepare-only 实测过一次：该路径已随更早的公开快照发布、留在公开历史里。
        # 为什么不用行为之外的办法：历史审计只对远端 public-source 历史真跑，本地没有别的办法复现。
        newcomer = "tests/zz_export_only_newcomer.py"
        self.write_docs_dir_files([newcomer])
        self.init_repo()
        with patch.object(public, "EXPORT_ONLY", public.EXPORT_ONLY + (newcomer,)):
            self.assertTrue(public.export_excluded(newcomer))
            public.audit_history(self.root, "/Users/" + "fixture-owner")

    def test_every_hard_excluded_path_is_still_refused_in_history(self):
        # 放宽只能发生在“仅导出丢弃”那张表；真内部清单进了历史必须逐项被拦。
        for name in public.EXCLUDED:
            tail = name.rsplit("/", 1)[-1]
            target = name if "." in tail else name + "/fixture.txt"
            self.write_docs_dir_files([target])
        self.init_repo()
        with self.assertRaises(ValueError) as caught:
            public.audit_history(self.root, "/Users/" + "fixture-owner")
        for name in public.EXCLUDED:
            with self.subTest(path=name):
                self.assertIn("internal history entry: " + name, str(caught.exception))

    def snapshot_probe_command(self, record):
        """在快照副本里运行、把自己看到的现场写进 record 的命令（不依赖真实 run_tests.sh）。"""
        script = (
            "import json, os, sys\n"
            "keys = ('SF_PUBLIC_REGRESSION', 'QT_QPA_PLATFORM', 'SF_SKIP_COVERAGE', 'SF_RANDOM_ORDER',\n"
            "        'SF_GUARD_PROBE', 'SF_LOCK_PROBE', 'SF_LOCK_PROBE_DIR', 'GIT_DIR', 'GIT_INDEX_FILE')\n"
            "venv = os.path.join(os.getcwd(), '.venv')\n"
            "json.dump({'cwd': os.path.realpath(os.getcwd()),\n"
            "           'has_agents': os.path.exists('AGENTS.md'),\n"
            "           'venv_target': os.path.realpath(venv) if os.path.islink(venv) else None,\n"
            "           'env': {k: os.environ.get(k) for k in keys}},\n"
            "          open(sys.argv[1], 'w'))\n")
        return [sys.executable, "-c", script, str(record)]

    def test_snapshot_regression_runs_in_the_exported_tree_with_public_ci_env(self):
        # 公开 CI 跑的是脱敏快照，不是开发树；发布前在同一份快照里按同一口径跑一遍，
        # 才能在不可逆动作之前看见“只有快照里才红”的那一类（v1.4.111 实测：读 AGENTS.md 的测试被带出）。
        (self.root / "AGENTS.md").write_text("internal overview\n")
        self.init_repo()
        (self.root / ".venv" / "bin").mkdir(parents=True)
        record = self.root.parent / "record.json"
        hostile = {"SF_SKIP_COVERAGE": "1", "SF_RANDOM_ORDER": "1", "SF_GUARD_PROBE": "1",
                   "SF_LOCK_PROBE": "1", "SF_LOCK_PROBE_DIR": "/nonexistent",
                   "GIT_DIR": "/nonexistent", "GIT_INDEX_FILE": "/nonexistent",
                   "QT_QPA_PLATFORM": "cocoa"}
        before = public.run(["git", "status", "--porcelain"], self.root)
        with patch.dict(os.environ, hostile), \
                patch.object(public, "push_source") as push, \
                patch.object(public, "upload_asset") as upload:
            code = public.regress_snapshot(self.root, self.snapshot_probe_command(record),
                                           work=self.root.parent / "regress")
        self.assertEqual(code, 0)
        push.assert_not_called()
        upload.assert_not_called()
        self.assertEqual(public.run(["git", "status", "--porcelain"], self.root), before)
        seen = json.loads(record.read_text())
        self.assertNotEqual(Path(seen["cwd"]), self.root.resolve())
        self.assertTrue(Path(seen["cwd"]).is_relative_to((self.root.parent / "regress").resolve()))
        self.assertFalse(seen["has_agents"], "the snapshot must not carry the internal overview")
        self.assertEqual(seen["env"]["SF_PUBLIC_REGRESSION"], "1")
        self.assertEqual(seen["env"]["QT_QPA_PLATFORM"], "offscreen")
        for name in ("SF_SKIP_COVERAGE", "SF_RANDOM_ORDER", "SF_GUARD_PROBE", "SF_LOCK_PROBE",
                     "SF_LOCK_PROBE_DIR", "GIT_DIR", "GIT_INDEX_FILE"):
            with self.subTest(name=name):
                self.assertIsNone(seen["env"][name], name + " must not reach the snapshot run")
        # 快照里没有解释器环境，指向开发树的 .venv；它是未跟踪链接，不进快照提交。
        self.assertEqual(Path(seen["venv_target"]), (self.root / ".venv").resolve())

    def test_snapshot_regression_goes_red_for_a_test_that_reads_an_internal_file(self):
        # 这就是 v1.4.111 的形状：测试读 AGENTS.md，开发树里读得到，快照里没有这个文件。
        (self.root / "AGENTS.md").write_text("internal overview\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_reads_overview.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_overview_is_readable(self):\n"
            "        open('AGENTS.md', encoding='utf-8').read()\n")
        self.init_repo()
        command = [sys.executable, "-m", "unittest", "tests.test_reads_overview"]
        control = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(control.returncode, 0, "in the development tree the test is green")
        code = public.regress_snapshot(self.root, command, work=self.root.parent / "regress")
        self.assertNotEqual(code, 0)

    def test_snapshot_regression_returns_the_commands_own_failure_code(self):
        self.init_repo()
        code = public.regress_snapshot(self.root, [sys.executable, "-c", "raise SystemExit(7)"],
                                       work=self.root.parent / "regress")
        self.assertEqual(code, 7)

    def test_snapshot_regression_writes_a_bound_success_receipt_and_log(self):
        """The production change that must fail this test is receipt emission."""
        import release_anchor

        self.init_repo()
        anchor_path = self.root / "build/release-anchor.json"
        anchor = release_anchor.create_anchor(self.root, anchor_path, public.APP_VERSION, None)
        receipt_path = self.root / "build/public-snapshot-receipt.json"
        code = public.regress_snapshot(
            self.root, [sys.executable, "-c", "print('snapshot green')"],
            work=self.root.parent / "regress", anchor_path=anchor_path, evidence_out=receipt_path,
        )

        self.assertEqual(code, 0)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["schema_version"], 1)
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["anchor_id"], anchor["anchor_id"])
        self.assertEqual(receipt["anchor_digest"], release_anchor.anchor_digest(anchor))
        self.assertEqual(receipt["source_identity"], anchor["source_identity"])
        self.assertEqual(receipt["argv"], [sys.executable, "-c", "print('snapshot green')"])
        self.assertEqual(receipt["exit_code"], 0)
        self.assertFalse(receipt["inflight"])
        self.assertEqual(receipt["snapshot_tree_token"], public.run(
            ["git", "rev-parse", "HEAD"], Path(receipt["snapshot_path"])).strip())
        self.assertEqual(receipt["export_policy_token"], public._snapshot_export_policy_token())  # discipline-ok(R5): receipt must match the private export-policy seam
        self.assertEqual(receipt["environment"]["required"], {
            "SF_PUBLIC_REGRESSION": "1", "QT_QPA_PLATFORM": "offscreen",
        })
        self.assertEqual(receipt["environment"]["scrubbed"], list(public.SNAPSHOT_SCRUBBED_ENV))
        self.assertNotIn("GIT_DIR", receipt["environment"]["forwarded"])
        log = Path(receipt["log_path"])
        self.assertTrue(log.is_file())
        self.assertEqual(receipt["log_sha256"], hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertIn("snapshot green", log.read_text(encoding="utf-8"))
        self.assertTrue(receipt["started_at"])
        self.assertTrue(receipt["ended_at"])

    def test_snapshot_regression_writes_a_nonreusable_failure_receipt(self):
        """The production change that must fail this test is failed-receipt emission."""
        import release_anchor

        self.init_repo()
        anchor_path = self.root / "build/release-anchor.json"
        release_anchor.create_anchor(self.root, anchor_path, public.APP_VERSION, None)
        receipt_path = self.root / "build/public-snapshot-receipt.json"
        code = public.regress_snapshot(
            self.root, [sys.executable, "-c", "raise SystemExit(7)"],
            work=self.root.parent / "regress", anchor_path=anchor_path, evidence_out=receipt_path,
        )

        self.assertEqual(code, 7)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertNotEqual(receipt["status"], "passed")
        self.assertEqual(receipt["exit_code"], 7)
        self.assertFalse(receipt["inflight"])
        self.assertTrue(Path(receipt["log_path"]).is_file())

    def test_snapshot_receipt_atomic_write_keeps_previous_receipt_when_replace_fails(self):
        """The production change that must fail this test is atomic receipt writing."""
        import release_anchor

        self.init_repo()
        anchor_path = self.root / "build/release-anchor.json"
        release_anchor.create_anchor(self.root, anchor_path, public.APP_VERSION, None)
        receipt_path = self.root / "build/public-snapshot-receipt.json"
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text('{"previous": true}\n', encoding="utf-8")
        before = receipt_path.read_bytes()
        with patch.object(public.os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                public.regress_snapshot(
                    self.root, [sys.executable, "-c", "pass"], work=self.root.parent / "regress",
                    anchor_path=anchor_path, evidence_out=receipt_path,
                )
        self.assertEqual(receipt_path.read_bytes(), before)

    def test_snapshot_regression_writes_failure_receipt_before_reraising_export_error(self):
        """The production change that must fail this test is exception-path receipt emission."""
        import release_anchor

        self.init_repo()
        anchor_path = self.root / "build/release-anchor.json"
        release_anchor.create_anchor(self.root, anchor_path, public.APP_VERSION, None)
        receipt_path = self.root / "build/public-snapshot-receipt.json"
        with patch.object(public, "export_source", side_effect=ValueError("export failed")):
            with self.assertRaisesRegex(ValueError, "export failed"):
                public.regress_snapshot(
                    self.root, work=self.root.parent / "regress", anchor_path=anchor_path,
                    evidence_out=receipt_path,
                )
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["error_type"], "ValueError")
        self.assertFalse(receipt["inflight"])

    def test_regress_snapshot_flag_returns_the_regression_code_and_stands_alone(self):
        with patch.object(public, "regress_snapshot", return_value=3) as regress, \
                patch.object(public, "export_source") as export:
            self.assertEqual(public.main(["--regress-snapshot"]), 3)
        regress.assert_called_once_with()
        export.assert_not_called()
        for flag in ("--publish", "--source-only", "--self-test", "--audit-public-history"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit), \
                    patch.object(public, "regress_snapshot") as regress:
                public.main(["--regress-snapshot", flag])
            regress.assert_not_called()
        with self.assertRaises(SystemExit):
            public.main(["--regress-snapshot", "--snapshot-anchor", "only-anchor"])
        with self.assertRaises(SystemExit):
            public.main(["--evidence-out", "only-evidence"])

    def test_public_release_helpers_reject_bad_asset_and_cli_audit_mode(self):
        asset = self.root / "asset.zip"
        asset.write_bytes(b"fixture")
        with patch.object(public, "run", return_value=json.dumps({"assets": []})):
            public.upload_asset(asset)
        with patch.object(public, "run", return_value=json.dumps({"assets": [{"name": asset.name}]})), \
                self.assertRaises(ValueError):
            public.upload_asset(asset)
        with patch.object(public, "audit_public_history", return_value=False) as audit:
            self.assertEqual(public.main(["--audit-public-history"]), 0)
        audit.assert_called_once_with()
        with self.assertRaisesRegex(ValueError, "Existing immutable asset differs"):
            with patch.object(public, "run", return_value=json.dumps({"assets": [{"name": asset.name,
                                                                        "digest": "sha256:wrong"}]})):
                public.upload_asset(asset)
        with self.assertRaisesRegex(OSError, "read denied"):
            with patch.object(Path, "read_bytes", side_effect=OSError("read denied")):
                asset.read_bytes()
        with patch.object(public, "regress_snapshot", return_value=7) as regress:
            self.assertEqual(public.main(["--regress-snapshot", "--snapshot-anchor", "a",
                                          "--evidence-out", "b"]), 7)
        regress.assert_called_once_with(anchor_path=Path("a"), evidence_out=Path("b"))

        with self.assertRaises(SystemExit):
            public.main(["--regress-snapshot", "--snapshot-anchor", "anchor"])
        with self.assertRaises(SystemExit):
            public.main(["--regress-snapshot", "--evidence-out", "receipt"])
        with self.assertRaises(SystemExit):
            public.main(["--regress-snapshot", "--publish"])
        with self.assertRaises(SystemExit):
            public.main(["--snapshot-anchor", "anchor"])

    def test_export_excludes_internal_docs_and_cleans_paths(self):
        home = str(Path.home())
        (self.root / "example.py").write_text("# %s/project .private_tools\n" % home)
        (self.root / "AGENTS.md").write_text("private internal instructions")
        reports = self.root / "outputs"
        reports.mkdir()
        (reports / "report.md").write_text("internal report")
        self.init_repo()
        out = self.root.parent / "snapshot"
        public.export_source(out, self.root)
        self.assertFalse((out / "AGENTS.md").exists())
        self.assertFalse((out / "outputs").exists())
        self.assertEqual((out / "example.py").read_text(), "# /Users/example/project .private_tools\n")
        self.assertEqual(public.run(["git", "rev-list", "--count", "HEAD"], out).strip(), "1")
        exported_problems = docs.problems(out, docs.APP_VERSION)
        self.assertEqual(exported_problems, [])

    def write_docs_dir_files(self, names):
        for name in names:
            path = self.root / name
            if path.exists():
                continue  # setUp 已放入真实的对外文档，不能被占位文字覆盖
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture for " + name + "\n")

    def test_export_keeps_architecture_contract_required_by_public_architecture_tests(self):
        self.write_docs_dir_files(["docs/agents/architecture_contract.json"])
        source = ROOT / "docs/agents/architecture_contract.json"
        (self.root / "docs/agents/architecture_contract.json").write_bytes(source.read_bytes())
        self.init_repo()
        out = self.root.parent / "architecture-contract"
        public.export_source(out, self.root)
        self.assertEqual((out / "docs/agents/architecture_contract.json").read_bytes(), source.read_bytes())

    def test_export_keeps_only_the_registered_docs_dir_files(self):
        internal = ("docs/TODO.md", "docs/COMMIT_WORKFLOW.md", "docs/PERFORMANCE_AUDIT_2026-10-15.md",
                    "docs/superpowers/plans/plan.md")
        self.write_docs_dir_files(internal + public.PUBLIC_DOCS_DIR_FILES)
        self.init_repo()
        out = self.root.parent / "docs-scope"
        public.export_source(out, self.root)
        exported = {str(p.relative_to(out)) for p in (out / "docs").rglob("*") if p.is_file()}
        self.assertEqual(exported, set(public.PUBLIC_DOCS_DIR_FILES), exported)

    def test_uncommitted_internal_doc_does_not_block_the_export(self):
        self.write_docs_dir_files(["docs/TODO.md"])
        self.init_repo()
        (self.root / "docs/TODO.md").write_text("edited after the commit\n")
        out = self.root.parent / "dirty-internal-doc"
        public.export_source(out, self.root)
        self.assertFalse((out / "docs/TODO.md").exists())

    def test_history_audit_tolerates_docs_published_before_the_scope_narrowed(self):
        # 以前的公开快照带出过 docs/TODO.md；它留在旧提交里，不能拦住今后的每一次发布。
        self.write_docs_dir_files(["docs/TODO.md"])
        self.init_repo()
        public.audit_history(self.root, "/Users/" + "fixture-owner")

    def test_exported_markdown_links_never_point_at_dropped_files(self):
        listed = public.run(["git", "ls-files", "-z"], ROOT).split("\0")
        broken = []
        for name in filter(None, listed):
            if public.export_excluded(name) or not name.endswith(".md"):
                continue
            path = ROOT / name
            if not path.is_file():
                continue
            for target in re.findall(r"\]\(([^)#\s]+)", path.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = os.path.normpath(os.path.join(os.path.dirname(name), target))
                if public.export_excluded(resolved):
                    broken.append("%s -> %s" % (name, target))
        self.assertEqual(broken, [], "导出的文档链接指向了不随公开源码发布的文件")

    def test_export_rejects_uncommitted_code_but_carries_generated_guide(self):
        self.init_repo()
        (self.root / "new.py").write_text("print('uncommitted')")
        with self.assertRaises(ValueError):
            public.export_source(self.root.parent / "rejected", self.root)
        (self.root / "new.py").unlink()
        guide = self.root / "docs/INSTALL.md"
        with guide.open("a") as stream:
            stream.write("\nNew generated checksum explanation.\n")
        out = self.root.parent / "accepted"
        public.export_source(out, self.root)
        self.assertEqual((out / "docs/INSTALL.md").read_bytes(), guide.read_bytes())

    def test_export_rejects_missing_security_and_personal_contact(self):
        self.init_repo()
        (self.root / "SECURITY.md").write_text("incomplete")
        with self.assertRaises(ValueError):
            public.export_source(self.root.parent / "missing", self.root)

    def test_history_audit_rejects_old_secrets_even_after_they_are_removed(self):
        self.assertEqual(public.self_test(), 0)

    def test_empty_history_is_not_treated_as_clean(self):
        public.run(["git", "init", "-q"], self.root)
        with self.assertRaises(ValueError):
            public.audit_history(self.root, "/Users/" + "fixture-owner")

    def test_private_history_entries_are_rejected(self):
        (self.root / "config.json").write_text("{}")
        self.init_repo()
        with self.assertRaises(ValueError):
            public.audit_history(self.root, "/Users/" + "fixture-owner")

    def test_exact_signing_material_is_detected_even_in_binary_blob(self):
        secret = bytes(range(32))
        self.assertIn("release signing secret", public.privacy_problems(b"\0" + secret, "unused", [secret]))
        key = self.root / ".private_tools/update_signing_key.txt"
        key.parent.mkdir()
        key.write_text(secret.hex())
        self.assertIn(secret, public.signing_secrets(self.root))
        import base64
        key.write_bytes(base64.b64encode(secret))
        self.assertIn(secret, public.signing_secrets(self.root))

    def test_namespace_exemption_does_not_allow_bare_numeric_identifier(self):
        owner = public.REPO.split("/", 1)[0].encode()
        number = owner.split(b"-", 1)[0]
        self.assertEqual(public.privacy_problems(public.REPO.encode(), "unused"), [])
        self.assertTrue(public.privacy_problems(number, "unused"))

    def test_no_python_source_carries_a_personal_mailbox_the_public_export_would_refuse(self):
        # The public export refuses the whole release on the first such address, and it only runs at
        # the start of the publish step. An example address in a comment (v1.4.105) stopped a finished
        # candidate there; this finds the same thing at commit time. Only the personal-mailbox rule is
        # checked: other rules look at export-time rewrites that this test does not reproduce.
        found = []
        for pattern in ("*.py", "tools/*.py", "tests/*.py"):
            for path in sorted(ROOT.glob(pattern)):
                if "personal contact" in public.privacy_problems(path.read_bytes(), "unused"):
                    found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [], "use a reserved example domain or split the literal")

    def test_only_approved_support_mailbox_is_public(self):
        self.assertEqual(public.privacy_problems(C.SUPPORT_EMAIL.encode(), "unused"), [])
        other_mail = b"someone" + b"@" + b"qq.com"
        self.assertIn("personal contact", public.privacy_problems(other_mail, "unused"))
        number = public.REPO.split("/", 1)[0].split("-", 1)[0].encode()
        self.assertTrue(public.privacy_problems(number, "unused"))

    def test_snapshot_receipt_arguments_are_all_or_none(self):
        self.init_repo()
        with self.assertRaisesRegex(ValueError, "both anchor_path and evidence_out"):
            public.regress_snapshot(self.root, work=self.root.parent / "regress",
                                    anchor_path=self.root / "anchor.json")
        with self.assertRaisesRegex(ValueError, "both anchor_path and evidence_out"):
            public.regress_snapshot(self.root, work=self.root.parent / "regress",
                                    evidence_out=self.root / "receipt.json")

    def test_snapshot_regression_records_timeout_output_and_uses_124(self):
        import release_anchor

        self.init_repo()
        anchor_path = self.root / "build/release-anchor.json"
        release_anchor.create_anchor(self.root, anchor_path, public.APP_VERSION, None)
        receipt_path = self.root / "build/public-snapshot-receipt.json"
        original_run = public.subprocess.run

        def run(command, **kwargs):
            if command[:2] == [sys.executable, "-c"]:
                raise subprocess.TimeoutExpired(command, 3, output=b"partial stdout", stderr=b"partial stderr")
            return original_run(command, **kwargs)

        with patch.object(public.subprocess, "run", side_effect=run), \
                self.assertRaises(subprocess.TimeoutExpired):
            public.regress_snapshot(
                self.root, [sys.executable, "-c", "pass"], work=self.root.parent / "regress",
                anchor_path=anchor_path, evidence_out=receipt_path)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["exit_code"], 124)
        self.assertEqual(receipt["status"], "failed")
        log = Path(receipt["log_path"]).read_text(encoding="utf-8")
        self.assertIn("partial stdout", log)
        self.assertIn("partial stderr", log)

    def test_regress_snapshot_receipt_cli_forwards_both_identity_paths(self):
        with patch.object(public, "regress_snapshot", return_value=3) as regress:
            self.assertEqual(public.main(["--regress-snapshot", "--snapshot-anchor", "a",
                                          "--evidence-out", "b"]), 3)
        regress.assert_called_once_with(anchor_path=Path("a"), evidence_out=Path("b"))

    def test_github_api_json_fallback_rejects_non_object_gh_response(self):
        from urllib.error import HTTPError

        error = HTTPError("https://api.github.com/test", 403, "rate limit", {}, None)
        with patch.object(public, "urlopen", side_effect=error), \
                patch.object(public.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["gh", "api", "test"], 0, "[]", "")):
            with self.assertRaisesRegex(ValueError, "must be an object"):
                public.github_api_json("test")

    def test_release_tools_share_public_identity_without_loading_qt(self):
        import subprocess
        code = """
import sys
sys.path.insert(0, sys.argv[1] + '/tools')
import release_identity, make_update_assets, publish_update_release
assert 'sf_constants' not in sys.modules
assert not any(name.startswith('PyQt6') for name in sys.modules)
assert make_update_assets.REPO == publish_update_release.REPO == release_identity.REPO
assert make_update_assets.TAG == publish_update_release.TAG == release_identity.TAG
"""
        result = subprocess.run([sys.executable, "-c", code, str(ROOT)],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(release_identity.REPO, C.RELEASE_REPO)
        self.assertEqual(release_identity.TAG, C.RELEASE_TAG)
        self.assertEqual(release_identity.SUPPORT_EMAIL, C.SUPPORT_EMAIL)
        self.assertEqual(release_identity.MANIFEST_PATH, C.UPDATE_MANIFEST_NAME)
        from tools import publish_update_release as publisher
        import render_install_guide as guide
        self.assertEqual(publisher.RAW_MANIFEST_URL, C.UPDATE_MANIFEST_URL)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(guide.contact(), C.SUPPORT_EMAIL)
        install_body = (ROOT / "docs/INSTALL.md").read_text()
        local_only = os.environ.get("SF_LOCAL_ONLY") == "1"
        for name in ("README.md", "docs/INSTALL.md"):
            body = (ROOT / name).read_text(encoding="utf-8")
            if local_only and name == "docs/INSTALL.md":
                self.assertIn("本构建仅用于本机覆盖安装", body)
            else:
                self.assertIn("https://github.com/" + C.RELEASE_REPO, body)
        if local_only:
            self.assertNotIn(C.RELEASE_REPO, install_body)
        else:
            self.assertIn(C.SUPPORT_EMAIL, install_body)



    def test_identity_reader_rejects_missing_duplicate_and_executable_values(self):
        config = self.root / "identity.py"
        values = release_identity.load_identity()
        safe = "\n".join("%s = %r" % item for item in values.items())
        config.write_text("raise RuntimeError('must not execute')\n" + safe)
        self.assertEqual(release_identity.load_identity(config), values)
        for invalid in ("", safe + "\nRELEASE_REPO = 'duplicate'",
                        safe.replace(repr(values["SUPPORT_EMAIL"]), "''"),
                        safe.replace(repr(values["SUPPORT_EMAIL"]), "123"),
                        safe.replace(repr(values["SUPPORT_EMAIL"]), "str('not literal')")):
            with self.subTest(config=invalid):
                config.write_text(invalid)
                with self.assertRaises(ValueError):
                    release_identity.load_identity(config)

    def test_old_numeric_contacts_fail_but_normal_numbers_and_urls_pass(self):
        # Compose synthetic old contacts so the public test source itself is clean.
        old_phone = b"138" + b"00138000"
        old_id = b"927" + b"45163"
        owner = C.RELEASE_REPO.split("/", 1)[0].encode()
        rejected = (old_phone, b"phone=" + old_phone, b"QQ: " + old_id,
                    b"old owner " + owner,
                    b"https://example.com/" + C.RELEASE_REPO.encode(),
                    b"prefix" + C.SUPPORT_EMAIL.encode(),
                    # 号码两侧恰好是十六进制字母的普通文字不是哈希，不能因此放行。
                    b"sha256 abc" + old_phone + b"def")
        for value in rejected:
            with self.subTest(value=value):
                self.assertTrue(public.privacy_problems(value, "unused"))
        accepted = (C.SUPPORT_EMAIL.encode(), b"https://github.com/" + owner + b"/repo",
                    b"https://raw.githubusercontent.com/" + C.RELEASE_REPO.encode() + b"/main/file",
                    b"https://api.github.com/repos/" + C.RELEASE_REPO.encode(),
                    b"run 387" + b"04366170", b"value 11.000000000000002",
                    b"20261016001")
        for value in accepted:
            with self.subTest(value=value):
                self.assertEqual(public.privacy_problems(value, "unused"), [])

    def test_phone_check_ignores_digit_runs_inside_full_sha256_digests_but_not_real_numbers(self):
        # 锁文件及质量清单都含完整 SHA-256 指纹，随机 11 位数字可能恰好以 13~19 开头。
        phone = b"138" + b"00138000"

        def digest(position, letter=b"f", prefix=b""):
            """造一枚 64 位指纹，11 位数字落在指定位置，两侧紧贴十六进制字母。"""
            body = {"start": phone + letter * 53, "middle": letter * 26 + phone + letter * 27,
                    "end": letter * 53 + phone}[position]
            self.assertEqual(len(body), 64)
            return prefix + body

        # 仓库里真实出现的两种完整字段：pip 锁文件，和质量清单里带文件权限前缀的 token。
        for prefix, tails in ((b"--hash=sha256:", (b" \\\n", b"\n", b" ")),
                              (b'"token": "0644:', (b'"\n', b'",\n'))):
            for position in ("start", "middle", "end"):
                for letter in (b"a", b"f", b"c"):
                    for tail in tails:
                        value = digest(position, letter, prefix) + tail
                        with self.subTest(prefix=prefix, position=position, letter=letter, tail=tail):
                            self.assertEqual(public.privacy_problems(value, "unused"), [])
        # 真正的号码照样拦：独立出现、被标点或常见文字包住都算。
        for value in (phone, b"phone=" + phone, b"tel: " + phone, b"(" + phone + b")",
                      "联系".encode() + phone + "。".encode()):
            with self.subTest(value=value):
                self.assertTrue(public.privacy_problems(value, "unused"))

    def test_hex_letter_next_to_a_number_is_not_a_digest_exemption(self):
        # 2026-10-29 每日复核发现：把任意 a-f 当豁免会让 phone=a1380... 这类普通文字漏进公开快照。
        # 只有完整的 --hash=sha256:<64 位> 字段里的数字可以放行，其余文字照常检查。
        phone = b"138" + b"00138000"
        for value in (b"phone=a" + phone, b"phone=f" + phone, b"id: c" + phone + b" ",
                      b"x" + phone + b"abc", b"a" + phone + b"f"):
            with self.subTest(value=value):
                self.assertIn("personal phone number", public.privacy_problems(value, "unused"))
        # 字段长度不对、不是 sha256 字段，或只是一串裸的 64 位十六进制，都不享受豁免。
        short = b"--hash=sha256:" + b"f" * 20 + phone + b"f" * 23
        long = b"--hash=sha256:" + b"f" * 30 + phone + b"f" * 24
        other = b"--hash=md5:" + b"f" * 20 + phone + b"f" * 1
        bare = b"f" * 26 + phone + b"f" * 27
        bare_zero = b"0644:" + b"f" * 26 + phone + b"f" * 27
        wrong_key = b'"note": "0644:' + b"f" * 26 + phone + b"f" * 27
        self.assertEqual((len(short) - 14, len(long) - 14, len(bare)), (54, 65, 64))
        for value in (short, long, other, bare, bare_zero, wrong_key):
            with self.subTest(value=value):
                self.assertIn("personal phone number", public.privacy_problems(value, "unused"))
        # 同一行里哈希字段之外的号码不会被哈希“带过”。
        mixed = b"--hash=sha256:" + b"f" * 64 + b" phone=" + phone
        self.assertIn("personal phone number", public.privacy_problems(mixed, "unused"))

    def test_phone_shaped_github_owner_is_exempt_only_in_namespace(self):
        owner = b"138" + b"00138000" + b"-maintainer"
        repo = owner.decode() + "/release"
        with patch.object(public, "REPO", repo):
            for prefix in (b"https://github.com/", b"https://raw.githubusercontent.com/",
                           b"https://api.github.com/repos/"):
                self.assertEqual(public.privacy_problems(prefix + repo.encode(), "unused"), [])
            self.assertTrue(public.privacy_problems(owner, "unused"))
            self.assertTrue(public.privacy_problems(b"https://github.com.evil/" + repo.encode(),
                                                   "unused"))

    def test_one_old_number_in_reachable_history_is_rejected(self):
        self.init_repo()
        path = self.root / "contact.txt"
        path.write_bytes(b"138" + b"00138000")
        public.run(["git", "add", "contact.txt"], self.root)
        public.run(["git", "commit", "-qm", "old contact fixture"], self.root)
        path.write_bytes(b"contact removed")
        public.run(["git", "add", "contact.txt"], self.root)
        public.run(["git", "commit", "-qm", "clean current tree"], self.root)
        with self.assertRaisesRegex(ValueError, "personal phone number"):
            public.audit_history(self.root, "/Users/fixture-owner")

    def test_public_push_uses_only_the_existing_public_parent(self):
        calls = []

        def command(args, *extra, **kwargs):
            calls.append(args)
            if "ls-remote" in args:
                return "abc refs/heads/public-source\n"
            if args[:3] == ["git", "rev-parse", "HEAD^{tree}"]:
                return "new-tree\n"
            if args[:3] == ["git", "rev-parse", "FETCH_HEAD^{tree}"]:
                return "published-tree\n"
            if "commit-tree" in args or "rev-parse" in args:
                return "public-commit\n"
            return ""

        with patch.object(public, "run", side_effect=command), \
                patch.object(public, "audit_history") as audit:
            self.assertEqual(public.push_source(self.root), "public-commit")
        self.assertTrue(any("FETCH_HEAD" in call and "commit-tree" in call for call in calls))
        self.assertFalse(any("--force" in call for call in calls))
        audit.assert_called_once()

    def test_public_push_reuses_an_identical_public_tree_without_new_commit_or_push(self):
        calls = []

        def command(args, *extra, **kwargs):
            calls.append(args)
            if "ls-remote" in args:
                return "public-commit refs/heads/public-source\n"
            if args[:3] == ["git", "rev-parse", "HEAD^{tree}"]:
                return "same-tree\n"
            if args[:3] == ["git", "rev-parse", "FETCH_HEAD^{tree}"]:
                return "same-tree\n"
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return "public-commit\n"
            return ""

        with patch.object(public, "run", side_effect=command), \
                patch.object(public, "audit_history") as audit:
            self.assertEqual(public.push_source(self.root), "public-commit")
        self.assertTrue(any(call[:3] == ["git", "update-ref", "HEAD"] and call[-1] == "FETCH_HEAD"
                            for call in calls))
        self.assertFalse(any("commit-tree" in call for call in calls))
        self.assertFalse(any(call[:2] == ["git", "push"] for call in calls))
        audit.assert_called_once()

    def test_public_first_push_has_no_private_parent(self):
        calls = []

        def command(args, *extra, **kwargs):
            calls.append(args)
            return "commit\n" if "rev-parse" in args else ""

        with patch.object(public, "run", side_effect=command), patch.object(public, "audit_history"):
            public.push_source(self.root)
        self.assertFalse(any("commit-tree" in call or "fetch" in call for call in calls))

    def test_upload_does_not_overwrite_same_name_asset(self):
        asset = self.root / "asset.zip"
        asset.write_bytes(b"example")
        digest = "sha256:" + hashlib.sha256(asset.read_bytes()).hexdigest()
        response = {"assets": [{"name": asset.name, "digest": digest}]}
        with patch.object(public, "run", return_value=json.dumps(response)) as command:
            public.upload_asset(asset)
        command.assert_called_once()
        response["assets"][0]["digest"] = "sha256:different"
        with patch.object(public, "run", return_value=json.dumps(response)), self.assertRaises(ValueError):
            public.upload_asset(asset)

    def test_upload_new_asset_and_cli_source_only(self):
        asset = self.root / "asset.zip"
        asset.write_bytes(b"example")
        with patch.object(public, "run", side_effect=[json.dumps({"assets": []}), ""]) as command:
            public.upload_asset(asset)
        self.assertIn("upload", command.call_args.args[0])
        with patch.object(public, "ROOT", self.root), patch.object(public, "export_source") as export, \
                patch.object(public, "push_source", return_value="commit"), \
                patch.object(public, "upload_asset") as upload:
            self.assertEqual(public.main(["--publish", "--source-only"]), 0)
        export.assert_called_once()
        upload.assert_not_called()

    def test_cli_selftest_and_audit_modes(self):
        with patch.object(public, "self_test", return_value=0) as check:
            self.assertEqual(public.main(["--self-test"]), 0)
        check.assert_called_once()
        self.init_repo()
        with patch.object(public, "ROOT", self.root):
            self.assertEqual(public.main(["--audit", str(self.root)]), 0)

    def test_main_publishes_source_and_dmg_only_after_audited_export(self):
        self.init_repo()
        application = self.root / "build/update_assets" / ("V" + public.APP_VERSION) / (
            "Skyrocket-%s-macos.zip" % public.APP_VERSION)
        application.parent.mkdir(parents=True)
        application.write_bytes(b"application")
        (self.root / "build" / ("Skyrocket-V%s.dmg" % public.APP_VERSION)).write_bytes(b"dmg")
        def archive_command(args, *extra, **kwargs):
            Path(args[args.index("-o") + 1]).write_bytes(b"source")

        with patch.object(public, "ROOT", self.root), patch.object(public, "export_source") as export, \
                patch.object(public, "push_source", return_value="commit"), \
                patch.object(public, "run", side_effect=archive_command) as command, \
                patch.object(public, "upload_asset") as upload, \
                patch.object(public, "publish_documents") as published_docs:
            self.assertEqual(public.main(["--publish"]), 0)
        export.assert_called_once()
        self.assertEqual(upload.call_count, 3)
        self.assertIn("archive", command.call_args.args[0])
        published_docs.assert_called_once()
        receipt = json.loads((self.root / "build" / ("publication-v%s.json" % public.APP_VERSION)).read_text())
        self.assertEqual(receipt["public_commit"], "commit")
        self.assertEqual(receipt["source_zip"]["kind"], "file")
        self.assertTrue(receipt["source_zip"]["content_sha256"])

    def test_publish_copies_all_public_assets_for_the_ota_gate(self):
        self.init_repo()
        application = self.root / "build/update_assets" / ("V" + public.APP_VERSION) / (
            "Skyrocket-%s-macos.zip" % public.APP_VERSION)
        application.parent.mkdir(parents=True)
        application.write_bytes(b"application")
        (self.root / "build" / ("Skyrocket-V%s.dmg" % public.APP_VERSION)).write_bytes(b"dmg")
        output = self.root / "gate-assets"

        def archive_command(args, *extra, **kwargs):
            Path(args[args.index("-o") + 1]).write_bytes(b"source")

        with patch.object(public, "ROOT", self.root), patch.object(public, "export_source"), \
                patch.object(public, "push_source", return_value="commit"), \
                patch.object(public, "run", side_effect=archive_command), \
                patch.object(public, "upload_asset"), patch.object(public, "publish_documents"):
            self.assertEqual(public.main(["--publish", "--assets-output", str(output)]), 0)

        expected_names = {
            "Skyrocket-V%s.dmg" % public.APP_VERSION,
            "Skyrocket-%s-macos.zip" % public.APP_VERSION,
            "Skyrocket-%s-source.zip" % public.APP_VERSION,
            "Skyrocket-%s-SHA256SUMS.txt" % public.APP_VERSION,
        }
        self.assertEqual(expected_names, {path.name for path in output.iterdir()})

    def test_main_stops_after_export_push_or_first_upload_failure(self):
        failures = ("export", "push", "upload")
        for failure in failures:
            with self.subTest(failure=failure):
                calls = []
                application = self.root / "build/update_assets" / ("V" + public.APP_VERSION) / (
                    "Skyrocket-%s-macos.zip" % public.APP_VERSION)
                application.parent.mkdir(parents=True, exist_ok=True)
                application.write_bytes(b"application")
                (self.root / "build" / ("Skyrocket-V%s.dmg" % public.APP_VERSION)).write_bytes(b"dmg")

                def archive_command(args, *extra, **kwargs):
                    calls.append("archive")
                    Path(args[args.index("-o") + 1]).write_bytes(b"source")

                def fail_export(*args, **kwargs):
                    calls.append("export")
                    raise ValueError("export failed")

                def fail_push(*args, **kwargs):
                    calls.append("push")
                    raise ValueError("push failed")

                def fail_upload(*args, **kwargs):
                    calls.append("upload")
                    raise ValueError("upload failed")

                export = fail_export if failure == "export" else lambda *a, **k: calls.append("export")
                push = fail_push if failure == "push" else lambda *a, **k: (calls.append("push") or "commit")
                upload = fail_upload if failure == "upload" else lambda *a, **k: calls.append("upload")
                with patch.object(public, "ROOT", self.root), \
                        patch.object(public, "export_source", side_effect=export), \
                        patch.object(public, "push_source", side_effect=push), \
                        patch.object(public, "run", side_effect=archive_command), \
                        patch.object(public, "upload_asset", side_effect=upload), \
                        patch.object(public, "publish_documents") as published_docs:
                    with self.assertRaises(ValueError):
                        public.main(["--publish"])
                self.assertIn(failure, calls)
                failure_index = calls.index(failure)
                if failure == "export":
                    self.assertEqual(failure_index, 0)
                    self.assertNotIn("push", calls)
                    self.assertNotIn("upload", calls)
                    self.assertNotIn("archive", calls)
                elif failure == "push":
                    self.assertEqual(calls[:2], ["export", "push"])
                    self.assertNotIn("upload", calls)
                    self.assertNotIn("archive", calls)
                else:
                    self.assertEqual(calls[:2], ["export", "push"])
                    self.assertEqual(calls.count("upload"), 1)
                    self.assertNotIn("publish", calls)
                    published_docs.assert_not_called()

    def test_default_branch_docs_update_never_stages_the_manifest(self):
        calls = []

        def command(args, *extra, **kwargs):
            calls.append(args)
            if "clone" in args:
                checkout = Path(args[-1])
                checkout.mkdir()
                (checkout / "Skyrocket-update.json").write_text("unchanged manifest")
            if "diff" in args:
                return "README.md\n"
            return ""

        with patch.object(public, "run", side_effect=command):
            public.publish_documents(self.root)
        stage = next(call for call in calls if "add" in call)
        self.assertNotIn("Skyrocket-update.json", stage)
        self.assertFalse(any("--force" in call for call in calls))
        self.assertTrue(any("push" in call for call in calls))
