#!/usr/bin/env python3
"""收口巡检 —— 每日巡检口径：哈希变了旧结论失效、按此判红。

读取收口台账 JSONL，逐条重算文件 sha256：
    - 记录里有 files[]（逐文件哈希）优先用它；
    - 否则用 file + sha256。
文件不存在或哈希不一致 => STALE（红），说明这条结论已失效。

退出码：0 全部有效；1 存在失效；2 台账不存在。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

DEFAULT_LEDGER = Path(__file__).resolve().parent / "state" / "closeout.jsonl"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resolve_entry_path(raw: str, ledger: Path) -> Path:
    path = Path(raw)
    if path.is_absolute() or path.exists():
        return path
    for base in (ledger.parent, *ledger.parent.parents):
        candidate = base / path
        if candidate.exists():
            return candidate
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="收口台账巡检：哈希变了旧结论失效")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    args = parser.parse_args()

    if not args.ledger.exists():
        print(f"ERROR ledger not found: {args.ledger}", file=sys.stderr)
        return 2
    try:
        ledger_text = args.ledger.read_text(encoding="utf-8")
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
            print(f"ERROR invalid JSON in ledger line {line_no}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(record, dict):
            print(f"ERROR ledger line {line_no} is not a JSON object", file=sys.stderr)
            return 2
        entries = record.get("files") or [{"file": record.get("file"), "sha256": record.get("sha256")}]
        for entry in entries:
            checked += 1
            raw_file = entry.get("file") if isinstance(entry, dict) else None
            if not raw_file:
                stale += 1
                print(f"STALE invalid entry (ledger line {line_no})")
                continue
            path = resolve_entry_path(str(raw_file), args.ledger)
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

    print(f"SUMMARY checked={checked} stale={stale}")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
