#!/usr/bin/env python3
"""收口巡检 —— 每日巡检口径：哈希变了旧结论失效、按此判红。

读取收口台账 JSONL，逐条重算文件 sha256：
    - 记录里有 files[]（逐文件哈希）优先用它；
    - 否则用 file + sha256。
文件不存在或哈希不一致 => STALE（红），说明这条结论已失效。

退出码：0 全部有效；1 存在失效；2 台账不存在/不可读/空台账。
台账视为可信输入；绝对路径原样使用，相对路径限定在基准目录内。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

DEFAULT_LEDGER = Path(__file__).resolve().parent / "state" / "closeout.jsonl"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_entry_path(raw: str, ledger: Path, base_dir: Path | None = None) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    ledger_resolved = ledger.resolve()
    if base_dir is not None:
        base = base_dir.resolve()
    elif ledger_resolved.parent.name == "state":
        base = ledger_resolved.parent.parent.parent
    else:
        base = ledger_resolved.parent
    candidate = (base / path).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"path outside base dir: {raw}") from exc
    return candidate


def main() -> int:
    parser = argparse.ArgumentParser(description="收口台账巡检：哈希变了旧结论失效")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--base-dir", type=Path, default=None,
                        help="相对路径解析基准目录（默认：state 目录上两级，否则取台账目录）")
    args = parser.parse_args()

    if not args.ledger.exists():
        print(f"ERROR ledger not found: {args.ledger}", file=sys.stderr)
        return 2
    try:
        ledger_text = args.ledger.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ERROR cannot read ledger {args.ledger}: {exc}", file=sys.stderr)
        return 2

    stale = 0
    checked = 0
    for line_no, line in enumerate(ledger_text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            checked += 1
            stale += 1
            print(f"STALE invalid JSON (ledger line {line_no}): {exc}")
            continue
        if not isinstance(record, dict):
            checked += 1
            stale += 1
            print(f"STALE invalid record (ledger line {line_no})")
            continue
        raw_files = record.get("files")
        if raw_files is None:
            entries = [{"file": record.get("file"), "sha256": record.get("sha256")}]
        elif not isinstance(raw_files, list):
            checked += 1
            stale += 1
            print(f"STALE invalid files field (ledger line {line_no})")
            continue
        elif not raw_files:
            checked += 1
            stale += 1
            print(f"STALE empty files list (ledger line {line_no})")
            continue
        else:
            entries = raw_files
        for entry in entries:
            checked += 1
            raw_file = entry.get("file") if isinstance(entry, dict) else None
            if not isinstance(raw_file, str) or not raw_file.strip():
                stale += 1
                print(f"STALE invalid entry (ledger line {line_no})")
                continue
            raw_file = raw_file.strip()
            try:
                path = resolve_entry_path(str(raw_file), args.ledger, args.base_dir)
            except (OSError, RuntimeError, ValueError) as exc:
                stale += 1
                print(f"STALE invalid path {raw_file} (ledger line {line_no}): {type(exc).__name__}")
                continue
            if not path.exists():
                stale += 1
                print(f"STALE missing {raw_file} (ledger line {line_no})")
                continue
            if not path.is_file():
                stale += 1
                print(f"STALE not a file {raw_file} (ledger line {line_no})")
                continue
            try:
                current = sha256_file(path)
            except OSError as exc:
                stale += 1
                print(f"STALE unreadable {raw_file}: {type(exc).__name__} (ledger line {line_no})")
                continue
            expected = entry.get("sha256")
            expected_norm = expected.strip().lower() if isinstance(expected, str) else ""
            if not expected_norm or current != expected_norm:
                stale += 1
                print(f"STALE changed {raw_file} ledger={str(expected)[:8]} now={current[:8]} (ledger line {line_no})")

    if checked == 0:
        print(f"ERROR empty ledger: {args.ledger}", file=sys.stderr)
        return 2
    print(f"SUMMARY checked={checked} stale={stale}")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
