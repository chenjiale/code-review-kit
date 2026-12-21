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


def main() -> int:
    parser = argparse.ArgumentParser(description="收口台账巡检：哈希变了旧结论失效")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    args = parser.parse_args()

    if not args.ledger.exists():
        print(f"ERROR ledger not found: {args.ledger}", file=sys.stderr)
        return 2

    stale = 0
    checked = 0
    for line_no, line in enumerate(args.ledger.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        entries = record.get("files") or [{"file": record.get("file"), "sha256": record.get("sha256")}]
        for entry in entries:
            checked += 1
            path = Path(entry["file"])
            if not path.exists():
                stale += 1
                print(f"STALE missing {entry['file']} (ledger line {line_no})")
                continue
            current = sha256_file(path)
            if current != entry.get("sha256"):
                stale += 1
                print(f"STALE changed {entry['file']} ledger={str(entry.get('sha256'))[:8]} now={current[:8]}")

    print(f"SUMMARY checked={checked} stale={stale}")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
