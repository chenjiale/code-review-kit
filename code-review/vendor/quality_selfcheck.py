#!/usr/bin/env python3
"""Small, standard-library-only quality gate for Python source files."""

# 两条口径不许丢（2026-12-11 本仓维护口径，改动须过评审）：①阈值不写死 —— 读**与本文件同目录**的
# quality_thresholds.json（qing-plugins 那份的逐字节副本，来源见 tools/NOTICE.md）的 values.max_*，
# sha256 记入基线 meta，读不到才用兜底默认值且 stderr 出声；②基线只降不升 ——
# --record 拒收任何上调/新债（NEW-PATH-DEBT / RAISED / TOTAL-RAISED），violations 总量也不许涨。
import argparse
import ast
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

# vendored：默认根=当前目录，阈值与本文件同目录；全部改动点见 tools/NOTICE.md
DEFAULT_ROOTS = ["."]
DEFAULT_EXCLUDES = ["__pycache__", ".git", "venv", ".venv", "site-packages"]
DEFAULT_THRESHOLDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quality_thresholds.json")
MAX_FILE_LINES = 600
LIMITS = {"length": 80, "nesting": 4, "ccn": 15}
THRESHOLDS_SOURCE = THRESHOLDS_SHA256 = ""
FUNC_METRICS = (("length", "func_lines"), ("nesting", "func_nesting"), ("ccn", "func_ccn"))
FUNC_KEYS = tuple(key for key, _label in FUNC_METRICS)
CONTROL_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try,
                 *((ast.TryStar,) if hasattr(ast, "TryStar") else ()))
CCN_NODES = tuple(n for n in CONTROL_NODES if n is not ast.Try and n is not getattr(ast, "TryStar", None))
CCN_NODES += (ast.ExceptHandler, ast.Assert)
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)

def load_thresholds(path: str | None) -> None:
    global MAX_FILE_LINES, THRESHOLDS_SOURCE, THRESHOLDS_SHA256
    if not path:
        return
    try:
        raw = Path(path).read_bytes()
        values = json.loads(raw.decode("utf-8"))["values"]
        MAX_FILE_LINES = int(values["max_file_lines"])
        LIMITS.update(length=int(values["max_func_lines"]), nesting=int(values["max_nesting"]),
                      ccn=int(values["max_ccn"]))
        THRESHOLDS_SOURCE, THRESHOLDS_SHA256 = str(path), hashlib.sha256(raw).hexdigest()
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"WARNING thresholds 不可用({path}): {type(exc).__name__}: {exc}"
              f" —— 使用内置默认值 600/80/4/15", file=sys.stderr)

def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", action="append", default=None, metavar="PATH")
    parser.add_argument("--baseline", type=Path, default=None, metavar="PATH")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--no-baseline", action="store_true")
    parser.add_argument("--exclude-dir", action="append", default=None, metavar="NAME")
    parser.add_argument("--thresholds", default=DEFAULT_THRESHOLDS, metavar="PATH",
                        help="共享阈值文件（qing-plugins/tools/quality_thresholds.json），sha 记入基线")
    parser.add_argument("--init-baseline", action="store_true",
                        help="首次入账（基线不存在时）必须显式声明；缺省拒绝 --record")
    parser.add_argument("--except-policy", choices=("strict", "reasoned"), default="strict",
                        help="wide_except 口径：strict 统计全部（默认）；reasoned 仅统计无前置 # reason: 的宽 except")

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Report Python quality debt.")
    add_arguments(parser)
    args = parser.parse_args()
    load_thresholds(args.thresholds)
    args.root = args.root or list(DEFAULT_ROOTS)
    args.exclude_dir = list(DEFAULT_EXCLUDES) + list(args.exclude_dir or [])
    if args.record and args.baseline is None:
        parser.error("--record requires --baseline PATH")
    if args.record and args.no_baseline:
        parser.error("--record cannot be combined with --no-baseline")
    return args

def iter_python_files(roots: Iterable[str], excludes: Iterable[str]) -> list[str]:
    excluded, found = set(excludes), set()
    for root in roots:
        if not Path(root).is_dir():
            print(f"WARNING skipping non-directory root: {root}", file=sys.stderr)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(name for name in dirnames if name not in excluded)
            found.update(str((Path(dirpath) / n).resolve()) for n in filenames if n.endswith(".py"))
    return sorted(found)

def parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents

def qualified_name(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    parts = [getattr(node, "name", "<anonymous>")]
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(current.name)
        current = parents.get(current)
    return ".".join(reversed(parts))

def func_metrics(node: ast.AST) -> dict[str, int]:
    """一次遍历同时算 nesting 与 ccn（嵌套函数体不计入外层），再补 length；口径与逐项遍历一致。"""
    seen = {"nesting": 0, "ccn": 1}

    def visit(item: ast.AST, depth: int) -> None:
        if isinstance(item, FUNCTION_NODES):
            return
        depth += isinstance(item, CONTROL_NODES)
        seen["nesting"] = max(seen["nesting"], depth)
        seen["ccn"] += isinstance(item, CCN_NODES)
        seen["ccn"] += max(1, len(item.values) - 1) if isinstance(item, ast.BoolOp) else 0
        for child in ast.iter_child_nodes(item):
            visit(child, depth)
    for statement in getattr(node, "body", []):
        visit(statement, 0)
    return {"length": node.end_lineno - node.lineno + 1, **seen}

def count_wide_except(tree: ast.AST, source_lines: list[str], except_policy: str = "strict") -> int:
    """宽 except（裸 except / except Exception）计数。

    strict: 统计全部宽 except（默认，保持旧口径）。
    reasoned: 仅统计未通过以下任一位置说明的宽 except：
    A. ``except`` 上方最近非空行以 ``# reason:`` 开头；
    B. ``except`` 下一最近非空行以 ``# reason:`` 开头（handler 体首行）。
    """
    wide = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)
            and (n.type is None or (isinstance(n.type, ast.Name) and n.type.id == "Exception"))]
    if except_policy == "strict":
        return len(wide)

    def has_reason(node: ast.ExceptHandler) -> bool:
        above = node.lineno - 2
        while above >= 0 and not source_lines[above].strip():
            above -= 1
        if above >= 0 and source_lines[above].strip().startswith("# reason:"):
            return True
        below = node.lineno
        while below < len(source_lines) and not source_lines[below].strip():
            below += 1
        return below < len(source_lines) and source_lines[below].strip().startswith("# reason:")

    return sum(not has_reason(node) for node in wide)

def analyze_file(path: str, except_policy: str = "strict") -> dict[str, Any]:
    try:
        source = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"WARNING cannot read {path}: {exc}", file=sys.stderr)
        source = ""
    source_lines = source.splitlines()
    result: dict[str, Any] = {"file_lines": len(source_lines), "funcs": {}, "wide_except": 0}
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError, TypeError) as exc:
        print(f"WARNING cannot parse {path}: {exc}", file=sys.stderr)
        return result
    parents = parent_map(tree)
    for node in ast.walk(tree):
        if isinstance(node, FUNCTION_NODES):
            result["funcs"][qualified_name(node, parents)] = func_metrics(node)
    result["wide_except"] = count_wide_except(tree, source_lines, except_policy)
    return result

def scan(roots: Iterable[str], excludes: Iterable[str], except_policy: str = "strict") -> dict[str, Any]:
    return {"files": {path: analyze_file(path, except_policy)
                      for path in iter_python_files(roots, excludes)}}

def new_debt(data: dict[str, Any]) -> list[str]:
    debt = []
    if data["file_lines"] > MAX_FILE_LINES:
        debt.append(f"file_lines={data['file_lines']}>{MAX_FILE_LINES}")
    debt += [f"func_{key}[{name}]={func[key]}>{LIMITS[key]}" for name, func in data["funcs"].items()
             for key in FUNC_KEYS if func[key] > LIMITS[key]]
    if data["wide_except"] > 0:
        debt.append(f"wide_except={data['wide_except']}")
    return debt

def total_violations(current: dict[str, Any]) -> int:
    """violations = 所有文件超限项之和（file_lines / 函数三指标 / wide_except 各算一条）。"""
    return sum(len(new_debt(data)) for data in current["files"].values())

def load_baseline(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR cannot read baseline {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if not (isinstance(data, dict) and isinstance(data.get("files"), dict)):
        print(f"ERROR invalid baseline structure: {path}", file=sys.stderr)
        raise SystemExit(2)
    return data

def compare_metric(reports: list[tuple[str, str]], path: str, label: str, value: int,
                   limit: int, base: int | None) -> None:
    """上限判红绿（NEW/WORSE），基线判只降不升（GROWTH）；优于基线（历史债在还）不出声。"""
    if base is not None and value <= base:
        return
    if base is None and value <= limit:
        return
    kind = "GROWTH" if value <= limit else ("NEW" if base is None else "WORSE")
    tail = f"（仍在上限{limit}内，但比基线长）" if kind == "GROWTH" else ""
    reports.append((kind, f"{path}: {label}={value}>{base if kind == 'GROWTH' else limit}{tail}"))

def metric_rows(data: dict[str, Any], base: dict[str, Any]) -> list[tuple]:
    """一个文件的全部受检项：(label, 当前值, 上限, 基线值)；label 与历史报告逐字一致。"""
    base_funcs = base.get("funcs") if isinstance(base.get("funcs"), dict) else {}
    rows = [("file_lines", data["file_lines"], MAX_FILE_LINES, base.get("file_lines"))]
    for name in sorted(data["funcs"]):
        func, old = data["funcs"][name], base_funcs.get(name) or {}
        rows += [(f"{label}[{name}]", func[key], LIMITS[key], old.get(key)) for key, label in FUNC_METRICS]
    return rows + [("wide_except", data["wide_except"], 0, base.get("wide_except"))]

def compare(current: dict[str, Any], baseline: dict[str, Any] | None) -> list[tuple[str, str]]:
    reports: list[tuple[str, str]] = []
    base_files = {} if baseline is None else baseline["files"]
    for path in sorted(current["files"]):
        base = base_files.get(path)
        for row in metric_rows(current["files"][path], {} if base is None else base):
            compare_metric(reports, path, *row)
    return reports

def raised(path: str, data: dict[str, Any], base: dict[str, Any]) -> list[str]:
    out = [f"RAISED {path}: {label} {base.get(label)}->{data[label]}"
           for label in ("file_lines", "wide_except") if data[label] > int(base.get(label, 0))]
    base_funcs = base.get("funcs") if isinstance(base.get("funcs"), dict) else {}
    for name, func in data["funcs"].items():
        old = base_funcs.get(name)
        if old is None:
            if any(func[key] > LIMITS[key] for key in FUNC_KEYS):
                out.append(f"NEW-FUNC-DEBT {path}::{name} length={func['length']} "
                           f"nesting={func['nesting']} ccn={func['ccn']}")
            continue
        out.extend(f"RAISED {path}::{name} {key} {old.get(key)}->{func[key]}"
                   for key in FUNC_KEYS if func[key] > int(old.get(key, 0)))
    return out

def guard_record(current: dict[str, Any], previous: dict[str, Any] | None) -> list[str]:
    """--record 只许降不许升（基线只降不升）：NEW-PATH-DEBT / RAISED / TOTAL-RAISED 任一 ⇒ rc=2 不写盘。"""
    refusals: list[str] = []
    old_files = {} if previous is None else previous.get("files") or {}
    for path, data in current["files"].items():
        base = old_files.get(path)
        if base is None:
            debt = new_debt(data)
            if debt:
                refusals.append(f"NEW-PATH-DEBT {path}: " + ", ".join(debt))
        else:
            refusals.extend(raised(path, data, base))
    old_total = None if previous is None else (previous.get("debt_totals") or {}).get("violations")
    if old_total is not None and total_violations(current) > int(old_total):
        refusals.append(f"TOTAL-RAISED violations {old_total}->{total_violations(current)}")
    return refusals

def write_baseline(path: Path, current: dict[str, Any]) -> None:
    totals = {"violations": total_violations(current), "files": len(current["files"]),
              "wide_except_handlers": sum(d["wide_except"] for d in current["files"].values())}
    meta = {"recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "tool": Path(__file__).name, "thresholds": THRESHOLDS_SOURCE,
            "thresholds_sha256": THRESHOLDS_SHA256}
    body = {"files": current["files"], "debt_totals": totals, "meta": meta}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

def report_total(reports: list[tuple[str, str]], baseline: dict[str, Any] | None,
                 current_total: int, recording: bool) -> int:
    totals = None if baseline is None else baseline.get("debt_totals") or {}
    base_total = 0 if totals is None else int(totals.get("violations", len(baseline["files"])))
    old_total = None if totals is None else totals.get("violations")
    if not recording and old_total is not None and current_total > int(old_total):
        msg = f"violations {old_total}->{current_total}（总量只降不升）"
        reports.append(("TOTAL", msg))
        print(f"TOTAL-DEBT-UP {msg}")
    return base_total

def record_baseline(args: argparse.Namespace, current: dict[str, Any],
                    baseline: dict[str, Any] | None, current_total: int) -> int:
    if baseline is None and not args.init_baseline:
        print("REFUSED record: 基线不存在；首次入账需显式 --init-baseline（防一条命令洗绿）")
        return 2
    refusals = guard_record(current, baseline)
    if not refusals:
        write_baseline(args.baseline, current)
        print(f"RECORDED {args.baseline} debt={current_total}")
        return 0
    for line in refusals[:80]:
        print(f"REFUSE {line}")
    if len(refusals) > 80:
        print(f"REFUSE ... 另有 {len(refusals) - 80} 条未列（--record 已拒，基线文件未改动）")
    print(f"REFUSED record: {len(refusals)} 条上调/新债 ⇒ 基线未写盘")
    return 2

def main() -> int:
    args = parse_args()
    current = scan(args.root, args.exclude_dir, args.except_policy)
    baseline = None if args.no_baseline else load_baseline(args.baseline)
    reports = compare(current, baseline)
    for kind, message in reports:
        print(f"{kind} {message}")
    current_total = total_violations(current)
    base_total = report_total(reports, baseline, current_total, args.record)
    print(f"SUMMARY files={len(current['files'])} baseline={base_total} violations={current_total} new={len(reports)} thr={THRESHOLDS_SHA256[:8] or 'default'}")
    if args.except_policy == "reasoned":
        print("policy=reasoned")
    code = record_baseline(args, current, baseline, current_total) if args.record else 0
    if code:
        return code
    return 1 if reports else 0

if __name__ == "__main__":
    raise SystemExit(main())
