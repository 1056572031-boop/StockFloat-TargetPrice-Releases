"""Test-only analysis helpers for the release-chain 93% coverage plan."""
from __future__ import annotations

import ast
import datetime as dt
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import coverage

_BASELINE_SCHEMA = "coverage-release-chain-93-baseline-v1"
_GAP_SCHEMA = "coverage-release-chain-93-gap-table-v1"

_PLANNED_TASKS = {
    "quality_evidence.py": ("task-2", "Task 2 evidence/state boundary coverage"),
    "verify_install_paths.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "release_feature_check.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "verify_bundle_consts.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "verify_dmg_pyz.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "dist_version_check.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "smoke_frozen_app.py": ("task-3", "Task 3 candidate/install boundary coverage"),
    "public_release.py": ("task-4", "Task 4 external readback boundary coverage"),
    "publish_update_release.py": ("task-4", "Task 4 external readback boundary coverage"),
    "verify_bottom_gap_px.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "verify_face_presence.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "pyobjc_sig_check.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "apply_installer_icon.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "native_glass_probe.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "popup_material_probe.py": ("task-5", "Task 5 pure-logic probe coverage"),
    "input_latency_probe.py": ("task-5", "Task 5 pure-logic coverage"),
    "fullscreen_state_probe.py": ("task-5", "Task 5 pure-logic coverage"),
}


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"missing JSON input: {path.name}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON input: {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON input must be an object: {path.name}")
    return value


def _provenance(path: Path) -> tuple[str, str, str, int]:
    obj = _load_json(path)
    if obj.get("schema") != 1 or obj.get("state") != "completed" or obj.get("exit_code") != 0:
        raise ValueError("coverage provenance is not a completed successful receipt")
    begin = obj.get("begin")
    if not isinstance(begin, dict):
        raise ValueError("coverage provenance has no begin record")
    source = begin.get("source")
    runtime = begin.get("runtime")
    if not isinstance(source, dict) or not isinstance(runtime, dict):
        raise ValueError("coverage provenance has incomplete source/runtime data")
    fingerprint = source.get("fingerprint")
    commit_sha = source.get("head")
    coverage_version = runtime.get("coverage")
    started_ns = obj.get("started_ns")
    if not isinstance(started_ns, int) or started_ns <= 0:
        raise ValueError("coverage provenance started_ns is incomplete")
    return fingerprint, commit_sha, coverage_version, started_ns


def _coverage_data(path: Path) -> coverage.CoverageData:
    if not path.is_file():
        raise ValueError(f"missing coverage data: {path.name}")
    data = coverage.CoverageData(basename=str(path))
    try:
        data.read()
        files = sorted(data.measured_files())
    except coverage.CoverageException as exc:
        raise ValueError("invalid coverage data") from exc
    if not files or not any(data.lines(name) for name in files):
        raise ValueError("coverage data has no measured lines")
    return data


def _analysis(data: coverage.CoverageData, coverage_path: Path, source_path: Path) -> tuple[list[int], list[int]]:
    control = coverage.Coverage(data_file=str(coverage_path), config_file=False)
    try:
        control.load()
        _filename, statements, _excluded, missing, _missing_form = control.analysis2(str(source_path))
    except (coverage.CoverageException, OSError, SyntaxError) as exc:
        raise ValueError(f"coverage analysis failed for {source_path.name}") from exc
    return list(statements), list(missing)


def _relative_tools_path(path: str, root: Path) -> str | None:
    candidate = Path(path).resolve()
    try:
        relative = candidate.relative_to(root.resolve())
    except ValueError:
        return None
    normalized = relative.as_posix()
    return normalized if normalized.startswith("tools/") and normalized.endswith(".py") else None


def _tool_files(data: coverage.CoverageData, root: Path) -> list[tuple[str, Path]]:
    rows: list[tuple[str, Path]] = []
    for measured in sorted(data.measured_files()):
        relative = _relative_tools_path(measured, root)
        if relative is not None:
            rows.append((relative, Path(measured)))
    if not rows:
        raise ValueError("coverage data has no measured tools/*.py files")
    return rows


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".coverage-release93-", suffix=".json", delete=False) as stream:
            temporary = stream.name
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _owner_map(source_path: Path) -> dict[int, str]:
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise ValueError(f"cannot inspect source for {source_path.name}") from exc
    owners: dict[int, str] = {}

    def visit(node: ast.AST, parents: tuple[str, ...] = ()) -> None:
        name = getattr(node, "name", None)
        current = parents + (name,) if isinstance(name, str) else parents
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for line in range(node.lineno, getattr(node, "end_lineno", node.lineno) + 1):
                owners[line] = ".".join(current)
        for child in ast.iter_child_nodes(node):
            visit(child, current)

    visit(tree)
    return owners


def _gap_rows(source_path: Path, relative: str, missing: list[int]) -> list[dict[str, Any]]:
    owners = _owner_map(source_path)
    task_id, planned_test = _PLANNED_TASKS.get(Path(relative).name, ("unassigned", "unassigned"))
    return [{
        "path": relative,
        "missing_line": int(line),
        "owner_qualname": owners.get(line, "<module>"),
        "execution_shape": "function" if line in owners and owners[line] != "<module>" else "module",
        "countable": True,
        "task_id": task_id,
        "risk": "unclassified",
        "planned_test": planned_test,
    } for line in missing]


def _module_rows(data: coverage.CoverageData, coverage_path: Path, root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    modules: list[dict[str, Any]] = []
    missing_rows: list[dict[str, Any]] = []
    for relative, source_path in _tool_files(data, root):
        statements, missing = _analysis(data, coverage_path, source_path)
        modules.append({
            "path": relative,
            "statements": len(statements),
            "covered": len(statements) - len(missing),
            "missing": len(missing),
            "percent": round(100.0 * (len(statements) - len(missing)) / len(statements), 2) if statements else 0.0,
        })
        missing_rows.extend(_gap_rows(source_path, relative, missing))
    return modules, missing_rows


def _read_gate_floor(path: Path) -> int:
    baseline = _load_json(path)
    floor = baseline.get("chain_floor")
    if type(floor) is not int or not 0 < floor <= 100:
        raise ValueError("gate baseline has no valid chain_floor")
    return floor


def build_baseline(coverage_path: Path, provenance_path: Path, gate_baseline_path: Path, output_path: Path) -> dict[str, Any]:
    fingerprint, commit_sha, coverage_version, started_ns = _provenance(provenance_path)
    gate = _load_json(gate_baseline_path)
    expected_fingerprint = gate.get("source_fingerprint")
    if expected_fingerprint is not None and expected_fingerprint != fingerprint:
        raise ValueError("coverage provenance fingerprint does not match gate baseline")
    data = _coverage_data(coverage_path)
    root = coverage_path.parent
    modules, _ = _module_rows(data, coverage_path, root)
    total_statements = sum(row["statements"] for row in modules)
    total_missing = sum(row["missing"] for row in modules)
    result = {"schema": _BASELINE_SCHEMA, "commit_sha": commit_sha, "source_fingerprint": fingerprint,
              "coverage_version": coverage_version, "chain_floor_at_start": _read_gate_floor(gate_baseline_path),
              "total_statements": total_statements, "total_missing": total_missing, "modules": modules,
              "generated_at": dt.datetime.fromtimestamp(started_ns / 1_000_000_000, dt.UTC).isoformat()}
    _atomic_write(output_path, result)
    return result


def build_gap_table(coverage_path: Path, root: Path, source_fingerprint: str) -> dict[str, Any]:
    actual_fingerprint, _commit_sha, _coverage_version, _started_ns = _provenance(root / "build" / ".coverage-provenance.json")
    if actual_fingerprint != source_fingerprint:
        raise ValueError("coverage source fingerprint does not match provenance")
    data = _coverage_data(coverage_path)
    modules, gaps = _module_rows(data, coverage_path, root)
    total_statements = sum(row["statements"] for row in modules)
    total_missing = sum(row["missing"] for row in modules)
    return {"schema": _GAP_SCHEMA, "source_fingerprint": source_fingerprint,
            "total_statements": total_statements, "total_missing": total_missing,
            "countable_missing": sum(1 for row in gaps if row["countable"]),
            "planned_countable_lines": sum(1 for row in gaps if row["countable"] and row["task_id"] != "unassigned"),
            "modules": modules, "gaps": gaps}
