#!/usr/bin/env python3
"""发布阶段索引与总报告；复用正式质量政策，不替代真实场景取证。"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __package__:
    from . import gate_stamp
    from . import public_docs_check
    from . import quality_evidence as evidence
    from . import release_anchor
else:
    sys.path.insert(0, str(ROOT))
    import importlib
    gate_stamp = importlib.import_module("tools.gate_stamp")
    public_docs_check = importlib.import_module("tools.public_docs_check")
    evidence = importlib.import_module("tools.quality_evidence")
    release_anchor = importlib.import_module("tools.release_anchor")

STAGES = ("source_open", "source_qualified", "candidate_ready",
          "released_pending_acceptance", "complete")
DOCS = ("README.md", "docs/INSTALL.md", "release_notes.txt", "SECURITY.md", "NOTICE.md", "LICENSE")


def source_snapshot(root: Path) -> dict[str, Any]:
    info = gate_stamp.current_info(str(root))
    return {"head": info["head"], "gate_fingerprint": info["fingerprint"],
            "gate_input_count": info["files"], "workspace_token": evidence.workspace_token(root),
            "docs": {name: evidence.sha256_file(root / name) for name in DOCS}}


def _bound_path(root: Path, path: Path, label: str) -> Path:
    root_real = Path(root).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root_real / candidate
    candidate_real = candidate.resolve(strict=False)
    try:
        candidate_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"{label} 不得位于发布树外") from exc
    return candidate_real


def reference(path: Path, root: Path | None = None) -> dict[str, Any]:
    if root is not None:
        path = _bound_path(root, path, "发布证据")
        relative = path.relative_to(Path(root).resolve())
        path, _ = release_anchor._relative_artifact(Path(root).resolve(), relative)
    return {"path": str(path.resolve()), **evidence.artifact_token(path)}


def init_state(root: Path, path: Path, version: str, anchor_path: Path | None = None,
               baseline: str | None = None) -> dict[str, Any]:
    path = _bound_path(root, Path(path), "发布状态")
    with _state_lock(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            raise ValueError("不覆盖已有发布状态；先保留旧记录，再用新 --state 路径开始本轮")
        if anchor_path is None:
            anchor_path = path.with_name("release-anchor.json")
        else:
            anchor_path = Path(anchor_path)
            if not anchor_path.is_absolute():
                anchor_path = path.parent / anchor_path
        anchor_path = _bound_path(root, anchor_path, "发布锚点")
        if anchor_path.exists():
            anchor = release_anchor.load_anchor(anchor_path, root=path.parent)
            if anchor["version"] != version:
                raise ValueError("发布锚点与发布会话身份不一致")
            if baseline is not None and anchor["baseline"] != baseline:
                raise ValueError("发布锚点基线与本轮基线不一致")
        else:
            anchor = release_anchor.create_anchor(root, anchor_path, version, baseline)
        if anchor["source_identity"] != release_anchor.source_identity(root, version):
            raise ValueError("发布锚点源码身份已变化")
        state = {"schema_version": 1, "version": version, "stage": "source_open",
                 "updated_at": evidence.now(), "source": source_snapshot(root),
                 "anchor_id": anchor["anchor_id"],
                 "anchor_path": str(anchor_path), "anchor_digest": release_anchor.anchor_digest(anchor),
                 "generation": 0, "artifacts": {}, "history": [], "observations": {}}
        try:
            release_anchor._create_no_replace(path, state)
        except FileExistsError as exc:
            raise ValueError("不覆盖已有发布状态；并发初始化已由另一调用完成") from exc
        return state


def _load_state(path: Path, expected_stage: str | None = None, *, active: bool = False) -> dict[str, Any]:
    state = release_anchor.read_json(Path(path), label="release state")
    if state.get("schema_version") != 1 or state.get("stage") not in STAGES:
        raise ValueError("发布状态结构无效")
    if expected_stage and state["stage"] != expected_stage:
        raise ValueError(f"发布状态不是 {expected_stage}: {state['stage']}")
    if active and not isinstance(state.get("anchor_id"), str):
        raise ValueError("历史发布状态只能用于 historical/report，不能作为活动状态推进")
    return state


def _validate_bound_files(state: dict[str, Any], root: Path | None = None) -> None:
    for group in ("artifacts", "observations"):
        for item in state[group].values():
            # Candidate artifacts belong to the release tree; evidence may be external.
            if reference(Path(item["path"]), root if group == "artifacts" else None) != item:
                raise ValueError("已绑定文件发生变化: " + item["path"])


def _load_anchor_for_state(state: dict[str, Any], state_path: Path, root: Path) -> dict[str, Any]:
    anchor_path = state.get("anchor_path")
    if not isinstance(anchor_path, str) or not anchor_path:
        raise ValueError("活动发布状态缺少 anchor")
    anchor = Path(anchor_path)
    if not anchor.is_absolute():
        anchor = Path(state_path).parent / anchor
    loaded = release_anchor.load_anchor(anchor, root=root)
    if (state.get("anchor_id") != loaded["anchor_id"]
            or state.get("anchor_digest") != release_anchor.anchor_digest(loaded)):
        raise ValueError("发布状态与发布锚点身份不一致")
    return loaded


def validate(root: Path, path: Path, expected_stage: str | None = None) -> dict[str, Any]:
    path = _bound_path(root, Path(path), "发布状态")
    state = _load_state(path, expected_stage, active=True)
    anchor = _load_anchor_for_state(state, path, root)
    if type(state.get("generation")) is not int or state["generation"] < 0:
        raise ValueError("发布状态 generation 无效")
    if (not isinstance(anchor["source_identity"], dict)
            or anchor["source_identity"].get("version") != state["version"]):
        raise ValueError("发布锚点与发布状态版本/源码身份不一致")
    if state.get("source") != source_snapshot(root):
        raise ValueError("发布状态已失效：源码或文档已变化，必须重新回归并生成候选")
    if anchor["source_identity"] != release_anchor.source_identity(root, state["version"]):
        raise ValueError("发布锚点源码身份已失效")
    _validate_bound_files(state, root)
    if state.get("stage") in STAGES[2:]:
        identity = state.get("candidate_identity")
        if not isinstance(identity, dict):
            raise ValueError("candidate child is required for source_qualified candidate state")
        candidate = release_anchor.validate_candidate(root, state)
        if (type(identity.get("candidate_generation")) is not int
                or identity["candidate_generation"] != candidate["candidate_generation"]):
            raise ValueError("candidate generation 与发布状态 CAS 目标不一致")
        if state["generation"] < candidate["candidate_generation"]:
            raise ValueError("candidate generation 超过发布状态 generation")
        if identity.get("artifacts") != candidate["artifacts"]:
            raise ValueError("发布状态 candidate artifacts 与候选 child 不一致")
        expected_artifacts = {
            role: reference(Path(root) / item["path"], root)
            for role, item in candidate["artifacts"].items()
        }
        if state.get("artifacts") != expected_artifacts:
            raise ValueError("发布状态 artifacts 与候选 child 不一致")
    return state


def validate_frozen(root: Path, path: Path, expected_stage: str | None = None) -> dict[str, Any]:
    """Validate an anchor-bound candidate without rebuilding it from current HEAD."""
    path = _bound_path(root, Path(path), "发布状态")
    state = _load_state(path, expected_stage, active=True)
    if state.get("stage") not in STAGES[2:]:
        raise ValueError("冻结候选必须处于 candidate_ready 或之后")
    anchor = _load_anchor_for_state(state, path, root)
    identity = state.get("candidate_identity")
    if not isinstance(identity, dict):
        raise ValueError("冻结候选缺少 candidate identity")
    candidate = release_anchor.validate_frozen_candidate(root, state)
    source = state.get("source")
    anchored_source = anchor["source_identity"]
    if (not isinstance(source, dict) or state.get("version") != anchor["version"]
            or source.get("head") != anchored_source.get("head")
            or source.get("gate_fingerprint") != anchored_source.get("fingerprint")
            or source.get("gate_input_count") != len(anchored_source["files"])):
        raise ValueError("冻结发布状态版本或源码身份与 anchor 不一致")
    if (type(state.get("generation")) is not int or state["generation"] < 0
            or type(identity.get("candidate_generation")) is not int
            or identity["candidate_generation"] != candidate["candidate_generation"]
            or state["generation"] < candidate["candidate_generation"]
            or identity.get("artifacts") != candidate["artifacts"]):
        raise ValueError("冻结发布状态 generation 或候选冗余绑定不一致")
    if identity.get("candidate_digest") != release_anchor.candidate_digest(candidate):
        raise ValueError("冻结候选摘要不一致")
    expected_artifacts = {
        role: reference(Path(root) / item["path"], root)
        for role, item in candidate["artifacts"].items()
    }
    if state.get("artifacts") != expected_artifacts:
        raise ValueError("冻结候选产物与 state 不一致")
    if state.get("anchor_id") != anchor["anchor_id"]:
        raise ValueError("冻结候选 anchor 身份不一致")
    return state


def ota_preflight(root: Path, path: Path, manifest_path: Path, archive_path: Path) -> dict[str, Any]:
    """Check the frozen local OTA binding immediately before the external publisher."""
    state = validate_frozen(root, path, "candidate_ready")
    candidate = release_anchor.validate_frozen_candidate(root, state)
    manifest_path = Path(manifest_path)
    archive_path = Path(archive_path)
    expected = candidate["artifacts"]
    if expected["zip"]["path"] != str(archive_path.resolve().relative_to(Path(root).resolve())):
        raise ValueError("OTA ZIP 未绑定冻结候选")
    if expected["ota_manifest"]["path"] != str(manifest_path.resolve().relative_to(Path(root).resolve())):
        raise ValueError("OTA manifest 未绑定冻结候选")
    manifest = evidence.load(manifest_path)
    if manifest.get("version") != state["version"]:
        raise ValueError("OTA manifest 版本与冻结候选不一致")
    archive_sha = evidence.sha256_file(archive_path)
    archive = manifest.get("archive")
    if not isinstance(archive, dict) or archive.get("sha256") != archive_sha \
            or archive.get("size") != archive_path.stat().st_size:
        raise ValueError("OTA manifest 与冻结 ZIP 原始字节不一致")
    return {"anchor_id": state["anchor_id"], "candidate_digest": state["candidate_identity"]["candidate_digest"],
            "manifest": reference(manifest_path), "zip": reference(archive_path), "unknown_remote": True}


def validate_historical(path: Path, expected_stage: str | None = None) -> dict[str, Any]:
    """Validate frozen release bindings without requiring the current tree to match.

    Once a release is complete, later archival commits are allowed to advance HEAD.
    They must not rewrite the published source/artifact identity, but reports still
    need to detect any changed bound evidence files.
    """
    state = _load_state(path, expected_stage)
    _validate_bound_files(state)
    return state


def _state_lock(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    try:
        return release_anchor.open_lock_descriptor(lock_path)
    except OSError as exc:
        raise RuntimeError("release state lock cannot be opened safely") from exc


def _cas_transition(root: Path, path: Path, expected_stage: str,
                    expected_generation: int | None, next_stage: str | None = None,
                    update: Any | None = None, *, historical: bool = False,
                    frozen: bool = False) -> dict[str, Any]:
    if next_stage is not None:
        if next_stage not in STAGES:
            raise ValueError("发布状态阶段无效")
    with _state_lock(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = release_anchor.read_json(Path(path), label="release state")
        if expected_generation is None:
            if not historical:
                raise ValueError("历史发布状态只能用于 historical/report，不能作为活动状态推进")
            state = validate_historical(path, expected_stage)
        else:
            state = validate_frozen(root, path, expected_stage) if frozen else validate(root, path, expected_stage)
            if type(state.get("generation")) is not int or state["generation"] != expected_generation:
                raise ValueError("发布状态 generation 不匹配")
        if next_stage is not None and STAGES.index(next_stage) != STAGES.index(expected_stage) + 1:
            raise ValueError("发布状态阶段不允许跳跃")
        if update is not None:
            update(state)
        if next_stage is not None:
            state["history"].append({"from": state["stage"], "to": next_stage, "at": evidence.now()})
            state["stage"] = next_stage
        state["updated_at"] = evidence.now()
        if expected_generation is not None:
            state["generation"] = expected_generation + 1
        release_anchor.write_atomic(path, state)

        return state


def _legacy_state(path: Path, expected_stage: str) -> dict[str, Any]:
    state = validate_historical(path, expected_stage)
    if "generation" in state or any(key in state for key in ("anchor_id", "anchor_path", "anchor_digest")):
        raise ValueError("历史完成路径要求 legacy 发布状态")
    return state


def advance(root: Path, path: Path, expected_stage: str, expected_generation: int,
            next_stage: str) -> dict[str, Any]:
    if type(expected_generation) is not int or expected_generation < 0:
        raise ValueError("发布状态 generation 无效")
    if expected_stage == "source_open" and next_stage == "source_qualified":
        raise ValueError("source_open 只能由 qualify_source 完成资格迁移")
    return _cas_transition(root, path, expected_stage, expected_generation, next_stage)


def check_coverage(root: Path) -> None:
    subprocess.run([str(root / ".venv/bin/python3"), "tools/coverage_provenance.py", "check"],
                   cwd=root, env=gate_stamp.git_env(), check=True, capture_output=True, text=True)


def _public_snapshot_receipt(root: Path, state: dict[str, Any], state_path: Path,
                             receipt_path: Path | None) -> dict[str, Any]:
    """Read a completed, bound public-snapshot regression receipt fail-closed."""
    if receipt_path is None:
        raise ValueError("缺少与本轮 anchor/source identity 绑定的成功公开快照 receipt")
    receipt = release_anchor.read_json(Path(receipt_path), label="public snapshot receipt")
    anchor = _load_anchor_for_state(state, state_path, root)
    if (receipt.get("schema_version") != 1 or receipt.get("status") != "passed"
            or receipt.get("anchor_id") != anchor["anchor_id"]
            or receipt.get("anchor_digest") != release_anchor.anchor_digest(anchor)
            or receipt.get("source_identity") != anchor["source_identity"]):
        raise ValueError("公开快照 receipt 未成功或未绑定当前 anchor/source identity")
    snapshot_tree = receipt.get("snapshot_tree_token")
    if not isinstance(snapshot_tree, str) or len(snapshot_tree) != 40:
        raise ValueError("公开快照 receipt 缺少快照树 token")
    snapshot_path = receipt.get("snapshot_path")
    if not isinstance(snapshot_path, str) or not snapshot_path or not Path(snapshot_path).is_dir():
        raise ValueError("公开快照 receipt 快照目录缺失")
    try:
        snapshot_actual_tree = subprocess.run(["git", "rev-parse", "HEAD"], cwd=snapshot_path,
                                              env=gate_stamp.git_env(), capture_output=True, text=True,
                                              check=True).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError("无法核验公开快照 receipt 快照目录") from exc
    if snapshot_actual_tree != snapshot_tree:
        raise ValueError("公开快照 receipt 快照目录树漂移")
    policy = receipt.get("export_policy_token")
    try:
        import public_release
        expected_policy = public_release._snapshot_export_policy_token()
    except (ImportError, OSError) as exc:
        raise ValueError("无法核验公开快照 receipt 导出策略") from exc
    if not isinstance(policy, str) or policy != expected_policy:
        raise ValueError("公开快照 receipt 导出策略已漂移")
    argv = receipt.get("argv")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(item, str) or not item for item in argv)):
        raise ValueError("公开快照 receipt argv 无效")
    environment = receipt.get("environment")
    required_environment = {"SF_PUBLIC_REGRESSION": "1", "QT_QPA_PLATFORM": "offscreen"}
    if (not isinstance(environment, dict) or environment.get("required") != required_environment
            or not isinstance(environment.get("scrubbed"), list)
            or environment.get("git_prefix_excluded") is not True
            or not isinstance(environment.get("forwarded"), dict)):
        raise ValueError("公开快照 receipt 环境契约无效")
    if receipt.get("inflight") is not False:
        raise ValueError("公开快照 receipt inflight 未收口")
    if receipt.get("exit_code") != 0:
        raise ValueError("公开快照 receipt 退出码不是 0")
    log_name = receipt.get("log_path")
    log_sha = receipt.get("log_sha256")
    if not isinstance(log_name, str) or not log_name or not isinstance(log_sha, str):
        raise ValueError("公开快照 receipt 缺少日志身份")
    log_path = Path(log_name)
    if not log_path.is_file() or evidence.sha256_file(log_path) != log_sha:
        raise ValueError("公开快照 receipt 日志缺失或已漂移")
    for key in ("started_at", "ended_at"):
        value = receipt.get(key)
        try:
            stamp = dt.datetime.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            stamp = None
        if stamp is None or stamp.tzinfo is None:
            raise ValueError("公开快照 receipt 时间无效: " + key)
    return reference(Path(receipt_path))


def qualify_source(root: Path, path: Path, receipt_path: Path | None = None) -> dict[str, Any]:
    state = validate(root, path, "source_open")
    snapshot_receipt = _public_snapshot_receipt(root, state, path, receipt_path)
    valid, reason = gate_stamp.check(str(root))
    if not valid:
        raise ValueError("完整回归关卡不可用: " + reason)
    check_coverage(root)
    problems = public_docs_check.problems(root, state["version"])
    if problems:
        raise ValueError("公开资料未同源: " + "; ".join(problems))
    if state["source"] != source_snapshot(root):
        raise ValueError("检查期间源码已变化")

    def update(state_value: dict[str, Any]) -> None:
        if _public_snapshot_receipt(root, state_value, path, receipt_path) != snapshot_receipt:
            raise ValueError("公开快照 receipt 在提交前发生变化")
        state_value["observations"]["public_snapshot"] = snapshot_receipt

    return _cas_transition(root, path, "source_open", state["generation"],
                           "source_qualified", update)


def prepare_open(root: Path, path: Path, version: str, baseline: str | None = None) -> dict[str, Any]:
    """Create or safely reuse the same preflight state without qualifying it."""
    if not path.exists():
        return init_state(root, path, version, baseline=baseline)
    state = validate(root, path)
    if state["stage"] != "source_open":
        raise ValueError("候选预检重试只允许 source_open 状态")
    if state["version"] != version:
        raise ValueError("发布状态版本与当前候选版本不一致")
    if _load_anchor_for_state(state, path, root)["baseline"] != baseline:
        raise ValueError("发布锚点基线与本轮基线不一致")
    return state


def prepare_source(root: Path, path: Path, version: str, receipt_path: Path | None = None) -> dict[str, Any]:
    """创建候选源状态，或安全恢复同源的已资格化候选重试。"""
    if not path.exists():
        init_state(root, path, version)
        return qualify_source(root, path, receipt_path)
    state = validate(root, path)
    if state["version"] != version:
        raise ValueError("发布状态版本与当前候选版本不一致")
    if state["stage"] == "source_open":
        return qualify_source(root, path, receipt_path)
    if state["stage"] != "source_qualified":
        raise ValueError("候选重试只允许 source_open/source_qualified 状态: " + state["stage"])
    return state


REQUIRED_CANDIDATE_ROLES = {"app", "dmg", "zip", "ota_manifest"}


def _candidate_transaction_paths(state_path: Path, transaction_id: str) -> tuple[Path, Path]:
    base = Path(state_path).parent
    return (base / f"candidate-{transaction_id}.pending.json",
            base / f"candidate-{transaction_id}.json")


def _validate_candidate_inputs(root: Path, state_path: Path, version: str,
                               artifacts: dict[str, Path]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Path]]:
    state = validate(root, state_path, "source_qualified")
    if state["version"] != version:
        raise ValueError("状态版本与当前候选版本不一致")
    if set(artifacts) != REQUIRED_CANDIDATE_ROLES:
        raise ValueError("candidate roles must be exactly app/dmg/zip/ota_manifest")
    normalized = {role: Path(path) for role, path in artifacts.items()}
    for role, path in normalized.items():
        if role == "app" and not path.is_dir():
            raise ValueError("候选资产类型错误: app 必须是目录")
        if role != "app" and not path.is_file():
            raise ValueError(f"候选资产类型错误: {role} 必须是文件")
    manifest = evidence.load(normalized["ota_manifest"])
    archive = manifest.get("archive")
    if (manifest.get("version") != version or not isinstance(archive, dict)
            or archive.get("sha256") != evidence.sha256_file(normalized["zip"])
            or type(archive.get("size")) is not int
            or archive["size"] != normalized["zip"].stat().st_size):
        raise ValueError("OTA manifest does not match current ZIP bytes")
    anchor = _load_anchor_for_state(state, state_path, root)
    candidate = release_anchor.candidate_identity(
        root, anchor["source_identity"], version,
        {role: path.relative_to(Path(root).resolve()) for role, path in normalized.items()},
        parent_anchor=anchor, candidate_generation=state["generation"] + 1)
    return state, candidate, normalized


def validate_candidate(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(state, dict) or state.get("stage") != "candidate_ready":
        raise ValueError("candidate state is not candidate_ready")
    return release_anchor.validate_candidate(root, state)


def begin_candidate(root: Path, state_path: Path, version: str,
                    artifacts: dict[str, Path]) -> dict[str, Any]:
    state, candidate, _normalized = _validate_candidate_inputs(root, state_path, version, artifacts)
    pending_files = sorted(Path(state_path).parent.glob("candidate-*.pending.json"))
    if pending_files:
        raise ValueError("已有 pending 候选事务，拒绝生成第二个候选事务")
    transaction_id = uuid.uuid4().hex
    pending_path, candidate_path = _candidate_transaction_paths(state_path, transaction_id)
    pending = {
        "schema_version": 1, "status": "candidate_pending", "transaction_id": transaction_id,
        "anchor_id": state["anchor_id"], "generation": state["generation"],
        "version": version, "pending_path": str(pending_path), "candidate_path": str(candidate_path),
        "candidate": candidate,
        "artifacts": candidate["artifacts"],
    }
    release_anchor._create_no_replace(pending_path, pending)
    return pending


def _load_pending(root: Path, state_path: Path, transaction_id: str) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    if not isinstance(transaction_id, str) or not transaction_id:
        raise ValueError("transaction mismatch")
    pending_path, candidate_path = _candidate_transaction_paths(state_path, transaction_id)
    if not pending_path.exists():
        raise ValueError("transaction mismatch")
    pending = release_anchor.read_json(pending_path, root=root, label="candidate pending")
    if pending.get("transaction_id") != transaction_id:
        raise ValueError("transaction mismatch")
    state = validate(root, state_path)
    if pending.get("anchor_id") != state["anchor_id"]:
        raise ValueError("candidate anchor mismatch")
    if pending.get("generation") != state["generation"]:
        raise ValueError("candidate generation mismatch")
    if pending.get("version") != state["version"]:
        raise ValueError("candidate version mismatch")
    if pending.get("status") != "candidate_pending":
        raise ValueError("candidate pending status mismatch")
    pending_candidate = pending.get("candidate")
    if not isinstance(pending_candidate, dict):
        raise ValueError("candidate pending payload mismatch")
    anchor = _load_anchor_for_state(state, state_path, root)
    expected_candidate = release_anchor.candidate_identity(
        root, anchor["source_identity"], state["version"],
        {role: Path(item["path"]) for role, item in pending.get("artifacts", {}).items()},
        parent_anchor=anchor, candidate_generation=state["generation"] + 1)
    if pending.get("artifacts") != expected_candidate["artifacts"] or pending_candidate != expected_candidate:
        raise ValueError("candidate pending payload mismatch")
    if pending.get("candidate_path") != str(candidate_path) or pending.get("pending_path") != str(pending_path):
        raise ValueError("candidate pending path mismatch")
    return pending, state, pending_path, candidate_path


def _remove_pending(path: Path) -> None:
    path.unlink()


def commit_candidate(root: Path, state_path: Path, transaction_id: str) -> dict[str, Any]:
    pending, state, pending_path, candidate_path = _load_pending(root, state_path, transaction_id)
    if candidate_path.exists():
        existing = release_anchor.read_json(candidate_path, root=root, label="candidate child")
        if existing != pending["candidate"]:
            raise ValueError("candidate child already exists")
        return _commit_candidate_state(root, state_path, pending, pending_path, candidate_path)
    candidate = pending["candidate"]
    release_anchor._create_no_replace(candidate_path, candidate)
    release_anchor.validate_candidate(root, {
        "candidate_identity": {"candidate_path": str(candidate_path),
                                "candidate_digest": release_anchor.candidate_digest(candidate)},
        "anchor_path": state["anchor_path"],
    })
    return _commit_candidate_state(root, state_path, pending, pending_path, candidate_path)


def _commit_candidate_state(root: Path, state_path: Path, pending: dict[str, Any],
                            pending_path: Path, candidate_path: Path) -> dict[str, Any]:
    state = validate(root, state_path)
    candidate = pending["candidate"]
    transaction_id = pending["transaction_id"]

    def update(value: dict[str, Any]) -> None:
        release_anchor.validate_candidate(root, {
            "candidate_identity": {"candidate_path": str(candidate_path),
                                    "candidate_digest": release_anchor.candidate_digest(candidate)},
            "anchor_path": value["anchor_path"],
        })
        if value["anchor_id"] != pending["anchor_id"] or value["generation"] != pending["generation"]:
            raise ValueError("candidate generation mismatch")
        value["candidate_identity"] = {
            "transaction_id": transaction_id, "candidate_path": str(candidate_path),
            "candidate_digest": release_anchor.candidate_digest(candidate),
            "candidate_generation": candidate["candidate_generation"],
            "artifacts": candidate["artifacts"],
        }
        value["artifacts"] = {role: reference(Path(root) / item["path"], root)
                               for role, item in candidate["artifacts"].items()}

    committed = _cas_transition(root, state_path, "source_qualified", state["generation"],
                                "candidate_ready", update)
    _remove_pending(pending_path)
    return committed


def recover_candidate_transaction(root: Path, state_path: Path) -> dict[str, Any]:
    state = validate(root, state_path)
    pending_files = sorted(Path(state_path).parent.glob("candidate-*.pending.json"))
    if not pending_files:
        return state
    if len(pending_files) != 1:
        raise ValueError("multiple candidate transactions")
    pending = release_anchor.read_json(pending_files[0], root=root, label="candidate pending")
    transaction_id = pending.get("transaction_id")
    if not isinstance(transaction_id, str):
        raise ValueError("candidate transaction id invalid")
    if state["stage"] == "candidate_ready":
        identity = state.get("candidate_identity", {})
        if identity.get("transaction_id") != transaction_id:
            raise ValueError("transaction mismatch")
        release_anchor.validate_candidate(root, state)
        _remove_pending(pending_files[0])
        return state
    return commit_candidate(root, state_path, transaction_id)


def make_candidate(root: Path, path: Path, version: str, app: Path, dmg: Path,
                   archive: Path, ota: Path) -> dict[str, Any]:
    """Compatibility wrapper around the two-phase candidate binding."""
    pending_files = sorted(Path(path).parent.glob("candidate-*.pending.json"))
    if pending_files:
        recovered = recover_candidate_transaction(root, path)
        if recovered["stage"] == "candidate_ready":
            return recovered
    pending = begin_candidate(root, path, version, {
        "app": app, "dmg": dmg, "zip": archive, "ota_manifest": ota,
    })
    return commit_candidate(root, path, pending["transaction_id"])


def quality(root: Path, state: dict[str, Any], record_path: Path, complete: bool = False) -> dict[str, Any]:
    record = evidence.load(record_path)
    errors = list(evidence.verify_release_candidate(root, record, record_path.parent,
                                                    record_path.with_suffix(".manifest.json")))
    if record.get("release_artifacts", {}).get("version") != state["version"]:
        errors.append("质量记录版本不匹配")
    for role, item in state["artifacts"].items():
        value = record.get("release_artifacts", {}).get("roles", {}).get(role, {})
        if not isinstance(value, dict):
            errors.append("质量记录缺少候选产物角色: " + role)
            continue
        declared_path = value.get("path", "")
        try:
            declared = Path(declared_path).resolve() if isinstance(declared_path, str) \
                and Path(declared_path).is_absolute() else evidence.resolve_reference(record_path.parent, declared_path)
            declared_token = evidence.artifact_token(declared)
        except (OSError, ValueError, TypeError):
            declared_token = None
        expected_token = {key: value.get(key) for key in ("sha256", "entries", "kind", "content_sha256")
                          if key in value}
        state_token = {key: item.get(key) for key in ("sha256", "entries", "kind", "content_sha256")
                       if key in item}
        if declared_token is None or declared_token != expected_token or expected_token != state_token:
            errors.append("质量记录候选产物指纹未绑定状态: " + role)
    if complete and record.get("release_qualification", {}).get("stage") != "complete":
        errors.append("质量记录尚未完成真实验收")
    if errors:
        raise ValueError("; ".join(errors))
    return record


def candidate_evidence(root: Path, state: dict[str, Any], record_path: Path,
                       record: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the immutable quality record and receipt proving this candidate froze."""
    record = record if record is not None else evidence.load(record_path)
    timeline = evidence.release_timeline(record, state["version"], record_path.parent,
                                         required_events=("candidate_frozen",))
    if timeline["errors"]:
        raise ValueError("候选冻结时间线无效: " + "; ".join(timeline["errors"]))
    frozen = next(item for item in timeline["events"] if item["event"] == "candidate_frozen")
    if frozen["status"] != "verified" or not frozen["evidence_path"]:
        raise ValueError("候选冻结时间线未验证")
    receipt = evidence.resolve_reference(record_path.parent, frozen["evidence_path"])
    return reference(record_path), reference(receipt)


def bind_candidate_evidence(root: Path, path: Path, record_path: Path) -> dict[str, Any]:
    """Bind the qualified record and its semantic candidate-freeze receipt to state."""
    state = validate(root, path, "candidate_ready")
    record = quality(root, state, record_path)
    quality_ref, frozen_ref = candidate_evidence(root, state, record_path, record)

    def update(state_value: dict[str, Any]) -> None:
        locked_record = quality(root, state_value, record_path)
        locked_quality_ref, locked_frozen_ref = candidate_evidence(
            root, state_value, record_path, locked_record)
        if (locked_quality_ref != quality_ref or locked_frozen_ref != frozen_ref):
            raise ValueError("候选冻结证据在提交前发生变化")
        state_value["observations"].update(candidate_quality=locked_quality_ref,
                                           candidate_frozen=locked_frozen_ref)

    return _cas_transition(root, path, "candidate_ready", state["generation"], None, update)


def begin_publish(root: Path, path: Path, record_path: Path, *, prepared: bool = False) -> dict[str, Any]:
    state = validate_frozen(root, path, "candidate_ready") if prepared else validate(root, path, "candidate_ready")
    record = quality(root, state, record_path)
    quality_ref, frozen_ref = candidate_evidence(root, state, record_path, record)
    if (state["observations"].get("candidate_quality") != quality_ref
            or state["observations"].get("candidate_frozen") != frozen_ref):
        raise ValueError("候选冻结收据尚未绑定发布状态")

    def update(state_value: dict[str, Any]) -> None:
        locked_record = quality(root, state_value, record_path)
        locked_quality_ref, locked_frozen_ref = candidate_evidence(
            root, state_value, record_path, locked_record)
        if (locked_quality_ref != quality_ref or locked_frozen_ref != frozen_ref
                or state_value["observations"].get("candidate_quality") != locked_quality_ref
                or state_value["observations"].get("candidate_frozen") != locked_frozen_ref):
            raise ValueError("候选冻结证据在提交前发生变化")
        state_value["observations"].update(
            publish_quality=locked_quality_ref,
            publish_manifest=reference(record_path.with_suffix(".manifest.json")),
        )

    # Mark pending before the first irreversible write; interruption is never complete.
    return _cas_transition(root, path, "candidate_ready", state["generation"],
                           "released_pending_acceptance", update, frozen=prepared)


def check_walkthrough(app: dict[str, Any], evidence_path: Path) -> dict[str, Any]:
    """Require a real installed-app walkthrough result before marking a release complete."""
    evidence_value = evidence.load(evidence_path)
    walked_app = Path(evidence_value.get("app", ""))
    if (not walked_app.is_dir()
            or evidence.artifact_token(walked_app) != {key: value for key, value in app.items() if key != "path"}):
        raise ValueError("装机点击走查不是当前候选包")
    if evidence_value.get("version") != _bundle_version(walked_app):
        raise ValueError("装机点击走查版本与安装包不一致")
    summary = evidence_value.get("summary", {})
    if (not isinstance(summary, dict) or summary.get("ok") is not True
            or summary.get("ran") != 6 or summary.get("passed") != 6
            or summary.get("failed") != 0 or summary.get("skipped") != 0):
        raise ValueError("装机点击走查未完整通过")
    user_data = evidence_value.get("user_data", {})
    if not isinstance(user_data, dict) or user_data.get("ok") is not True:
        raise ValueError("装机点击走查没有保持用户数据隔离")
    return reference(evidence_path)


def _bundle_version(app: Path) -> str:
    import plistlib

    try:
        with (app / "Contents" / "Info.plist").open("rb") as stream:
            value = plistlib.load(stream).get("CFBundleShortVersionString")
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError("安装包版本不可读") from exc
    if not isinstance(value, str) or not value:
        raise ValueError("安装包版本不可读")
    return value


def _complete_quality(record_path: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Validate a frozen post-release record without revalidating today's source tree."""
    record = evidence.load(record_path)
    if record.get("release_qualification", {}).get("stage") != "complete":
        raise ValueError("质量记录尚未完成真实验收")
    if record.get("release_artifacts", {}).get("version") != state["version"]:
        raise ValueError("质量记录版本不匹配")
    if record.get("artifact_fingerprint", {}).get("source") != state["source"].get("gate_fingerprint"):
        raise ValueError("发布后记录未绑定冻结发布源码")
    roles = record.get("release_artifacts", {}).get("roles", {})
    for role, item in state["artifacts"].items():
        value = roles.get(role)
        if not isinstance(value, dict):
            raise ValueError("质量记录缺少候选产物角色: " + role)
        for key in ("sha256", "entries", "kind", "content_sha256"):
            if key in item and value.get(key) != item.get(key):
                raise ValueError("质量记录候选产物指纹未绑定状态: " + role)
    return record


def finish(root: Path, path: Path, record_path: Path, readback: Path,
           walkthrough: Path | None = None, *, frozen: bool = False) -> dict[str, Any]:
    """Finish a historical release using its frozen source/artifact identity.

    Maintenance commits after publication must not invalidate a release that has
    already passed independent readback and real-device walkthrough checks.
    """
    state = validate_frozen(root, path, "released_pending_acceptance") if frozen else validate(root, path, "released_pending_acceptance")
    quality_reference = reference(record_path)
    manifest_reference = reference(record_path.with_suffix(".manifest.json"))
    record = _complete_quality(record_path, state)
    report = evidence.load(readback)
    if (report.get("verified") is not True or report.get("version") != state["version"]
            or report.get("artifacts") != state["artifacts"]
            or report.get("source") != state["source"]):
        raise ValueError("缺少同源发布后独立读回")
    required = ("ota_manifest", "zip", "dmg", "public_source", "checksums", "public_ci", "final_startup")
    if any(report.get("checks", {}).get(name, {}).get("status") != "passed" for name in required):
        raise ValueError("发布后渠道或最终启动未全部通过")
    try:
        observed_at = dt.datetime.fromisoformat(report.get("generated_at", ""))
        publish_at = dt.datetime.fromisoformat(state["updated_at"])
        if observed_at.tzinfo is None or publish_at.tzinfo is None:
            raise ValueError("读回时间必须带时区")
    except (TypeError, ValueError) as exc:
        raise ValueError("发布后读回时间无效") from exc
    if observed_at < publish_at or observed_at > evidence.utc_now():
        raise ValueError("读回不是本轮发布阶段之后的实际观察")
    publication = report.get("publication", {})
    downloads = report.get("downloaded_files", {})
    if not publication or not downloads:
        raise ValueError("发布后读回缺少实际下载文件或公开发布回执")
    if reference(Path(publication["path"])) != publication:
        raise ValueError("公开发布回执已变化")
    public = evidence.load(Path(publication["path"]))
    commit = public.get("public_commit")
    if (public.get("version") != state["version"] or public.get("source") != state["source"]
            or not isinstance(commit, str) or not commit
            or report["checks"]["public_source"].get("observation", {}).get("commit") != commit
            or report["checks"]["public_ci"].get("observation", {}).get("head_sha") != commit):
        raise ValueError("公开发布回执、源码与 CI 未绑定同一版本和提交")
    for role in ("source_zip", "checksums"):
        item = public.get(role)
        if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                or not item.get("path") or not item.get("content_sha256")):
            raise ValueError("公开发布回执缺少源码或校验文件身份")
    expected = {
        Path(state["artifacts"]["zip"]["path"]).name: state["artifacts"]["zip"]["content_sha256"],
        Path(state["artifacts"]["dmg"]["path"]).name: state["artifacts"]["dmg"]["content_sha256"],
        "online-manifest.json": state["artifacts"]["ota_manifest"]["content_sha256"],
        Path(public["source_zip"]["path"]).name: public["source_zip"]["content_sha256"],
        Path(public["checksums"]["path"]).name: public["checksums"]["content_sha256"],
    }
    if len(expected) != 5 or not set(expected).issubset(downloads):
        raise ValueError("发布后完整下载证据缺失：应用 ZIP、DMG、OTA 清单、源码 ZIP、校验文件必须齐全")
    for item in downloads.values():
        if reference(Path(item["path"])) != item:
            raise ValueError("发布后下载证据已变化")
    if any(downloads[name].get("content_sha256") != digest for name, digest in expected.items()):
        raise ValueError("实际下载内容与已绑定发布资产不一致")
    if walkthrough is None:
        raise ValueError("缺少装机点击走查证据")
    walkthrough_reference = check_walkthrough(state["artifacts"]["app"], walkthrough)

    def update(state_value: dict[str, Any]) -> None:
        _complete_quality(record_path, state_value)
        if (reference(record_path) != quality_reference
                or reference(record_path.with_suffix(".manifest.json")) != manifest_reference):
            raise ValueError("质量记录在提交前发生变化")
        locked_report = evidence.load(readback)
        if locked_report != report:
            raise ValueError("发布后读回在提交前发生变化")
        if reference(Path(publication["path"])) != publication:
            raise ValueError("公开发布回执在提交前发生变化")
        if any(reference(Path(item["path"])) != item for item in downloads.values()):
            raise ValueError("发布后下载证据在提交前发生变化")
        locked_walkthrough = check_walkthrough(state_value["artifacts"]["app"], walkthrough)
        if locked_walkthrough != walkthrough_reference:
            raise ValueError("装机点击走查在提交前发生变化")
        state_value["observations"].update(
            {"publication": publication,
             **{"download_" + name: item for name, item in downloads.items()},
             "acceptance_quality": reference(record_path),
             "acceptance_manifest": reference(record_path.with_suffix(".manifest.json")),
             "readback": reference(readback),
             "click_walkthrough": locked_walkthrough},
        )

    if "generation" in state:
        return _cas_transition(root, path, "released_pending_acceptance", state["generation"],
                               "complete", update, frozen=frozen)
    _legacy_state(path, "released_pending_acceptance")
    return _cas_transition(root, path, "released_pending_acceptance", None,
                           "complete", update, historical=True)


def _bound_complete_observation(state: dict[str, Any], name: str, supplied: Path | None) -> Path:
    """Resolve a complete-report input only when it is the frozen bound evidence."""
    expected = state.get("observations", {}).get(name)
    if not isinstance(expected, dict) or not isinstance(expected.get("path"), str):
        raise ValueError("完成状态缺少已绑定证据: " + name)
    path = supplied or Path(expected["path"])
    if reference(path) != expected:
        raise ValueError("完成状态报告证据未绑定: " + name)
    return path


def _is_active_state(state: dict[str, Any]) -> bool:
    """Return whether a state has the complete identity required for active validation."""
    return (isinstance(state.get("anchor_id"), str)
            and isinstance(state.get("anchor_path"), str)
            and isinstance(state.get("anchor_digest"), str)
            and type(state.get("generation")) is int)


def report(root: Path, path: Path, record_path: Path | None = None,
           readback: Path | None = None, delivery: Path | None = None) -> dict[str, Any]:
    state = _load_state(path)
    blockers = []
    current_tree_advanced = False
    if not _is_active_state(state):
        try:
            validate_historical(path, state["stage"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
    elif state["stage"] == "complete":
        try:
            validate_historical(path, "complete")
            current_tree_advanced = state["source"] != source_snapshot(root)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
    else:
        try:
            validate(root, path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
    if state["stage"] == "complete":
        try:
            record_path = _bound_complete_observation(state, "acceptance_quality", record_path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
            record_path = None
    elif record_path is None:
        bound = state.get("observations", {})
        item = bound.get("acceptance_quality", bound.get("publish_quality"))
        record_path = Path(item["path"]) if item else None
    try:
        record = evidence.load(record_path) if record_path else {}
    except (OSError, ValueError) as exc:
        blockers.append("质量记录无法读取: " + str(exc))
        record = {}
    if record_path and state.get("artifacts"):
        try:
            if state["stage"] == "complete":
                _complete_quality(record_path, state)
            else:
                quality(root, state, record_path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
    scenarios = {item["id"]: item for item in record.get("scenarios", [])}
    matrix = [scenarios.get(item["id"], item) for item in evidence.template()["scenarios"]]
    channel_names = ("ota_manifest", "zip", "dmg", "public_source", "checksums", "public_ci", "final_startup")
    channels = {name: {"status": "unverified"} for name in channel_names}
    delivery_matrix = {name: {"status": "unverified"} for name in
                       ("candidate_startup", "fresh_install", "upgrade_install", "ota_forward",
                        "ota_rollback", "user_data_readback", "old_app_restart")}
    if state["stage"] == "complete":
        try:
            readback = _bound_complete_observation(state, "readback", readback)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
            readback = None
    elif readback is None and "readback" in state["observations"]:
        readback = Path(state["observations"]["readback"]["path"])
    for kind, input_path in (("readback", readback), ("delivery", delivery)):
        if input_path is None:
            continue
        try:
            value = evidence.load(input_path)
            if kind == "readback":
                if value.get("source") != state["source"] or value.get("artifacts") != state["artifacts"]:
                    raise ValueError("发布后读回与状态不同源")
                channels.update(value.get("checks", {}))
            else:
                for role in ("app", "zip"):
                    expected = {key: data for key, data in state["artifacts"][role].items() if key != "path"}
                    if value.get("artifacts", {}).get(role) != expected:
                        raise ValueError("候选交付报告与资产不同源: " + role)
                delivery_matrix.update(value.get("matrix", {}))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blockers.append(str(exc))
    effective_stage = state["stage"] if not blockers or not _is_active_state(state) else "source_open"
    return {"schema_version": 1, "generated_at": evidence.now(), "version": state["version"],
            "recorded_stage": state["stage"], "effective_stage": effective_stage,
            "complete": state["stage"] == "complete" and not blockers,
            "current_tree_advanced": current_tree_advanced,
            "source": state["source"], "artifacts": state["artifacts"],
            "observations": state["observations"], "matrix": matrix, "blockers": blockers,
            "channels": channels, "candidate_delivery": delivery_matrix,
            "pending": [item["id"] for item in matrix if item["id"] in evidence.RELEASE_REQUIRED_SCENARIOS
                        and item["status"] != "passed"],
            "boundary": "候选检查不等于已发布；四专项不适用和 Intel 不支持均不等于通过；未验证不进入 complete"}


def write_report(root: Path, path: Path, output: Path, record_path: Path | None = None,
                 readback: Path | None = None, delivery: Path | None = None) -> dict[str, Any]:
    value = report(root, path, record_path, readback, delivery)
    release_anchor.write_atomic(output, value)
    lines = ["# 发布总报告", "", "版本：" + value["version"], "阶段：" + value["effective_stage"],
             "发布验收完成：" + ("是" if value["complete"] else "否")]
    if value["current_tree_advanced"]:
        lines.append("当前源码树已前进；本报告仍按冻结发布身份核验历史发布结果。")
    lines += ["", value["boundary"], "", "## 阻断项"]
    lines += ["- " + item for item in value["blockers"]] or ["- 未发现阻断；不代表未执行项目通过"]
    lines += ["", "## 场景矩阵", "", "| 项目 | 状态 | 说明 |", "| --- | --- | --- |"]
    lines += [f"| {item['id']} | {item['status']} | {item.get('reason', '')} |" for item in value["matrix"]]
    for title, key in (("候选交付（不等于发布后验收）", "candidate_delivery"), ("发布后渠道读回", "channels")):
        lines += ["", "## " + title, "", "| 项目 | 状态 |", "| --- | --- |"]
        lines += [f"| {name} | {item['status']} |" for name, item in value[key].items()]
    lines += ["", "## 绑定证据", "", "```json", json.dumps({key: value[key] for key in
              ("source", "artifacts", "observations")}, ensure_ascii=False, indent=2), "```", ""]
    output.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
    return value


def self_test() -> int:
    """真实临时仓库的拒绝样本；不伪造完整关卡、不触碰安装版或远端。"""
    with tempfile.TemporaryDirectory(prefix="sf_release_state_selftest_") as temp:
        root = Path(temp).resolve()
        env = gate_stamp.git_env()
        env.update(GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test")
        for name in DOCS:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture", encoding="utf-8")
        (root / "x.py").write_text("value = 1\n", encoding="utf-8")
        (root / ".gitignore").write_text("build/\n", encoding="utf-8")
        for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "fixture"]):
            subprocess.run(["git", *command], cwd=root, env=env, check=True, capture_output=True)
        path = root / "build/state.json"
        init_state(root, path, "0.0.0")
        validate(root, path, "source_open")
        rejected = 0
        try:
            begin_publish(root, path, root / "missing-quality.json")
        except ValueError:
            rejected += 1
        (root / "x.py").write_text("value = 2\n", encoding="utf-8")
        try:
            validate(root, path)
        except ValueError:
            rejected += 1
        (root / "x.py").write_text("value = 1\n", encoding="utf-8")
        app = root / "build/Skyrocket.app"
        app.mkdir()
        payload = app / "payload"
        payload.write_bytes(b"original")
        state = release_anchor.read_json(Path(path), label="release state")
        state["artifacts"] = {"app": reference(app)}
        release_anchor.write_atomic(path, state)

        payload.write_bytes(b"changed")
        try:
            validate(root, path)
        except ValueError:
            rejected += 1
        if rejected != 3:
            print("release_state 自检失败：应拒绝三种错误，实际拒绝 " + str(rejected))
            return 1
    print("release_state 自检通过：跳阶段、源码变化、APP 目录篡改均拒绝；不等于真实发布通过")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    raw = sys.argv[1:] if argv is None else argv
    if "--self-test" in raw:
        if raw != ["--self-test"]:
            parser.error("--self-test 不可与发布状态操作混用")
        return self_test()
    parser.add_argument("command", choices=("init", "prepare-open", "qualify-source", "prepare-source", "candidate", "recover-candidate", "validate-frozen", "ota-preflight", "begin-publish", "complete", "validate", "report"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--state", type=Path, required=True)
    for name in ("app", "dmg", "zip", "ota", "quality", "readback", "walkthrough", "delivery", "out", "manifest"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--version")
    parser.add_argument("--baseline")
    parser.add_argument("--snapshot-receipt", type=Path)
    parser.add_argument("--prepared", action="store_true")
    parser.add_argument("--stage", choices=STAGES)
    args = parser.parse_args(raw)
    required = {"init": ("version",), "prepare-open": ("version",), "prepare-source": ("version",), "candidate": ("version", "app", "dmg", "zip", "ota"),
                "recover-candidate": (), "validate-frozen": (), "ota-preflight": ("manifest", "zip"), "begin-publish": ("quality",), "complete": ("quality", "readback", "walkthrough"), "report": ("out",)}
    if any(getattr(args, name) is None for name in required.get(args.command, ())):
        parser.error("缺少本阶段必需参数: " + ", ".join(required[args.command]))
    try:
        root = args.root.resolve()
        if args.command == "init":
            value = init_state(root, args.state, args.version, baseline=args.baseline)
        elif args.command == "prepare-open":
            value = prepare_open(root, args.state, args.version, baseline=args.baseline)
        elif args.command == "qualify-source":
            value = qualify_source(root, args.state, args.snapshot_receipt)
        elif args.command == "prepare-source":
            value = prepare_source(root, args.state, args.version, args.snapshot_receipt)
        elif args.command == "candidate":
            value = make_candidate(root, args.state, args.version, args.app, args.dmg, args.zip, args.ota)
        elif args.command == "recover-candidate":
            value = recover_candidate_transaction(root, args.state)
        elif args.command == "validate-frozen":
            value = validate_frozen(root, args.state, args.stage or "candidate_ready")
        elif args.command == "ota-preflight":
            value = ota_preflight(root, args.state, args.manifest, args.zip)
        elif args.command == "begin-publish":
            value = begin_publish(root, args.state, args.quality, prepared=args.prepared)
        elif args.command == "complete":
            value = finish(root, args.state, args.quality, args.readback, args.walkthrough)
        elif args.command == "report":
            value = write_report(root, args.state, args.out, args.quality, args.readback, args.delivery)
        else:
            value = validate(root, args.state, args.stage)
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print(f"release_state: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
