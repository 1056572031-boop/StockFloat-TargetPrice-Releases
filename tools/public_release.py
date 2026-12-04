#!/usr/bin/env python3
"""Export and audit corresponding source without exposing private Git history."""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sf_constants import APP_VERSION  # noqa: E402
from tools.release_identity import REPO, SUPPORT_EMAIL, TAG  # noqa: E402
from tools.public_docs_check import problems  # noqa: E402
from tools import quality_evidence  # noqa: E402

PUBLIC_BRANCH = "public-source"
PUBLIC_FEEDBACK_REPO = b"1056572031-boop/Skyrocket-Private-Feedback"
PUBLIC_FEEDBACK_ORIGIN = b"https://skyrocket-feedback-1056572031.pages.dev"
# 两张表分工不同，新增条目前先判断它属于哪一张：
# EXCLUDED 是内部文件，既不导出，也不许出现在要公开的历史里（历史审计硬拒绝）。
EXCLUDED = ("AGENTS.md", "DELIVERY_CHECKLIST.md", "QC_CHECKLIST.md", "backups", "outputs",
            "TESTS_AUDIT_2026-09-14.md", "REFACTOR_CHANGES_V1.3.46.md", "tools/archive",
            "目标价功能技术方案_v6.md", "目标价功能评估_基于v1.2.74.md")
# EXPORT_ONLY 只在导出时丢弃，不进历史审计：文件本身不含隐私，只是依赖公开快照里没有的内部文档，
# 带出去会让公开 CI 变红；它可能早已随旧版本公开过，旧历史不能反过来拦住今后的发布。
# tests/test_agents_pointers.py 只守 AGENTS.md 与 docs/agents/ 的指引关系，这两处本身不外发
# （v1.4.111 实测：3 条 FileNotFoundError + 1 条断言失败；它也随 v1.4.111 公开快照发布过）。
EXPORT_ONLY = ("tests/test_agents_pointers.py",)
DOCS = ("README.md", "SECURITY.md", "LICENSE", "NOTICE.md", "docs/INSTALL.md",
        "docs/CONTRIBUTING.md")
# docs/ 下对外公开的文件只有这三份（README 与安装说明链接得到的，加许可与贡献所需）。
# 其余 docs/ 文件（流程、待办、审计报告）是内部材料，导出时一律丢弃；
# 新增对外文档必须登记在这里，没登记的文件不会出现在公开快照里。
PUBLIC_DOCS_DIR_FILES = ("docs/INSTALL.md", "docs/CONTRIBUTING.md", "docs/STABLE_CAMERA_AUTH.md",
                         "docs/agents/architecture_contract.json")
CREDENTIALS = re.compile(rb"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                         rb"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
PERSONAL_MAIL = re.compile(rb"[A-Za-z0-9._%+\-]+@(?:qq|foxmail|gmail|icloud|outlook|hotmail)\.com")
# 只允许两种仓库已使用、可辨认的完整 SHA-256 字段绕开手机号检查：pip 锁文件的
# --hash=sha256:<64位> 与质量清单的 "token": "0644:<64位>"。裸 64 位十六进制串
# 无法证明自己是哈希，不能以隐私检查漏检为代价放行。
PIP_SHA256 = re.compile(rb"--hash=sha256:[0-9a-fA-F]{64}(?![0-9a-fA-F])")
MANIFEST_SHA256 = re.compile(rb'"token"\s*:\s*"[0-7]{4}:[0-9a-fA-F]{64}(?![0-9a-fA-F])')
PHONE = re.compile(rb"(?<![0-9.,+\-])1[3-9][0-9]{9}(?![0-9.,])")
NUMERIC_CONTACT = re.compile(
    r"(?i)(?:qq|phone|mobile|personal[_ -]?id|电话|手机|旧号码|个人号码)"
    r"[\s:=\"']*([0-9]{5,12})(?![0-9])".encode())


def git_env() -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="Skyrocket maintainers", GIT_COMMITTER_NAME="Skyrocket maintainers",
               GIT_AUTHOR_EMAIL="skyrocket@users.noreply.github.com",
               GIT_COMMITTER_EMAIL="skyrocket@users.noreply.github.com")
    return env


def run(args, cwd=ROOT, binary=False):
    result = subprocess.run(args, cwd=cwd, env=git_env(), capture_output=True,
                            text=not binary, check=True)
    return result.stdout


def excluded(name: str) -> bool:
    # 历史审计只用这一个：以前公开过的 docs/ 文件留在旧提交里，不能让它们拦住今后的发布。
    return any(name == item or name.startswith(item + "/") for item in EXCLUDED)


def export_excluded(name: str) -> bool:
    """导出时丢弃的文件：内部清单、只导出时丢弃的清单，加上 docs/ 下没登记为对外的文件。"""
    return (excluded(name)
            or any(name == item or name.startswith(item + "/") for item in EXPORT_ONLY)
            or (name.startswith("docs/") and name not in PUBLIC_DOCS_DIR_FILES))


def sanitize(text: str, home: str) -> str:
    # Keep the functional GitHub namespace in URLs; remove local identity instead.
    text = text.replace(home, "/Users/example")
    text = text.replace(".private_tools", ".private_tools")
    return text


def privacy_problems(data: bytes, home: str, secrets=()) -> list[str]:
    bad = []
    if any(secret and secret in data for secret in secrets):
        bad.append("release signing secret")
    if CREDENTIALS.search(data):
        bad.append("credential")
    # The explicitly approved support mailbox is public; do not exempt other contacts.
    public_data = re.sub(
        rb"(?<![A-Za-z0-9._%+\-])" + re.escape(SUPPORT_EMAIL.encode())
        + rb"(?![A-Za-z0-9._%+@\-])", b"public-support-mailbox", data)
    if PERSONAL_MAIL.search(public_data):
        bad.append("personal contact")
    # Exempt the exact repository slug and real GitHub owner URL components,
    # not arbitrary prose containing the owner's spelling or lookalike hosts.
    owner = REPO.split("/", 1)[0].encode()
    public_data = re.sub(
        rb"https://(?:github\.com|raw\.githubusercontent\.com|api\.github\.com/repos|"
        rb"uploads\.github\.com/repos)/" + re.escape(owner) + rb"(?=/|[\s\"')]|$)",
        b"https://github.com/maintainer", public_data)
    public_data = re.sub(
        rb"(?<![A-Za-z0-9_./\-])" + re.escape(REPO.encode())
        + rb"(?![A-Za-z0-9_.\-])", b"public-repository", public_data)
    # Only these approved functional namespaces; raw credentials are checked above.
    public_data = re.sub(
        rb"(?<![A-Za-z0-9_./:\-])" + re.escape(PUBLIC_FEEDBACK_REPO)
        + rb"(?![A-Za-z0-9_./:\-])", b"public-feedback-repository", public_data)
    public_data = re.sub(
        rb"(?<![A-Za-z0-9_./:@\-])" + re.escape(PUBLIC_FEEDBACK_ORIGIN)
        + rb"(?=/|[\s\"'`<>)]|$)", b"https://feedback.invalid", public_data)
    # 只在上述两种完整字段被整段替换之后再查手机号；字段之外的文字一律照常检查。
    phone_scan = MANIFEST_SHA256.sub(b'"token": "<digest>', PIP_SHA256.sub(b"--hash=sha256:<digest>", public_data))
    if PHONE.search(phone_scan):
        bad.append("personal phone number")
    if NUMERIC_CONTACT.search(public_data):
        bad.append("personal numeric contact")
    if home.encode() in data:
        bad.append("personal home path")
    if b"." + b"workbuddy" in data:
        bad.append("internal credential directory")
    # An existing download namespace is necessary. Do not grant a blanket number exemption.
    number = owner.split(b"-", 1)[0]
    if number.isdigit() and number in public_data:
        bad.append("personal numeric identifier outside GitHub namespace")
    return bad


def object_privacy_problems(data: bytes, home: str, secrets=(), kind="blob") -> list[str]:
    """Recognize approved public identities only in actual Git identity headers."""
    original = privacy_problems(data, home, secrets)
    if kind not in ("commit", "tag"):
        return original
    header, separator, message = data.partition(b"\n\n")
    if not separator:
        return original
    owner = REPO.split("/", 1)[0].encode()
    identity = re.compile(re.escape(owner + b" <" + SUPPORT_EMAIL.encode() + b">")
                          + rb" [0-9]+ [+-][0-9]{4}")
    fields = (b"author", b"committer") if kind == "commit" else (b"tagger",)
    normalized = []
    recognized = False
    for line in header.split(b"\n"):
        key, space, value = line.partition(b" ")
        if space and key in fields and identity.fullmatch(value):
            line = (key + b" github-public-namespace <" + SUPPORT_EMAIL.encode()
                    + b"> " + value.rsplit(b"> ", 1)[1])
            recognized = True
        normalized.append(line)
    if not recognized:
        return original
    inspected = privacy_problems(b"\n".join(normalized) + separator + message, home, secrets)
    number_label = "personal numeric identifier outside GitHub namespace"
    # A declared secret, credential, contact or home-path finding in the raw
    # object must survive normalization of its otherwise public identity.
    kept = [label for label in original if label != number_label or label in inspected]
    return list(dict.fromkeys(kept + inspected))


def signing_secrets(root: Path) -> list[bytes]:
    path = root / ".private_tools" / "update_signing_key.txt"
    if not path.is_file():
        return []
    text = path.read_bytes().strip()
    values = [text]
    try:
        values.append(bytes.fromhex(text.decode("ascii")))
    except ValueError:
        import base64
        values.append(base64.b64decode(text, validate=True))
    return values


def audit_history(root: Path, home: str, secrets=()) -> None:
    objects = run(["git", "rev-list", "--objects", "--all"], root).splitlines()
    if not objects:
        raise ValueError("No reachable objects: cannot audit an empty repository")
    issues = []
    for entry in objects:
        oid, _, name = entry.partition(" ")
        if name and (excluded(name) or
                     re.search(r"\.(dmg|log|ips)$|(^|/)config\.json$", name)):
            issues.append("internal history entry: " + name)
        if name:
            issues.extend(label + ": object path " + name
                          for label in privacy_problems(name.encode(), home, secrets))
        kind = run(["git", "cat-file", "-t", oid], root).strip()
        if kind not in ("blob", "commit", "tag"):
            continue
        data = run(["git", "cat-file", "-p", oid], root, binary=True)
        for label in object_privacy_problems(data, home, secrets, kind):
            issues.append(label + ": " + (name or oid[:10]))
    if issues:
        raise ValueError("Public history audit failed:\n" + "\n".join(issues))
    print("Public history audit: %d reachable objects; no private history or detected secrets" % len(objects))


def github_api_json(path: str) -> dict:
    """读取 GitHub API JSON；只用于公开历史的只读回退，不执行写操作。"""
    request = Request("https://api.github.com/repos/%s/%s" % (REPO, path),
                      headers={"Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28",
                               "User-Agent": "skyrocket-public-audit"})
    try:
        with urlopen(request, timeout=30) as response:
            value = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code != 403:
            raise
        result = subprocess.run(["gh", "api", "repos/%s/%s" % (REPO, path)], capture_output=True, text=True,
                                check=False, shell=False)
        if result.returncode != 0:
            raise
        value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("GitHub API response must be an object: " + path)
    return value


def _github_commit_bytes(value: dict) -> bytes:
    """把 API 提交字段规范化为可交给既有身份扫描器的 commit 形状。"""
    def identity(key: str) -> str:
        item = value.get(key) or {}
        name = str(item.get("name") or "")
        email = str(item.get("email") or "")
        date = str(item.get("date") or "")
        try:
            stamp = int(datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError, OverflowError):
            stamp = 0
        return "%s <%s> %d +0000" % (name, email, stamp)

    lines = ["tree " + str((value.get("tree") or {}).get("sha") or ""),
             "author " + identity("author"), "committer " + identity("committer")]
    lines += ["parent " + str(item.get("sha")) for item in value.get("parents", [])]
    return ("\n".join(lines) + "\n\n" + str(value.get("message") or "")).encode("utf-8")


def audit_public_history_api(tip: str, home: str, secrets=()) -> bool:
    """沿公开分支父链读取 commit/tree/blob，保留完整历史审计语义。"""
    commits: list[str] = []
    seen: set[str] = set()
    current = tip
    issues: list[str] = []
    while current:
        if current in seen:
            raise ValueError("Public history API parent cycle: " + current)
        seen.add(current)
        value = github_api_json("git/commits/" + current)
        commits.append(current)
        raw_commit = _github_commit_bytes(value)
        issues.extend(object_privacy_problems(raw_commit, home, secrets, "commit"))
        tree_sha = str((value.get("tree") or {}).get("sha") or "")
        tree = github_api_json("git/trees/" + tree_sha + "?recursive=1")
        if tree.get("truncated"):
            raise ValueError("Public history API tree is truncated: " + tree_sha)
        entries = tree.get("tree")
        if not isinstance(entries, list):
            raise ValueError("Public history API tree is invalid: " + tree_sha)
        for entry in entries:
            name = str(entry.get("path") or "")
            if name and (excluded(name) or re.search(r"\.(dmg|log|ips)$|(^|/)config\.json$", name)):
                issues.append("internal history entry: " + name)
            if name:
                issues.extend(label + ": object path " + name
                              for label in privacy_problems(name.encode(), home, secrets))
            if entry.get("type") != "blob" or not entry.get("sha"):
                continue
            blob = github_api_json("git/blobs/" + str(entry["sha"]))
            if blob.get("encoding") != "base64":
                raise ValueError("Public history API blob encoding is not base64: " + name)
            try:
                content = blob.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("missing blob content")
                encoded = "".join(content.split())
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError) as exc:
                raise ValueError("Public history API blob is invalid: " + name) from exc
            issues.extend(object_privacy_problems(data, home, secrets, "blob"))
        parents = value.get("parents") or []
        current = str(parents[0].get("sha") or "") if parents else ""
    if issues:
        raise ValueError("Public history audit failed:\n" + "\n".join(issues))
    print("Public history API audit: %d reachable commits; trees and blobs scanned" % len(commits))
    return True
def audit_public_history(root: Path = ROOT, url: str | None = None) -> bool:
    """Fetch/audit only; fall back to API history when Git Smart HTTP is unavailable."""
    url = url or "https://github.com/%s.git" % REPO
    base = root / "build"
    base.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="public_history_", dir=base) as directory:
            checkout = Path(directory)
            run(["git", "init", "-q", "-b", PUBLIC_BRANCH], checkout)
            refs = run(["git", "ls-remote", "--heads", url, "refs/heads/" + PUBLIC_BRANCH], checkout)
            if not refs.strip():
                print("Public history not present: no previous public-source branch; not a future export audit pass")
                return False
            run(["git", "fetch", "-q", "--no-tags", url, "refs/heads/" + PUBLIC_BRANCH], checkout)
            run(["git", "update-ref", "refs/heads/" + PUBLIC_BRANCH, "FETCH_HEAD"], checkout)
            audit_history(checkout, str(Path.home()), signing_secrets(root))
        print("Existing public-source history passed read-only preflight; no remote writes")
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        ref = github_api_json("git/ref/heads/" + PUBLIC_BRANCH)
        tip = str((ref.get("object") or {}).get("sha") or "")
        if not tip:
            raise ValueError("Git history unavailable and GitHub API ref has no commit SHA") from exc
        print("Git Smart HTTP unavailable; using read-only GitHub API history audit")
        audit_public_history_api(tip, str(Path.home()), signing_secrets(root))
        print("Existing public-source history passed API read-only preflight; no remote writes")
        return True



def export_source(out: Path, root: Path = ROOT) -> None:
    # Production code must be committed; public documents are copied from the
    # stable versioned renderer and validated before export.
    dirty = run(["git", "diff", "HEAD", "--name-only"], root).splitlines()
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"], root).splitlines()
    # Untracked research/tests in a shared checkout are not application build inputs.
    product_untracked = [name for name in untracked
                         if ("/" not in name and name.endswith((".py", ".spec")))
                         or name.startswith(("updater/", "installer/", "fonts/"))]
    unsafe = [name for name in dirty + product_untracked if name not in DOCS and not export_excluded(name)]
    if unsafe:
        raise ValueError("Commit release inputs before exporting: " + ", ".join(unsafe))
    raw = run(["git", "archive", "--format=tar", "HEAD"], root, binary=True)
    out.mkdir(parents=True, exist_ok=False)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        members = [member for member in archive.getmembers() if not export_excluded(member.name)]
        archive.extractall(out, members=members, filter="data")
    for name in DOCS:
        destination = out / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, destination)
    home = str(Path.home())
    for path in out.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeError:
            continue
        cleaned = sanitize(text, home)
        if cleaned != text:
            path.write_text(cleaned, encoding="utf-8")
    bad = problems(out, APP_VERSION)
    if bad:
        raise ValueError("Invalid public documents: " + ", ".join(bad))
    run(["git", "init", "-q", "-b", PUBLIC_BRANCH], out)
    run(["git", "add", "-A"], out)
    run(["git", "commit", "-qm", "Corresponding source v" + APP_VERSION], out)
    audit_history(out, home, signing_secrets(root))


# 快照回归里必须洗掉的环境：探针短路、关覆盖率、乱序这些开关会让“没跑”冒充“跑过”；
# GIT_* 来自提交钩子，指向被提交的那棵树，继承进来会让子进程里的 git 操作落到真仓库上。
SNAPSHOT_SCRUBBED_ENV = ("SF_SKIP_COVERAGE", "SF_RANDOM_ORDER", "SF_GUARD_PROBE",
                         "SF_LOCK_PROBE", "SF_LOCK_PROBE_DIR")


def _atomic_bytes(path: Path, value: bytes) -> None:
    """Durably replace an evidence file without exposing a partial record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".snapshot-evidence-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _atomic_json(path: Path, value: dict) -> None:
    _atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _snapshot_export_policy_token() -> str:
    """Fingerprint the export rules that decide what the regression actually ran."""
    payload = {"excluded": EXCLUDED, "export_only": EXPORT_ONLY, "docs": DOCS,
               "public_docs_dir_files": PUBLIC_DOCS_DIR_FILES}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _snapshot_environment() -> tuple[dict, dict]:
    """Build the child environment and a non-sensitive receipt contract."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") and key not in SNAPSHOT_SCRUBBED_ENV}
    required = {"SF_PUBLIC_REGRESSION": "1", "QT_QPA_PLATFORM": "offscreen"}
    env.update(required)
    contract = {"required": required, "scrubbed": list(SNAPSHOT_SCRUBBED_ENV),
                "git_prefix_excluded": True,
                # Do not copy arbitrary parent values into durable release evidence.
                "forwarded": {}}
    return env, contract


def regress_snapshot(root: Path = ROOT, command=None, work: Path | None = None, *,
                     anchor_path: Path | None = None, evidence_out: Path | None = None) -> int:
    """Run regression in an exported public snapshot, optionally producing bound evidence.

    The legacy invocation returns only the command exit code.  Receipt mode requires
    both anchor and output paths, so a partial identity can never look reusable.
    """
    if (anchor_path is None) != (evidence_out is None):
        raise ValueError("snapshot receipt requires both anchor_path and evidence_out")
    receipt_mode = anchor_path is not None
    anchor = None
    if receipt_mode:
        assert anchor_path is not None
        import importlib
        release_anchor = importlib.import_module("tools.release_anchor")
        anchor = release_anchor.load_anchor(Path(anchor_path), root=root)
    base = work if work is not None else root / "build"
    base.mkdir(parents=True, exist_ok=True)
    argv = list(command) if command is not None else ["./run_tests.sh"]
    started_at = datetime.now(timezone.utc).isoformat()
    code = 1
    out: Path | None = None
    snapshot_tree_token = None
    error_type = None
    failure: Exception | None = None
    captured_stdout, captured_stderr = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(captured_stdout), contextlib.redirect_stderr(captured_stderr):
            out = Path(tempfile.mkdtemp(prefix="public_regress_v%s_" % APP_VERSION, dir=base)) / "source"
            export_source(out, root)
            # The interpreter environment is deliberately untracked in the snapshot.
            if (root / ".venv").exists():
                (out / ".venv").symlink_to((root / ".venv").resolve())
            snapshot_tree_token = run(["git", "rev-parse", "HEAD"], out).strip()
            env, _ = _snapshot_environment()
            print("Public snapshot regression in " + str(out))
            result = subprocess.run(argv, cwd=out, env=env, capture_output=True, text=True, check=False)
            captured_stdout.write(result.stdout)
            captured_stderr.write(result.stderr)
            code = result.returncode
            print("Public snapshot regression exit code: %d" % code)
    except Exception as exc:
        failure = exc
        error_type = type(exc).__name__
        if isinstance(exc, subprocess.TimeoutExpired):
            code = 124
            if exc.stdout:
                captured_stdout.write(exc.stdout.decode() if isinstance(exc.stdout, bytes) else exc.stdout)
            if exc.stderr:
                captured_stderr.write(exc.stderr.decode() if isinstance(exc.stderr, bytes) else exc.stderr)
        else:
            code = getattr(exc, "returncode", 1)
            if not isinstance(code, int):
                code = 1
    ended_at = datetime.now(timezone.utc).isoformat()
    if receipt_mode:
        assert anchor is not None and evidence_out is not None
        log_path = Path(evidence_out).with_suffix(".log")
        log_text = ("[stdout]\n" + captured_stdout.getvalue() + "\n[stderr]\n"
                    + captured_stderr.getvalue())
        _atomic_bytes(log_path, log_text.encode("utf-8", "replace"))
        _, environment = _snapshot_environment()
        receipt = {
            "schema_version": 1,
            "status": "passed" if code == 0 and error_type is None else "failed",
            "anchor_id": anchor["anchor_id"],
            "anchor_digest": release_anchor.anchor_digest(anchor),
            "source_identity": anchor["source_identity"],
            "snapshot_tree_token": snapshot_tree_token,
            "snapshot_path": str(out.resolve()) if out is not None else None,
            "export_policy_token": _snapshot_export_policy_token(),
            "argv": argv,
            "environment": environment,
            "log_path": str(log_path.resolve()),
            "log_sha256": hashlib.sha256(log_text.encode("utf-8", "replace")).hexdigest(),
            "started_at": started_at,
            "ended_at": ended_at,
            "exit_code": code,
            "inflight": False,
        }
        if error_type is not None:
            receipt["error_type"] = error_type
        _atomic_json(Path(evidence_out), receipt)
    sys.stdout.write(captured_stdout.getvalue())
    sys.stderr.write(captured_stderr.getvalue())
    if failure is not None:
        raise failure
    return code


def push_source(out: Path) -> str:
    url = "https://github.com/%s.git" % REPO
    refs = run(["git", "ls-remote", url, "refs/heads/" + PUBLIC_BRANCH], out)
    needs_push = True
    if refs.strip():
        run(["git", "fetch", "-q", url, PUBLIC_BRANCH], out)
        tree = run(["git", "rev-parse", "HEAD^{tree}"], out).strip()
        public_tree = run(["git", "rev-parse", "FETCH_HEAD^{tree}"], out).strip()
        if tree == public_tree:
            # Retrying an already published source snapshot must not create a new
            # commit with identical content: its ZIP would have different archive
            # metadata, while the same-name release asset is intentionally immutable.
            run(["git", "update-ref", "HEAD", "FETCH_HEAD"], out)
            needs_push = False
            print("Public source tree already published; reusing existing commit")
        else:
            # Attach only to the already public branch, never to the private development commit.
            commit = run(["git", "commit-tree", tree, "-p", "FETCH_HEAD", "-m",
                          "Corresponding source v" + APP_VERSION], out).strip()
            run(["git", "update-ref", "refs/heads/" + PUBLIC_BRANCH, commit], out)
    audit_history(out, str(Path.home()), signing_secrets(ROOT))
    if needs_push:
        run(["git", "push", "-q", url, "HEAD:refs/heads/" + PUBLIC_BRANCH], out)
    return run(["git", "rev-parse", "HEAD"], out).strip()


def upload_asset(path: Path) -> None:
    # Never overwrite immutable same-name assets. A retry must verify identical content.
    assets = json.loads(run(["gh", "api", "repos/%s/releases/tags/%s" % (REPO, TAG)]))["assets"]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for asset in assets:
        if asset["name"] == path.name:
            if asset.get("digest") != "sha256:" + digest:
                raise ValueError("Existing immutable asset differs: " + path.name)
            print("Already published identical asset: " + path.name)
            return
    run(["gh", "release", "upload", TAG, str(path), "--repo", REPO])


def publish_documents(source: Path) -> None:
    # Clone the latest manifest branch, changing only documents so OTA pointers remain untouched.
    with tempfile.TemporaryDirectory(prefix="sfpublic_docs_") as directory:
        checkout = Path(directory) / "release"
        run(["git", "clone", "-q", "--depth=1", "--branch", "main",
             "https://github.com/%s.git" % REPO, str(checkout)])
        for name in DOCS + ("fonts/OFL-D-DIN.txt",):
            path = checkout / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, path)
        run(["git", "add", "--", *DOCS, "fonts/OFL-D-DIN.txt"], checkout)
        if run(["git", "diff", "--cached", "--name-only"], checkout).strip():
            run(["git", "commit", "-qm", "Public documentation v" + APP_VERSION], checkout)
            run(["git", "push", "-q", "origin", "HEAD:refs/heads/main"], checkout)


def copy_public_assets(output: Path, assets: tuple[Path, ...]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for asset in assets:
        destination = output / asset.name
        shutil.copyfile(asset, destination)


def self_test() -> int:
    home = "/Users/" + "private-owner"
    token = b"ghp_" + b"a" * 30
    cases = ((home.encode(), True), (token, True), (b"person@" + b"qq.com", True),
             (b"138" + b"00138000", True), (b"QQ: " + b"927" + b"45163", True),
             (b"old owner " + REPO.split("/", 1)[0].encode(), True),
             (SUPPORT_EMAIL.encode(), False),
             (("https://github.com/" + REPO).encode(), False),
             (b"run 387" + b"04366170", False),
             (b"safe example", False), (REPO.encode(), False))
    if any(bool(privacy_problems(data, home)) != want for data, want in cases):
        return 1
    if sanitize(home + "/project .private_tools", home) != "/Users/example/project .private_tools":
        return 1
    with tempfile.TemporaryDirectory(prefix="sfpub_self_") as directory:
        root = Path(directory)
        run(["git", "init", "-q"], root)
        path = root / "file.txt"
        path.write_bytes(b"safe")
        run(["git", "add", "."], root)
        run(["git", "commit", "-qm", "clean"], root)
        audit_history(root, home)
        path.write_bytes(token)
        run(["git", "add", "."], root)
        run(["git", "commit", "-qm", "planted leak"], root)
        path.write_bytes(b"safe again")
        run(["git", "add", "."], root)
        run(["git", "commit", "-qm", "removed from current tree"], root)
        try:
            audit_history(root, home)
        except ValueError:
            print("public_release: secret in old reachable history correctly rejected")
            return 0
    return 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--source-only", action="store_true")
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--audit-public-history", action="store_true")
    parser.add_argument("--regress-snapshot", action="store_true")
    parser.add_argument("--snapshot-anchor", type=Path,
                        help="release anchor that binds a snapshot-regression receipt")
    parser.add_argument("--evidence-out", type=Path,
                        help="write snapshot-regression receipt to this path")
    parser.add_argument("--assets-output", type=Path,
                        help="复制本轮四项公开发行资产到指定目录，供后续发布闸门读回")
    args = parser.parse_args(argv)
    if args.regress_snapshot:
        if args.self_test or args.publish or args.source_only or args.audit or args.audit_public_history:
            parser.error("--regress-snapshot cannot be combined with another action")
        if (args.snapshot_anchor is None) != (args.evidence_out is None):
            parser.error("--snapshot-anchor and --evidence-out must be supplied together")
        if args.snapshot_anchor is None:
            return regress_snapshot()
        return regress_snapshot(anchor_path=args.snapshot_anchor, evidence_out=args.evidence_out)
    if args.snapshot_anchor or args.evidence_out:
        parser.error("--snapshot-anchor and --evidence-out require --regress-snapshot")
    if args.audit_public_history:
        if args.self_test or args.publish or args.source_only or args.audit:
            parser.error("--audit-public-history cannot be combined with another action")
        audit_public_history()
        return 0
    if args.self_test:
        return self_test()
    if args.audit:
        audit_history(args.audit, str(Path.home()), signing_secrets(ROOT))
        return 0
    base = ROOT / "build"
    base.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="public_v%s_" % APP_VERSION, dir=base)) / "source"
    export_source(out)
    if args.publish:
        commit = push_source(out)
        print("Public source commit: " + commit)
        if not args.source_only:
            archive = out.parent / ("Skyrocket-%s-source.zip" % APP_VERSION)
            run(["git", "archive", "--format=zip", "--prefix=Skyrocket-source/",
                 "-o", str(archive), "HEAD"], out)
            upload_asset(archive)
            dmg = ROOT / "build" / ("Skyrocket-V%s.dmg" % APP_VERSION)
            upload_asset(dmg)
            application = ROOT / "build/update_assets" / ("V" + APP_VERSION) / (
                "Skyrocket-%s-macos.zip" % APP_VERSION)
            sums = out.parent / ("Skyrocket-%s-SHA256SUMS.txt" % APP_VERSION)
            sums.write_text("".join("%s  %s\n" % (hashlib.sha256(path.read_bytes()).hexdigest(), path.name)
                                    for path in (dmg, application, archive)), encoding="ascii")
            upload_asset(sums)
            if args.assets_output:
                copy_public_assets(args.assets_output, (dmg, application, archive, sums))
            publish_documents(out)
            import release_state
            receipt = {"version": APP_VERSION, "public_commit": commit,
                       "source": release_state.source_snapshot(ROOT),
                       "source_zip": release_state.reference(archive),
                       "checksums": release_state.reference(sums),
                       "recorded_at": quality_evidence.now()}
            quality_evidence.atomic_json(base / ("publication-v%s.json" % APP_VERSION), receipt)
    print("Audited public source: " + str(out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print("Public release failed: %s" % exc, file=sys.stderr)
        sys.exit(1)
