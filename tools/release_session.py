#!/usr/bin/env python3
"""一次发布会话的源码、工作区和候选产物身份。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from . import quality_evidence as evidence
    from . import release_anchor
except ImportError:  # direct script/module execution from tools/
    import importlib
    evidence = importlib.import_module("tools.quality_evidence")
    release_anchor = importlib.import_module("tools.release_anchor")

SCHEMA_VERSION = 1
SESSION_PREFIX = "REL-"


def _session_id() -> str:
    return SESSION_PREFIX + uuid.uuid4().hex[:12]


def _relative_artifact(path: Path, root: Path) -> tuple[Path, str]:
    root = root.resolve()
    supplied = Path(path)
    if any(part == ".." for part in supplied.parts):
        raise ValueError("候选产物路径不得越过发布树")
    resolved = supplied.resolve() if supplied.is_absolute() else (root / supplied).resolve()
    candidate = supplied if supplied.is_absolute() else root / supplied
    if candidate.is_symlink():
        raise ValueError("候选产物缺失或顶层是软链接: " + candidate.name)
    try:
        relative_path = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("候选产物路径不得越过发布树") from exc
    if not resolved.exists() or resolved.is_symlink():
        raise ValueError("候选产物缺失或顶层是软链接: " + relative_path.as_posix())
    return resolved, relative_path.as_posix()


def _artifact_from_session(item: dict[str, Any], root: Path) -> Path:
    relative = item.get("path")
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("会话产物路径必须是相对路径")
    resolved, _ = _relative_artifact(Path(relative), root)
    return resolved


def _session_path(root: Path, path: Path) -> Path:
    root = Path(root)
    path = Path(path)
    if not path.is_absolute():
        path = root / path
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError("发布会话路径必须绑定在 release root 内") from exc
    return path


def create_session(root: Path, path: Path, version: str) -> dict[str, Any]:
    root = Path(root).resolve()
    path = _session_path(root, path)
    if path.exists():
        raise ValueError("不覆盖已有发布会话：请使用新的会话路径")
    source = evidence.source_snapshot(root)
    session = {
        "schema_version": SCHEMA_VERSION,
        "session_id": _session_id(),
        "version": version,
        "created_at": evidence.now(),
        "source": source,
        "workspace_token": evidence.workspace_token(root),
        "artifacts": {},
        "evidence": {},
        "recovery": {"stage": "source_open"},
    }
    release_anchor.write_atomic(path, session)
    return session


def load_session(root: Path, path: Path) -> dict[str, Any]:
    root = Path(root).resolve()
    path = _session_path(root, path)
    try:
        session = release_anchor.read_json(path, root=root, label="release session")
    except ValueError as exc:
        raise ValueError(f"invalid release session: {path}") from exc
    if session.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("发布会话结构无效")
    if (not isinstance(session.get("session_id"), str)
            or not re.fullmatch(r"REL-[0-9a-f]{12}", session["session_id"])):
        raise ValueError("发布会话身份无效")
    if not isinstance(session.get("artifacts"), dict):
        raise ValueError("发布会话产物索引无效")
    return session


def validate_session(root: Path, session: dict[str, Any], *, version: str | None = None) -> dict[str, Any]:
    if session.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("发布会话结构无效")
    if version is not None and session.get("version") != version:
        raise ValueError("发布会话版本不匹配")
    if session.get("source") != evidence.source_snapshot(root):
        raise ValueError("发布会话已失效：源码或文档已变化")
    if session.get("workspace_token") != evidence.workspace_token(root):
        raise ValueError("发布会话已失效：工作区已变化")
    artifacts = session.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("发布会话产物索引无效")
    for role, item in artifacts.items():
        if not isinstance(role, str) or not isinstance(item, dict):
            raise ValueError("发布会话产物索引无效")
        path = _artifact_from_session(item, root)
        token = {key: item[key] for key in ("sha256", "entries", "kind", "content_sha256") if key in item}
        if evidence.artifact_token(path) != token:
            raise ValueError("发布会话产物已绑定文件发生变化: " + role)
    return session


def bind_artifact(session: dict[str, Any], role: str, path: Path, root: Path) -> dict[str, Any]:
    if not isinstance(role, str) or not role.strip():
        raise ValueError("候选产物角色无效")
    artifacts = session.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("发布会话产物索引无效")
    if role in artifacts:
        raise ValueError("发布会话产物角色已绑定: " + role)
    resolved, relative = _relative_artifact(path, root)
    value = {"path": relative, **evidence.artifact_token(resolved)}
    bound = copy.deepcopy(session)
    bound["artifacts"][role] = value
    return bound


def session_fingerprint(session: dict[str, Any]) -> str:
    identity = {
        key: session.get(key)
        for key in ("schema_version", "session_id", "version", "created_at", "source", "workspace_token", "artifacts")
    }
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def recovery_hint(root: Path, state_path: Path, stage: str) -> str:
    return ("发布会话处于 %s；请先核验冻结身份：%s tools/release_state.py validate "
            "--root %s --state %s --stage %s" % (
                stage, root / ".venv/bin/python3", root.resolve(), state_path.resolve(), stage))


def helper_process_snapshot(pid: int) -> dict[str, str] | None:
    if type(pid) is not int or pid <= 0:
        return None
    try:
        started = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            check=False, capture_output=True, text=True, timeout=2,
        )
        command = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False, capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    started_at, command_text = started.stdout.strip(), command.stdout.strip()
    if started.returncode != 0 or command.returncode != 0 or not started_at or not command_text:
        return None
    return {"started_at": started_at, "command": command_text}


def stop_owned_helper(pid: int, started_at: str, root: Path, state_path: Path) -> bool:
    snapshot = helper_process_snapshot(pid)
    if snapshot is None or snapshot["started_at"] != started_at:
        return False
    if "release_session.py hold-lock" not in snapshot["command"]:
        return False
    if str(Path(root).resolve()) not in snapshot["command"] or str(Path(state_path).resolve()) not in snapshot["command"]:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    return True


def hold_lock(root: Path, state_path: Path) -> int:
    """Hold the anchor session lock until the caller terminates this process."""
    import release_state
    state = release_state.validate(root, state_path)
    anchor_id = state.get("anchor_id")
    if not isinstance(anchor_id, str):
        raise ValueError("历史发布状态不能取得 session lock")
    with release_anchor.acquire_session_lock(root, anchor_id):
        signal.pause()
    return 0


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    lock = sub.add_parser("hold-lock")
    lock.add_argument("--root", type=Path, required=True)
    lock.add_argument("--state", type=Path, required=True)
    stop = sub.add_parser("stop-helper")
    stop.add_argument("--pid", type=int, required=True)
    stop.add_argument("--started-at", required=True)
    stop.add_argument("--root", type=Path, required=True)
    stop.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "hold-lock":
        return hold_lock(args.root.resolve(), args.state)
    if args.command == "stop-helper":
        return 0 if stop_owned_helper(args.pid, args.started_at, args.root.resolve(), args.state.resolve()) else 1
    raise ValueError("unknown release session command")


if __name__ == "__main__":
    raise SystemExit(main())
