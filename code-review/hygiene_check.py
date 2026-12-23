#!/usr/bin/env python3
"""机械规则：Python AST + 正则 + 外部 ESLint/PMD adapter，零模型成本。

契约对齐（CM-47）：机械规则先过、只报已知形态。本实现覆盖可确定的形态：
    H001 bare-except          异常吞没（裸 except）
    H002 swallowed-exception  异常吞没（handler 只 pass/continue/...）
    H003 fail-open            fail-open（handler return True / 1）
    H004 hardcoded-secret     硬编码凭据
    H005 mutable-default      可变默认参数（共享状态 / 空值）
    H006 eval-exec            eval/exec 动态执行
    H007 shell-true           subprocess shell=True
    H008 none-compare         == None / != None（空值）

多语言支持（按文件后缀分发）：
    .py                        内置 Python AST + 正则规则
    .js/.jsx/.mjs/.cjs/.ts/.tsx  ESLint adapter（读取 `--format json` 输出）
    .java                      PMD adapter（读取 `-f json` 输出）

外部工具需要本机已安装：
    ESLint: 默认找项目 node_modules/eslint/bin/eslint.js 或 PATH 中的 eslint；
            可用 --eslint-bin/--eslint-config 指定
    PMD:    默认找 PATH 中的 pmd；可用 --pmd-bin/--pmd-ruleset 指定；
            规则集默认规则名 rulesets/java/quickstart.xml；自动识别 PMD 6/7 命令格式
外部工具缺失/配置错误/输出非法时返回退出码 2（fail-closed，不静默通过）。

竞态（TOCTOU 等）静态判定不可靠，本实现不强行猜测：宁可不报，不制造假阳性。
每条命中都带 file:line 与代码原文（补齐 CM-47 已知短板：机械臂缺行级定位）。

退出码：0 无命中（或 --baseline 非 --strict）；1 无基线时有命中 / --strict 且有新增；2 用法 / 读文件 / 外部工具错误。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|api[_-]?key|apikey|access[_-]?key|token)"
    r"\s*[:=]\s*[\"'][^\"']{4,}[\"']"
)

PYTHON_SUFFIXES = {".py"}
JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
JAVA_SUFFIXES = {".java"}
SUPPORTED_SUFFIXES = PYTHON_SUFFIXES | JS_SUFFIXES | JAVA_SUFFIXES
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules"}
DEFAULT_PMD_RULESET = "rulesets/java/quickstart.xml"
_PMD_MAJOR_CACHE: dict[tuple[str, ...], int] = {}


class ExternalToolError(RuntimeError):
    """外部机械工具（ESLint/PMD）调用或输出失败。"""


class ToolOptions:
    def __init__(self, eslint_bin: str | None = None, eslint_config: Path | None = None,
                 pmd_bin: str | None = None, pmd_ruleset: str | None = None,
                 timeout: float = 120.0) -> None:
        self.eslint_bin = eslint_bin
        self.eslint_config = eslint_config
        self.pmd_bin = pmd_bin
        self.pmd_ruleset = pmd_ruleset
        self.timeout = timeout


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


def _read_lines(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8-sig", errors="replace")
    return [line.rstrip("\r") for line in source.split("\n")]


def _finalize(out: list[dict]) -> list[dict]:
    out.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    counts: dict[str, int] = {}
    for item in out:
        base = item["key"]
        counts[base] = counts.get(base, 0) + 1
        if counts[base] > 1:
            item["key"] = f"{base}#{counts[base]}"
    return out


def scan_python(path: Path) -> list[dict]:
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
    return out


def _run_tool(cmd: list[str], timeout: float, label: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except FileNotFoundError as exc:
        raise ExternalToolError(f"{label} not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExternalToolError(f"{label} timed out after {timeout}s") from exc
    except OSError as exc:
        raise ExternalToolError(f"cannot run {label} ({cmd[0]}): {exc}") from exc


def _as_command_prefix(value: str, label: str) -> list[str]:
    path = Path(value)
    suffix = path.suffix.lower()
    if suffix in (".js", ".mjs", ".cjs"):
        node = shutil.which("node") or shutil.which("node.exe")
        if not node:
            raise ExternalToolError(f"node not found; cannot run {label} script: {path}")
        return [node, str(path)]
    if suffix == ".py":
        return [sys.executable, str(path)]
    return [str(path)]


def _find_local_eslint(target: Path) -> Path | None:
    seen: set[str] = set()
    bases = [target.resolve().parent, *target.resolve().parent.parents, Path.cwd().resolve()]
    for base in bases:
        key = str(base)
        if key in seen:
            continue
        seen.add(key)
        candidate = base / "node_modules" / "eslint" / "bin" / "eslint.js"
        if candidate.is_file():
            return candidate
    return None


def _resolve_eslint_prefix(target: Path, opts: ToolOptions) -> list[str]:
    if opts.eslint_bin:
        return _as_command_prefix(opts.eslint_bin, "eslint")
    local = _find_local_eslint(target)
    if local is not None:
        node = shutil.which("node") or shutil.which("node.exe")
        if not node:
            raise ExternalToolError(f"node not found; cannot run local eslint: {local}")
        return [node, str(local)]
    found = shutil.which("eslint")
    if found:
        return [found]
    raise ExternalToolError(
        "eslint not found; install ESLint (node_modules or PATH) or pass --eslint-bin"
    )


def _as_int(value, default: int = 1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def scan_eslint(path: Path, opts: ToolOptions) -> list[dict]:
    prefix = _resolve_eslint_prefix(path, opts)
    cmd = prefix + ["--format", "json", "--no-color"]
    if opts.eslint_config is not None:
        if not opts.eslint_config.exists():
            raise ExternalToolError(f"eslint config not found: {opts.eslint_config}")
        cmd.extend(["--config", str(opts.eslint_config)])
    cmd.append(str(path))
    proc = _run_tool(cmd, opts.timeout, "eslint")
    stdout = (proc.stdout or "").strip()
    if not stdout:
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"eslint produced no JSON (rc={proc.returncode}): {detail}")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"eslint returned invalid JSON (rc={proc.returncode}): {exc}; {detail}") from exc
    if not isinstance(data, list):
        raise ExternalToolError("eslint JSON output must be a list")
    lines = _read_lines(path)
    findings: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        file_path = item.get("filePath") or str(path)
        rel = relpath(Path(str(file_path)))
        messages = item.get("messages")
        if not isinstance(messages, list):
            continue
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            text = str(msg.get("message") or "").strip()
            if not text:
                continue
            rule_id = msg.get("ruleId")
            if rule_id is None and not msg.get("fatal") and "ignored" in text.lower():
                continue
            rule = f"ESLINT:{rule_id or 'parse-error'}"
            line = _as_int(msg.get("line"), 1)
            emit(findings, lines, rel, max(1, line), rule, text)
    if findings:
        return findings
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"eslint failed rc={proc.returncode}: {detail}")
    return findings


def _resolve_pmd_prefix(opts: ToolOptions) -> list[str]:
    if opts.pmd_bin:
        return _as_command_prefix(opts.pmd_bin, "pmd")
    found = shutil.which("pmd")
    if found:
        return [found]
    raise ExternalToolError("pmd not found; install PMD or pass --pmd-bin")


def _pmd_major(prefix: list[str], timeout: float) -> int:
    key = tuple(prefix)
    if key in _PMD_MAJOR_CACHE:
        return _PMD_MAJOR_CACHE[key]
    text = ""
    last_error = None
    for flag in ("--version", "-version"):
        try:
            proc = _run_tool(prefix + [flag], min(timeout, 30.0), "pmd")
        except ExternalToolError as exc:
            last_error = exc
            continue
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if combined.strip():
            text = combined
            break
    if not text and last_error is not None:
        _PMD_MAJOR_CACHE[key] = 7
    match = re.search(r"PMD\s+(\d+)", text, re.I) or re.search(r"(\d+)\.\d+", text)
    major = int(match.group(1)) if match else 7
    _PMD_MAJOR_CACHE[key] = major
    return major


def scan_pmd(path: Path, opts: ToolOptions) -> list[dict]:
    prefix = _resolve_pmd_prefix(opts)
    major = _pmd_major(prefix, opts.timeout)
    ruleset = opts.pmd_ruleset or DEFAULT_PMD_RULESET
    cmd = prefix + (["check"] if major >= 7 else [])
    cmd += ["-d", str(path), "-R", ruleset, "-f", "json"]
    if major >= 7:
        cmd.append("--no-cache")
    proc = _run_tool(cmd, opts.timeout, "pmd")
    stdout = (proc.stdout or "").strip()
    if not stdout:
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"pmd produced no JSON (rc={proc.returncode}): {detail}")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"pmd returned invalid JSON (rc={proc.returncode}): {exc}; {detail}") from exc
    entries = data.get("files") if isinstance(data, dict) else data
    if isinstance(data, dict) and data.get("processingErrors"):
        raise ExternalToolError(f"pmd processing errors: {str(data['processingErrors'])[:200]}")
    if not isinstance(entries, list):
        raise ExternalToolError("pmd JSON output must contain a files list")
    lines = _read_lines(path)
    findings: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        file_name = entry.get("filename") or str(path)
        rel = relpath(Path(str(file_name)))
        violations = entry.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if not isinstance(violation, dict):
                continue
            rule_id = str(violation.get("rule") or "unknown")
            text = str(violation.get("description") or rule_id).strip()
            line = max(1, _as_int(violation.get("beginline"), 1))
            emit(findings, lines, rel, line, f"PMD:{rule_id}", text)
    if findings:
        return findings
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:200]
        raise ExternalToolError(f"pmd failed rc={proc.returncode}: {detail}")
    return findings


def scan_file(path: Path, tools: ToolOptions | None = None) -> list[dict]:
    opts = tools or ToolOptions()
    suffix = path.suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        return _finalize(scan_python(path))
    if suffix in JS_SUFFIXES:
        return _finalize(scan_eslint(path, opts))
    if suffix in JAVA_SUFFIXES:
        return _finalize(scan_pmd(path, opts))
    supported = ", ".join(sorted(SUPPORTED_SUFFIXES))
    raise ExternalToolError(f"unsupported file type: {path} (supported: {supported})")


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


def collect_directory(target: Path) -> list[Path]:
    collected: list[Path] = []
    errors: list[OSError] = []

    def _onerror(error: OSError) -> None:
        errors.append(error)

    for root, dirs, names in os.walk(target, onerror=_onerror):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            path = Path(root) / name
            if path.suffix.lower() in SUPPORTED_SUFFIXES:
                collected.append(path)
    if errors:
        raise errors[0]
    return collected


def main() -> int:
    parser = argparse.ArgumentParser(description="机械规则（Python AST + ESLint/PMD adapter），零模型成本")
    parser.add_argument("files", nargs="*", help="要检查的文件 / 目录")
    parser.add_argument("--baseline", type=Path, help="基线 JSON 路径")
    parser.add_argument("--record", action="store_true", help="把当前命中写成基线")
    parser.add_argument("--strict", action="store_true", help="有基线时只拦新增")
    parser.add_argument("--eslint-bin", default=None, help="ESLint 可执行文件/JS 脚本路径")
    parser.add_argument("--eslint-config", type=Path, default=None, help="ESLint 配置文件路径")
    parser.add_argument("--pmd-bin", default=None, help="PMD 可执行文件路径")
    parser.add_argument("--pmd-ruleset", default=None,
                        help=f"PMD 规则集路径/名称（默认 {DEFAULT_PMD_RULESET}）")
    parser.add_argument("--external-timeout", type=float, default=120.0,
                        help="单个外部工具调用超时秒数（默认 120）")
    args = parser.parse_args()

    if args.record and not args.baseline:
        print("ERROR --record requires --baseline", file=sys.stderr)
        return 2

    tools = ToolOptions(
        eslint_bin=args.eslint_bin,
        eslint_config=args.eslint_config,
        pmd_bin=args.pmd_bin,
        pmd_ruleset=args.pmd_ruleset,
        timeout=args.external_timeout,
    )
    targets = [Path(p) for p in args.files] or [Path(".")]
    files: list[Path] = []
    for target in targets:
        if target.is_dir():
            try:
                files.extend(sorted(collect_directory(target)))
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
            findings.extend(scan_file(file_path, tools))
        except ExternalToolError as exc:
            print(f"ERROR {file_path}: {exc}", file=sys.stderr)
            return 2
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
