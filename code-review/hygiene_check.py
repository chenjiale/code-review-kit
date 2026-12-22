#!/usr/bin/env python3
"""机械规则：AST + 正则，零模型成本，只报已知形态。

契约对齐（CM-47）：机械规则先过、只报已知形态。本实现覆盖可确定的形态：
    H001 bare-except          异常吞没（裸 except）
    H002 swallowed-exception  异常吞没（handler 只 pass/continue/...）
    H003 fail-open            fail-open（handler return True / 1）
    H004 hardcoded-secret     硬编码凭据
    H005 mutable-default      可变默认参数（共享状态 / 空值）
    H006 eval-exec            eval/exec 动态执行
    H007 shell-true           subprocess shell=True
    H008 none-compare         == None / != None（空值）

竞态（TOCTOU 等）静态判定不可靠，本实现不强行猜测：宁可不报，不制造假阳性。
每条命中都带 file:line 与代码原文（补齐 CM-47 已知短板：机械臂缺行级定位）。

退出码：0 无命中（或 --baseline 非 --strict）；1 无基线时有命中 / --strict 且有新增；2 用法 / 读文件错误。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|api[_-]?key|apikey|access[_-]?key|token)"
    r"\s*[:=]\s*[\"'][^\"']{4,}[\"']"
)


def relpath(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def finding_key(rel: str, rule: str, code: str) -> str:
    digest = hashlib.sha256(f"{rule}\0{code.strip()}".encode("utf-8")).hexdigest()[:16]
    return f"{rel}::{rule}::{digest}"


def emit(out: list[dict], lines: list[str], rel: str, line: int, rule: str, message: str) -> None:
    code = lines[line - 1].strip() if 0 < line <= len(lines) else ""
    key_code = re.sub(r"[\"'][^\"']*[\"']", "\"***\"", code) if rule == "H004" else code
    out.append({"file": rel, "line": int(line), "rule": rule, "message": message,
                "code": code, "key": finding_key(rel, rule, key_code)})


def is_swallowed(handler: ast.ExceptHandler) -> bool:
    for stmt in handler.body:
        if isinstance(stmt, (ast.Pass, ast.Continue, ast.Break)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        return False
    return True


def is_fail_open(handler: ast.ExceptHandler) -> bool:
    for stmt in handler.body:
        if isinstance(stmt, ast.Return):
            if isinstance(stmt.value, ast.Constant):
                return stmt.value.value is True or stmt.value.value == 1
            return False
        if isinstance(stmt, ast.Raise):
            return False
    return False


def check_secrets(lines: list[str], out: list[dict], rel: str) -> None:
    for lineno, text in enumerate(lines, start=1):
        match = SECRET_RE.search(text)
        if not match:
            continue
        snippet = match.group(0)
        if "YOUR_" not in snippet and "example" not in snippet.lower():
            emit(out, lines, rel, lineno, "H004", "hardcoded secret-like assignment")


def check_except(node: ast.ExceptHandler, out: list[dict], lines: list[str], rel: str) -> None:
    if node.type is None:
        emit(out, lines, rel, node.lineno, "H001", "bare except")
    if is_swallowed(node):
        emit(out, lines, rel, node.lineno, "H002", "exception swallowed (handler only pass/continue)")
    if is_fail_open(node):
        emit(out, lines, rel, node.lineno, "H003", "fail-open (exception handler returns truthy)")


def check_defaults(node, out: list[dict], lines: list[str], rel: str) -> None:
    defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
    name = getattr(node, "name", "<lambda>")
    for default in defaults:
        if isinstance(default, (ast.List, ast.Dict, ast.Set)):
            emit(out, lines, rel, default.lineno, "H005", f"mutable default in {name}()")
        elif isinstance(default, ast.Call) and isinstance(default.func, ast.Name) and default.func.id in ("list", "dict", "set"):
            emit(out, lines, rel, default.lineno, "H005", f"mutable default in {name}()")


def _is_subprocess_call(func) -> bool:
    if isinstance(func, ast.Attribute):
        return (isinstance(func.value, ast.Name) and func.value.id == "subprocess"
                and func.attr in ("run", "Popen", "call", "check_call", "check_output"))
    if isinstance(func, ast.Name):
        return func.id in ("run", "Popen", "call", "check_call", "check_output")
    return False


def check_call(node: ast.Call, out: list[dict], lines: list[str], rel: str) -> None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in ("eval", "exec"):
        emit(out, lines, rel, node.lineno, "H006", f"dynamic {func.id}()")
    if not _is_subprocess_call(func):
        return
    for kw in node.keywords:
        if kw.arg == "shell" and isinstance(kw.value, ast.Constant):
            value = kw.value.value
            if value is True or value == 1:
                emit(out, lines, rel, node.lineno, "H007", "subprocess shell=True")


def _is_none_constant(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def check_compare(node: ast.Compare, out: list[dict], lines: list[str], rel: str) -> None:
    operands = [node.left, *node.comparators]
    for index, op in enumerate(node.ops):
        if isinstance(op, (ast.Eq, ast.NotEq)) and (
            _is_none_constant(operands[index]) or _is_none_constant(operands[index + 1])
        ):
            hint = "is None" if isinstance(op, ast.Eq) else "is not None"
            emit(out, lines, rel, node.lineno, "H008", f"comparison to None (use `{hint}`)")
            break


NODE_CHECKS = (
    (ast.ExceptHandler, check_except),
    ((ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda), check_defaults),
    (ast.Call, check_call),
    (ast.Compare, check_compare),
)


def parse_source(source: str, path: Path):
    try:
        return ast.parse(source, filename=str(path)), None
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return None, exc


def scan_file(path: Path) -> list[dict]:
    source = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = [line.rstrip("\r") for line in source.split("\n")]
    rel = relpath(path)
    out: list[dict] = []
    check_secrets(lines, out, rel)
    tree, error = parse_source(source, path)
    if error is not None:
        emit(out, lines, rel, getattr(error, "lineno", 1) or 1, "H000", f"parse error: {error}")
        return out
    for node in ast.walk(tree):
        for node_type, checker in NODE_CHECKS:
            if isinstance(node, node_type):
                checker(node, out, lines, rel)
                break
    out.sort(key=lambda item: (item["line"], item["rule"]))
    counts: dict[str, int] = {}
    for item in out:
        base = item["key"]
        counts[base] = counts.get(base, 0) + 1
        if counts[base] > 1:
            item["key"] = f"{base}#{counts[base]}"
    return out


def load_baseline(path: Path, missing_ok: bool = False) -> set[str]:
    if not path.exists():
        if missing_ok:
            return set()
        print(f"ERROR baseline not found: {path}", file=sys.stderr)
        raise SystemExit(2)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ValueError("baseline JSON must be an object with a 'keys' list")
        return set(keys)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR cannot read baseline {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)


def write_baseline(path: Path, findings: list[dict]) -> None:
    payload = {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
               "tool": Path(__file__).name,
               "keys": sorted({item["key"] for item in findings if item.get("rule") != "H000"})}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="机械规则（已知形态），零模型成本")
    parser.add_argument("files", nargs="*", help="要检查的文件 / 目录")
    parser.add_argument("--baseline", type=Path, help="基线 JSON 路径")
    parser.add_argument("--record", action="store_true", help="把当前命中写成基线")
    parser.add_argument("--strict", action="store_true", help="有基线时只拦新增")
    args = parser.parse_args()

    if args.record and not args.baseline:
        print("ERROR --record requires --baseline", file=sys.stderr)
        return 2

    targets = [Path(p) for p in args.files] or [Path(".")]
    files: list[Path] = []
    skip_dirs = {"__pycache__", ".git", ".venv", "venv", "node_modules"}
    for target in targets:
        if target.is_dir():
            try:
                files.extend(sorted(p for p in target.rglob("*.py")
                                    if not any(part in skip_dirs for part in p.relative_to(target).parts)))
            except OSError as exc:
                print(f"ERROR cannot walk {target}: {exc}", file=sys.stderr)
                return 2
        elif target.exists():
            files.append(target)
        else:
            print(f"ERROR missing target: {target}", file=sys.stderr)
            return 2
    files = list(dict.fromkeys(files))

    findings: list[dict] = []
    for file_path in files:
        try:
            findings.extend(scan_file(file_path))
        except OSError as exc:
            print(f"ERROR cannot read {file_path}: {exc}", file=sys.stderr)
            return 2

    baseline = load_baseline(args.baseline, missing_ok=args.record) if args.baseline else None
    new = [f for f in findings if baseline is not None and f["key"] not in baseline]

    for item in findings:
        code_display = "***redacted***" if item["rule"] == "H004" else item["code"]
        print(f"{item['file']}:{item['line']}: {item['rule']}: {item['message']} | {code_display}")
    if baseline is not None:
        print(f"BASELINE new={len(new)}/total={len(findings)} baseline={len(baseline)}")
        for item in new:
            print(f"NEW {item['file']}:{item['line']}: {item['rule']}")

    if args.record and args.baseline:
        try:
            write_baseline(args.baseline, findings)
        except OSError as exc:
            print(f"ERROR cannot write baseline {args.baseline}: {exc}", file=sys.stderr)
            return 2
        recorded_keys = {item["key"] for item in findings if item.get("rule") != "H000"}
        print(f"RECORDED {args.baseline} keys={len(recorded_keys)}")
        new = []

    if baseline is not None:
        return 1 if (args.strict and new) else 0
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
