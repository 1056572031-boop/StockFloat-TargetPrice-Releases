"""Read-only final release closeout checks."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import release_identity


class CloseoutError(ValueError):
    """A required final closeout fact is missing or inconsistent."""


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloseoutError("cannot read %s: %s" % (path, exc)) from exc
    if not isinstance(value, dict):
        raise CloseoutError("%s is not a JSON object" % path)
    return value


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _required_file(root: Path, path: Path, label: str) -> Path:
    path = path if path.is_absolute() else root / path
    if not path.is_file():
        raise CloseoutError("missing %s: %s" % (label, path))
    return path


ARCHIVE_REQUIRED_FILES = (
    "quality-v{version}.json",
    "quality-v{version}.manifest.json",
    "quality-v{version}-complete.json",
    "quality-v{version}-complete.manifest.json",
    "post_release.json",
    "publish.log",
    "online-manifest.json",
)


def _safe_archive_index_path(root: Path) -> Path:
    relative = PurePosixPath("outputs/release-candidates/archive-index.json")
    path = root / relative
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise CloseoutError("unsafe archive index path: %s" % relative)
    if not path.is_file():
        raise CloseoutError("missing archive index: %s" % path)
    return path


def _archive_relative_path(root: Path, relative: str) -> Path:
    candidate = PurePosixPath(relative)
    if (candidate.is_absolute() or candidate.as_posix() != relative
            or ".." in candidate.parts or "." in candidate.parts):
        raise CloseoutError("unsafe archived evidence path: %s" % relative)
    path = root / relative
    current = root
    for part in candidate.parts:
        current /= part
        if current.is_symlink():
            raise CloseoutError("unsafe archived evidence path: %s" % relative)
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise CloseoutError("unsafe archived evidence path: %s" % relative) from exc
    if path.is_symlink() or not path.is_file():
        raise CloseoutError("unsafe archived evidence path: %s" % relative)
    return path


def _archive(root: Path, version: str, label: str | None = None) -> dict[str, Any]:
    index_path = _safe_archive_index_path(root)
    index = _json(index_path)
    try:
        folder_name = release_identity.archive_folder_name(version, label)
    except ValueError as exc:
        raise CloseoutError(str(exc)) from exc
    folder = "outputs/release-candidates/%s/" % folder_name
    entries = [entry for entry in index.get("files", [])
               if isinstance(entry, dict) and isinstance(entry.get("to"), str)
               and entry["to"].startswith(folder)]
    if not entries:
        raise CloseoutError("archive index has no entries for %s" % folder_name)
    actual_paths = [entry["to"] for entry in entries]
    if len(actual_paths) != len(set(actual_paths)):
        raise CloseoutError("duplicate archive evidence entries for %s" % folder_name)
    expected = {folder + template.format(version=version) for template in ARCHIVE_REQUIRED_FILES}
    receipt_path = folder + "post_release.json"
    receipt = _json(_archive_relative_path(root, receipt_path))
    if receipt.get("version") != version:
        raise CloseoutError("post_release.json is for version %r, not %s"
                            % (receipt.get("version"), version))
    followup = (receipt.get("followup_log") or {}).get("path")
    if followup:
        candidate = PurePosixPath(followup)
        if (candidate.is_absolute() or candidate.as_posix() != followup or len(candidate.parts) != 1
                or followup in ARCHIVE_REQUIRED_FILES):
            raise CloseoutError("unsafe followup log path in post_release.json")
        declared_sha = (receipt.get("followup_log") or {}).get("sha256")
        if not isinstance(declared_sha, str) or len(declared_sha) != 64:
            raise CloseoutError("post_release.json carries no valid followup_log.sha256")
        followup_relative = folder + followup
        followup_file = _archive_relative_path(root, followup_relative)
        if _sha256(followup_file) != declared_sha:
            raise CloseoutError("followup log hash mismatch")
        expected.add(followup_relative)
    actual = set(actual_paths)
    if actual != expected:
        raise CloseoutError("missing required archive evidence for %s" % folder_name)
    for entry in entries:
        path = _archive_relative_path(root, entry["to"])
        actual_hash = _sha256(path)
        if actual_hash != entry.get("sha256"):
            raise CloseoutError("hash mismatch: %s" % entry["to"])
    receipt = _json(_archive_relative_path(root, folder + "post_release.json"))
    if receipt.get("archive_label") != label:
        raise CloseoutError("archive label %r does not match %r" % (receipt.get("archive_label"), label))
    return {"index": str(index_path), "files": sorted(actual)}


def _git_remote_tip(root: Path, branch: str, remote: str) -> str:
    result = subprocess.run(["git", "ls-remote", remote, "refs/heads/" + branch],
                            cwd=str(root), capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise CloseoutError("remote tip lookup failed: %s" % result.stderr.strip())
    line = next((line for line in result.stdout.splitlines() if line.strip()), "")
    if not line:
        raise CloseoutError("remote branch is missing: %s/%s" % (remote, branch))
    return line.split()[0]


def check(root: Path, version: str, *, state: Path | None = None, quality: Path | None = None,
          readback: Path | None = None, click: Path | None = None, branch: str | None = None,
          remote: str = "origin", label: str | None = None) -> dict[str, Any]:
    root = root.resolve()
    state_data = _json(_required_file(root, state or root / "build/release-state.json", "release state"))
    if state_data.get("version") != version or state_data.get("stage") != "complete":
        raise CloseoutError("release state is not complete for v%s" % version)
    quality_data = _json(_required_file(root, quality or root / ("quality-v%s-complete.json" % version), "complete quality record"))
    if (quality_data.get("release_qualification") or {}).get("stage") != "complete":
        raise CloseoutError("quality record is not complete for v%s" % version)
    readback_data = _json(_required_file(root, readback or root / "build/release-frozen-readback.json", "frozen readback"))
    if readback_data.get("verified") is not True or readback_data.get("validation_mode") != "frozen_published":
        raise CloseoutError("frozen readback is not verified")
    checks = readback_data.get("checks", {})
    if not isinstance(checks, dict) or any(item.get("status") != "passed" for item in checks.values()):
        raise CloseoutError("frozen readback has failed checks")
    click_data = _json(_required_file(root, click or root / "build/click-final/result.json", "click walkthrough"))
    results = click_data.get("results", [])
    if not results or any(item.get("status") != "pass" for item in results):
        raise CloseoutError("click walkthrough is not fully passed")
    result = {"version": version, "release_state": "complete", "quality": "complete",
              "frozen_readback": "verified", "click_walkthrough": "passed",
              "archive": _archive(root, version, label)}
    if branch:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True,
                              text=True, check=True).stdout.strip()
        tip = _git_remote_tip(root, branch, remote)
        if head != tip:
            raise CloseoutError("remote tip %s does not match HEAD %s" % (tip[:12], head[:12]))
        result["remote_tip"] = tip
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--version", required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--quality", type=Path)
    parser.add_argument("--readback", type=Path)
    parser.add_argument("--click", type=Path)
    parser.add_argument("--branch")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--label")
    args = parser.parse_args(argv)
    try:
        result = check(args.root, args.version, state=args.state, quality=args.quality,
                       readback=args.readback, click=args.click, branch=args.branch, remote=args.remote,
                       label=args.label)
    except CloseoutError as exc:
        print("refused: %s" % exc)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
