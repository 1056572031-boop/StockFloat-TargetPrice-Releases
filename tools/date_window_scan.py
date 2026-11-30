"""只读找出固定日期与相对当前时间回看窗口共现的候选。

本工具只报候选，不判定缺陷，也不接入硬门禁。默认扫描 tools/ 与 tests/。
按作用域组合日期与窗口；函数可关联其加载的模块日期变量，标为低置信度。
别名仅粗略跟踪，不分析控制流或动态调用，可能误报或漏报。
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import os
import pathlib
import re
import stat
import sys
from collections.abc import Iterable, Sequence
from typing import Any, cast

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_PATHS = (ROOT / "tools", ROOT / "tests")
_DATE_TEXT_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}-\d{1,2}-\d{1,2}(?!\d)")
_CURRENT_NAMES = {"now", "today", "utcnow"}
_TIME_NAMES = {"time", "monotonic", "perf_counter"}


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


_SCOPE_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _scope_bodies(tree: ast.AST) -> list[ast.AST]:
    scopes = [tree]
    scopes.extend(node for node in ast.walk(tree) if isinstance(node, _SCOPE_TYPES))
    return scopes


def _walk_scope(scope: ast.AST) -> Iterable[ast.AST]:
    stack = [scope]
    while stack:
        node = stack.pop()
        yield node
        for child in reversed(list(ast.iter_child_nodes(node))):
            if isinstance(child, _SCOPE_TYPES):
                continue
            stack.append(child)


def _is_fixed_clock_call(node: ast.Call, symbols: dict[str, str]) -> bool:
    return _call_name(node) == "fixed_clock" or _call_target(node, symbols) == "fixed_clock"


def _scope_nodes_with_fixed_clock(scope: ast.AST, symbols: dict[str, str]) -> dict[int, bool]:
    found: dict[int, bool] = {}
    stack: list[tuple[ast.AST, bool]] = [(scope, False)]
    while stack:
        node, fixed = stack.pop()
        found[id(node)] = fixed
        for child in reversed(list(ast.iter_child_nodes(node))):
            if isinstance(child, _SCOPE_TYPES):
                continue
            child_fixed = fixed
            if isinstance(node, ast.With | ast.AsyncWith):
                child_fixed = fixed or any(
                    isinstance(item.context_expr, ast.Call)
                    and _is_fixed_clock_call(item.context_expr, symbols)
                    for item in node.items
                )
            stack.append((child, child_fixed))
    return found


def _import_symbols(scope: ast.AST, inherited: dict[str, str] | None = None) -> dict[str, str]:
    symbols = dict(inherited or {})
    for node in _walk_scope(scope):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                local = alias.asname or alias.name
                if node.module == "datetime" and alias.name in {"date", "datetime", "timedelta"}:
                    symbols[local] = f"datetime.{alias.name}"
                elif node.module == "time" and alias.name in _TIME_NAMES:
                    symbols[local] = f"time.{alias.name}"
                elif node.module == "tests._base" and alias.name == "fixed_clock":
                    symbols[local] = "fixed_clock"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "datetime":
                    symbols[alias.asname or "datetime"] = "module.datetime"
                elif alias.name == "time":
                    symbols[alias.asname or "time"] = "module.time"
    return symbols


def _call_target(node: ast.Call, symbols: dict[str, str]) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return symbols.get(func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        inner = func.value
        if (isinstance(inner.value, ast.Name)
                and symbols.get(inner.value.id) == "module.datetime"
                and inner.attr in {"date", "datetime", "timedelta"}):
            return f"datetime.{inner.attr}.{func.attr}"
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return None
    base = symbols.get(func.value.id)
    if base == "module.datetime":
        return f"datetime.{func.attr}"
    if base == "module.time":
        return f"time.{func.attr}"
    if base in {"datetime.date", "datetime.datetime", "datetime.timedelta"}:
        return f"{base}.{func.attr}"
    return None


def _is_date_constructor(node: ast.Call, symbols: dict[str, str]) -> bool:
    target = _call_target(node, symbols)
    if target not in {"datetime.date", "datetime.datetime"} or len(node.args) < 3:
        return False
    return all(isinstance(arg, ast.Constant) and isinstance(arg.value, int)
               for arg in node.args[:3])


def _is_current_time_call(node: ast.Call, symbols: dict[str, str]) -> bool:
    target = _call_target(node, symbols)
    return target in {
        "datetime.date.today",
        "datetime.datetime.now",
        "datetime.datetime.today",
        "datetime.datetime.utcnow",
        "time.time",
        "time.monotonic",
        "time.perf_counter",
    }


def _contains_current_time(node: ast.AST, symbols: dict[str, str]) -> bool:
    return any(
        isinstance(child, ast.Call) and _is_current_time_call(child, symbols)
        for child in ast.walk(node)
    )


def _is_timedelta_call(node: ast.Call, symbols: dict[str, str]) -> bool:
    return _call_target(node, symbols) == "datetime.timedelta"


def _expression_has_alias(node: ast.AST, aliases: set[str]) -> bool:
    return any(isinstance(child, ast.Name) and child.id in aliases
               and isinstance(child.ctx, ast.Load) for child in ast.walk(node))


def _docstring_nodes(tree: ast.AST) -> set[int]:
    nodes: set[int] = set()
    containers: list[ast.AST] = [tree]
    containers.extend(node for node in ast.walk(tree) if isinstance(node, _SCOPE_TYPES))
    for container in containers:
        body = getattr(container, "body", [])
        if not isinstance(body, list):
            continue
        if body and isinstance(body[0], ast.Expr):
            value = body[0].value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                nodes.add(id(value))
    return nodes


def _date_literals(scope: ast.AST, symbols: dict[str, str]) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    docstrings = _docstring_nodes(scope)
    fixed_clock_nodes = {
        id(child)
        for node in _walk_scope(scope)
        if isinstance(node, ast.Call) and _is_fixed_clock_call(node, symbols)
        for child in ast.walk(node)
    }
    fixed_clock_dates: list[dict[str, object]] = []
    for node in _walk_scope(scope):
        if isinstance(node, ast.Call) and _is_date_constructor(node, symbols):
            values = [arg.value for arg in node.args[:3] if isinstance(arg, ast.Constant)]
            if len(values) != 3 or not all(
                isinstance(value, int) and not isinstance(value, bool) for value in values
            ):
                continue
            try:
                date_value = dt.date(*cast(tuple[int, int, int], tuple(values)))
            except (OverflowError, TypeError, ValueError):
                continue
            literal = {
                "line": node.lineno,
                "date": date_value.isoformat(),
                "kind": "constructor",
            }
            if id(node) in fixed_clock_nodes:
                fixed_clock_dates.append(literal)
            else:
                found.append(literal)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings:
                continue
            for match in _DATE_TEXT_RE.finditer(node.value):
                text = match.group(0)
                try:
                    date_value = dt.date.fromisoformat(text)
                except ValueError:
                    continue
                literal = {
                    "line": node.lineno,
                    "date": date_value.isoformat(),
                    "kind": "string",
                }
                if id(node) in fixed_clock_nodes:
                    fixed_clock_dates.append(literal)
                else:
                    found.append(literal)
    if not found:
        found.extend(fixed_clock_dates)
    return sorted(found, key=lambda item: cast(int, item["line"]))


def _scope_windows(scope: ast.AST, symbols: dict[str, str]) -> list[dict[str, object]]:
    windows: list[dict[str, object]] = []
    current_aliases: set[str] = set()
    window_aliases: set[str] = set()
    fixed_by_node = _scope_nodes_with_fixed_clock(scope, symbols)
    nodes = sorted(_walk_scope(scope), key=lambda n: (
        getattr(n, "lineno", -1), getattr(n, "col_offset", -1)))
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            current = value is not None and (
                _contains_current_time(value, symbols)
                or _expression_has_alias(value, current_aliases))
            window = value is not None and (
                any(isinstance(child, ast.Call) and _is_timedelta_call(child, symbols)
                    for child in ast.walk(value))
                or _expression_has_alias(value, window_aliases))
            for target in targets:
                for name in (child.id for child in ast.walk(target)
                             if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)):
                    current_aliases.discard(name)
                    window_aliases.discard(name)
                    if current and not isinstance(node, ast.AugAssign):
                        current_aliases.add(name)
                    if window and not isinstance(node, ast.AugAssign):
                        window_aliases.add(name)
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Sub):
            continue
        if not (_contains_current_time(node.left, symbols)
                or _expression_has_alias(node.left, current_aliases)):
            continue
        is_timedelta = _expression_has_alias(node.right, window_aliases) or any(
            isinstance(child, ast.Call) and _is_timedelta_call(child, symbols)
            for child in ast.walk(node.right))
        if not is_timedelta:
            continue
        windows.append({
            "line": node.lineno,
            "node_id": id(node),
            "basis": ["current-time call", "timedelta lookback"],
            "fixed_clock_context": fixed_by_node.get(id(node), False),
        })
    unique: dict[tuple[int, tuple[str, ...]], dict[str, object]] = {}
    for window_record in windows:
        line = cast(int, window_record["line"])
        basis = cast(list[str], window_record["basis"])
        key = (line, tuple(basis))
        unique[key] = window_record
    return list(unique.values())


def _window_container(scope: ast.AST, window_id: int) -> ast.AST | None:
    parents: dict[int, ast.AST] = {}
    for parent in _walk_scope(scope):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    node = next((child for child in _walk_scope(scope) if id(child) == window_id), None)
    if node is None:
        return None
    while node is not scope:
        ancestor = parents.get(id(node))
        if ancestor is None:
            return None
        if isinstance(ancestor, ast.Compare):
            return ancestor
        node = ancestor
    return None  # pragma: no cover - valid AST nodes from _walk_scope always reach the scope


def _module_date_loads_near_window(
    scope: ast.AST,
    module_dates: dict[str, list[dict[str, object]]],
    windows: list[dict[str, object]],
) -> list[tuple[list[dict[str, object]], list[dict[str, object]]]]:
    nodes = list(_walk_scope(scope))
    loaded = {node.id for node in nodes
              if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    bound = {node.id for node in nodes
             if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))}
    bound.update(node.arg for node in nodes if isinstance(node, ast.arg))
    findings: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []
    for window in windows:
        container = _window_container(scope, cast(int, window["node_id"]))
        if container is None:
            continue
        relevant_names = {
            node.id for node in ast.walk(container)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
        for name in sorted((loaded - bound) & relevant_names):
            referenced = module_dates.get(name, [])
            if referenced:
                dates = [{**date, "cross_scope": True} for date in referenced]
                findings.append((dates, [window]))
    return findings


def _scope_findings(tree: ast.AST) -> list[tuple[list[dict[str, object]], list[dict[str, object]]]]:
    module_symbols = _import_symbols(tree)
    module_dates: dict[str, list[dict[str, object]]] = {}
    if isinstance(tree, ast.Module):
        for statement in tree.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                dates = _date_literals(statement.value, module_symbols) if statement.value else []
                for target in targets:
                    if isinstance(target, ast.Name):
                        module_dates.pop(target.id, None)
                        if dates:
                            module_dates[target.id] = dates
    findings = []
    for scope in _scope_bodies(tree):
        symbols = _import_symbols(scope, module_symbols)
        dates = _date_literals(scope, symbols)
        windows = _scope_windows(scope, symbols)
        if dates and windows:
            findings.append((dates, windows))
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and windows:
            findings.extend(_module_date_loads_near_window(scope, module_dates, windows))
    return findings


def _safe_filename(filename: str) -> str:
    path = pathlib.PurePath(filename)
    if path.is_absolute():
        return path.name or "<source>"
    parts = [part for part in path.parts if part not in {"", ".", ".."}]
    return "/".join(parts) or "<source>"


def _safe_relative_path(path: pathlib.Path, root: pathlib.Path | None = None) -> str:
    if root is not None:
        try:
            return path.relative_to(root).as_posix() or "."
        except ValueError:
            pass
    return _safe_filename(path.name)


def _display_path_map(
    paths: Sequence[pathlib.Path],
    roots: Sequence[pathlib.Path],
) -> dict[pathlib.Path, str]:
    labels: dict[pathlib.Path, str] = {}
    root_names = {root.name for root in roots}
    for path in paths:
        matching_roots = [root for root in roots if path.is_relative_to(root)]
        if matching_roots:
            root = max(matching_roots, key=lambda candidate: len(candidate.parts))
            if len(roots) == 1:
                labels[path] = _safe_relative_path(path, root)
            else:
                root_label = root.name
                if root.name in root_names and sum(candidate.name == root.name for candidate in roots) > 1:
                    root_label = f"{root_label}-{roots.index(root) + 1}"
                labels[path] = f"{root_label}/{_safe_relative_path(path, root)}"
        else:
            labels[path] = _safe_filename(path.name)
    collisions: dict[str, list[pathlib.Path]] = {}
    for path, label in labels.items():
        collisions.setdefault(label, []).append(path)
    for label, colliding in collisions.items():
        if len(colliding) < 2:
            continue
        rooted = [path for path in colliding if any(path.is_relative_to(root) for root in roots)]
        for path in colliding:
            if not rooted or path not in rooted:
                labels[path] = _safe_filename(path.parent.name + "/" + path.name)
    remaining: dict[str, list[pathlib.Path]] = {}
    for path, label in labels.items():
        remaining.setdefault(label, []).append(path)
    for label, colliding in remaining.items():
        if len(colliding) < 2:
            continue
        for path in colliding:
            digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:8]
            labels[path] = f"{label}-{digest}"
    return labels


def _normalized_absolute_path(path: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(os.path.normpath(os.path.abspath(path)))


def _input_error_result(message: str) -> dict[str, object]:
    return {
        "files_scanned": 0,
        "parse_error_count": 0,
        "parse_errors": [],
        "input_error_count": 1,
        "input_errors": [message],
        "candidate_count": 0,
        "candidates": [],
        "results": [],
    }


def scan_source(source: str, filename: str = "<string>") -> dict[str, object]:
    """Scan one source string without touching the filesystem."""
    safe_filename = _safe_filename(filename)
    try:
        tree = ast.parse(source, filename=safe_filename)
    except SyntaxError as exc:
        return {
            "file": safe_filename,
            "error": f"SyntaxError: line {exc.lineno}, column {exc.offset}",
            "date_literals": [],
            "candidates": [],
            "candidate_count": 0,
        }

    findings = _scope_findings(tree)
    all_dates = [date for dates, _ in findings for date in dates]
    candidates: list[dict[str, object]] = []
    for dates, windows in findings:
        for date_literal in dates:
            for window in windows:
                basis = ["historical date literal", *cast(list[str], window["basis"])]
                fixed_clock = bool(window["fixed_clock_context"])
                cross_scope = bool(date_literal.get("cross_scope"))
                if fixed_clock:
                    basis.append("fixed_clock context detected; cannot classify as defect")
                if cross_scope:
                    basis.append("low confidence: referenced module date")
                classification = "candidate"
                if fixed_clock:
                    classification += "; fixed_clock context"
                if cross_scope:
                    classification += "; low confidence cross-scope"
                candidates.append({
                    "file": safe_filename,
                    "date_line": date_literal["line"],
                    "window_line": window["line"],
                    "basis": "; ".join(basis),
                    "classification": classification,
                    "fixed_clock_context": fixed_clock,
                })
    return {
        "file": safe_filename,
        "error": None,
        "date_literals": all_dates,
        "candidates": candidates,
        "candidate_count": len(candidates),
    }


def _as_candidate_list(result: dict[str, Any]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], result["candidates"])


def _as_error_list(result: dict[str, Any]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], result["parse_errors"])


def scan_sources(sources: Iterable[tuple[str, str]]) -> dict[str, object]:
    results = [scan_source(source, filename) for filename, source in sources]
    candidates = [candidate for result in results for candidate in _as_candidate_list(result)]
    errors = [result for result in results if result["error"]]
    return {
        "files_scanned": len(results),
        "parse_error_count": len(errors),
        "parse_errors": errors,
        "input_error_count": 0 if results else 1,
        "input_errors": [] if results else ["没有可扫描的 Python 源文件"],
        "candidate_count": len(candidates),
        "candidates": candidates,
        "results": results,
    }


_SKIP_DIRS = {".git", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache"}


def _is_macos_system_alias(path: pathlib.Path, resolved: pathlib.Path) -> bool:
    for alias, target in ((pathlib.Path("/tmp"), pathlib.Path("/private/tmp")),
                          (pathlib.Path("/var"), pathlib.Path("/private/var"))):
        try:
            return resolved == target / path.relative_to(alias)
        except ValueError:
            continue
    return False


def _has_symlink_component(path: pathlib.Path) -> bool:
    try:
        resolved = path.resolve()
        return not _is_macos_system_alias(path, resolved) and (
            path.is_symlink() or resolved != path
        )
    except RuntimeError:
        return True


def _python_files(paths: Sequence[pathlib.Path]) -> tuple[list[pathlib.Path], list[str]]:
    files: list[pathlib.Path] = []
    errors: list[str] = []
    if not paths:
        errors.append("没有可扫描的 Python 源文件")
    for path in paths:
        display = _safe_filename(path.name)
        before = len(files)
        error_before = len(errors)
        try:
            if _has_symlink_component(path):
                errors.append(f"拒绝符号链接：{display}")
                continue
            mode = path.stat().st_mode
            if stat.S_ISREG(mode):
                if path.suffix == ".py":
                    files.append(path)
            elif stat.S_ISDIR(mode):
                def onerror(exc: OSError, root: pathlib.Path = path) -> None:
                    errors.append(f"目录遍历失败：{_safe_filename(exc.filename or root.name)}")

                for directory, dirs, names in os.walk(path, onerror=onerror, followlinks=False):
                    base = pathlib.Path(directory)
                    for name in list(dirs):
                        child = base / name
                        if name.startswith(".") or name in _SKIP_DIRS:
                            dirs.remove(name)
                        elif child.is_symlink():
                            dirs.remove(name)
                            errors.append(f"拒绝符号链接：{_safe_filename(child.name)}")
                    for name in names:
                        child = base / name
                        if name.startswith("."):
                            continue
                        if child.is_symlink():
                            errors.append(f"拒绝符号链接：{_safe_filename(child.name)}")
                        elif child.suffix == ".py":
                            files.append(child)
            else:
                errors.append(f"不支持的输入类型：{display}")
        except FileNotFoundError:
            errors.append(f"输入不存在：{display}")
        except OSError:
            errors.append(f"输入访问失败：{display}")
        if len(files) == before and len(errors) == error_before:
            errors.append(f"没有可扫描的 Python 源文件：{display}")
    return sorted(set(files)), errors


def scan_paths(paths: Sequence[pathlib.Path]) -> dict[str, object]:
    normalized_inputs = [_normalized_absolute_path(path) for path in paths]
    files, input_errors = _python_files(normalized_inputs)
    root_candidates = list(dict.fromkeys(path for path in normalized_inputs if path.is_dir()))
    display_paths = _display_path_map(files, root_candidates)

    sources: list[tuple[str, str]] = []
    read_errors: list[str] = []
    seen: set[pathlib.Path] = set()
    for path in files:
        canonical = path.resolve()
        if canonical in seen:
            continue
        seen.add(canonical)
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            read_errors.append(f"UTF-8 解码失败：{display_paths[path]}")
            continue
        except OSError:
            read_errors.append(f"读取失败：{display_paths[path]}")
            continue
        sources.append((display_paths[path], source))

    result = scan_sources(sources)
    all_input_errors = [*input_errors, *read_errors]
    if not files and not input_errors and not read_errors:
        all_input_errors.append("没有可扫描的 Python 源文件")
    result["input_errors"] = all_input_errors
    result["input_error_count"] = len(all_input_errors)
    result["read_error_count"] = len(read_errors)
    return result


def report(paths_or_sources: Sequence[pathlib.Path] | Iterable[tuple[str, str]]) -> int:
    """Print a read-only report; return nonzero when input or parsing failed."""
    items = list(paths_or_sources)
    if not items or all(isinstance(item, pathlib.Path) for item in items):
        result = scan_paths(items)  # type: ignore[arg-type]
    elif all(isinstance(item, tuple) and len(item) == 2 for item in items):
        result = scan_sources(items)  # type: ignore[arg-type]
    else:
        result = _input_error_result("拒绝混合输入：请全部传入路径或全部传入源码")

    print("== 日期与回看窗口候选扫描（只读）==")
    print(f"扫描文件：{result['files_scanned']}")
    print(f"候选数量：{result['candidate_count']}")
    print(f"解析错误：{result['parse_error_count']}")
    print(f"输入错误：{result['input_error_count']}")
    for candidate in _as_candidate_list(result):
        print(f"  [候选] {candidate['file']}:{candidate['date_line']} + "
              f"窗口行 {candidate['window_line']} | {candidate['basis']}")
    for error in _as_error_list(result):
        print(f"  [解析错误] {error['file']} | {error['error']}")
    for input_error in cast(list[str], result.get("input_errors", [])):
        print(f"  [输入错误] {input_error}")
    return 1 if result["input_error_count"] or result["parse_error_count"] else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=pathlib.Path,
                        help="要扫描的 Python 文件或目录；默认 tools/ 与 tests/")
    args = parser.parse_args(argv)
    paths = args.paths or list(DEFAULT_PATHS)
    return report(paths)


if __name__ == "__main__":
    sys.exit(main())
