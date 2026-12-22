#!/usr/bin/env python3
"""五条反刷绿门 —— CM-47「实现规格」契约的等价实现。

契约（不可改的三件套之一）：reason 码与短路顺序
    closeout_self_mark -> same_model -> no_artifacts -> child_failed -> sha_mismatch
五条全过才允许返回 independent=True。

输入 record 字段（由 runner 填充，也可单独用于验收）：
    by               收口路径身份，只有 "runner" / "code-review-runner" 视为非自标
    self_marked      是否手工盖章，True 直接判 closeout_self_mark
    author_model     作者模型
    reviewer_model   评审模型
    body_ok          模型确实返回正文（非空、非截断）
    artifacts        非空、可解析为 JSON 的产物路径列表
    child_failed     模型调用 / 子进程失败
    sha_before/sha_after  审查前后文件 sha256

用法：
    python judge_independent.py --record record.json     # 打印判定
    python judge_independent.py --selftest               # 自测（含缺字段/坏产物等边界）
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

REASON_CODES = (
    "closeout_self_mark",
    "same_model",
    "no_artifacts",
    "child_failed",
    "sha_mismatch",
)
INDEPENDENT_WRITERS = ("runner", "code-review-runner")
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024


def _is_self_marked(value) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off")
    return bool(value)


def _model_key(value) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _valid_sha(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdefABCDEF" for c in value)


def _valid_artifacts(artifacts) -> bool:
    if not isinstance(artifacts, list) or not artifacts:
        return False
    for item in artifacts:
        if not isinstance(item, str) or not item:
            return False
        path = Path(item)
        try:
            if path.is_symlink():
                return False
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_BYTES:
                    return False
                raw_bytes = handle.read(MAX_ARTIFACT_BYTES + 1)
            if len(raw_bytes) > MAX_ARTIFACT_BYTES:
                return False
            data = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, ValueError, TypeError, RecursionError):
            return False
        if not isinstance(data, dict):
            return False
    return True


def judge_independent(record: dict) -> tuple[bool, str | None]:
    """五条门按契约顺序短路，返回 (independent, reason)。"""
    if not isinstance(record, dict):
        return False, "closeout_self_mark"
    # 1) 收口路径不许自标：independent=true 只能由持有真实证据的 runner 写
    if _is_self_marked(record.get("self_marked")) or record.get("by") not in INDEPENDENT_WRITERS:
        return False, "closeout_self_mark"
    # 2) 评审模型 ≠ 作者模型（作者/评审缺失时无法证明不同，fail-closed）
    author = _model_key(record.get("author_model"))
    reviewer = _model_key(record.get("reviewer_model"))
    if not author or not reviewer or author == reviewer:
        return False, "same_model"
    # 3) 正文非空 + 产物非空且可解析为 JSON（缺评审产物同样判 no_artifacts）
    if (record.get("body_ok") is not True
            or not _valid_artifacts(record.get("artifacts"))):
        return False, "no_artifacts"
    # 4) 子进程 / 模型调用失败（字段缺失按 fail-closed 处理）
    if record.get("child_failed") is not False:
        return False, "child_failed"
    # 5) 审查期间文件 sha256 未变（字段缺失/类型不符按 fail-closed 处理）
    sha_before = record.get("sha_before")
    sha_after = record.get("sha_after")
    if (not _valid_sha(sha_before) or not _valid_sha(sha_after)
            or sha_before.lower() != sha_after.lower()):
        return False, "sha_mismatch"
    return True, None


def _valid_record(artifact: str) -> dict:
    return {
        "by": "runner",
        "author_model": "model-a",
        "reviewer_model": "model-b",
        "body_ok": True,
        "artifacts": [artifact],
        "child_failed": False,
        "sha_before": "a" * 64,
        "sha_after": "a" * 64,
    }


def selftest() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        art = Path(tmp) / "a.json"
        art.write_text('{"passed": true, "findings": []}', encoding="utf-8")
        bad_art = Path(tmp) / "bad.json"
        bad_art.write_text("not json", encoding="utf-8")
        valid = _valid_record(str(art))
        cases = [
            ("five_gates_pass", valid, True, None),
            ("same_model", {**valid, "reviewer_model": "model-a"}, False, "same_model"),
            ("missing_author_model", {**valid, "author_model": None}, False, "same_model"),
            ("missing_reviewer_model", {**valid, "reviewer_model": None}, False, "same_model"),
            ("sha_mismatch", {**valid, "sha_after": "b" * 64}, False, "sha_mismatch"),
            ("short_sha_rejected", {**valid, "sha_before": "deadbeef", "sha_after": "deadbeef"},
             False, "sha_mismatch"),
            ("missing_sha", {**valid, "sha_before": None, "sha_after": None}, False, "sha_mismatch"),
            ("no_artifacts", {**valid, "artifacts": []}, False, "no_artifacts"),
            ("missing_artifact_file", {**valid, "artifacts": [str(Path(tmp) / "missing.json")]},
             False, "no_artifacts"),
            ("unparseable_artifact", {**valid, "artifacts": [str(bad_art)]}, False, "no_artifacts"),
            ("child_failed", {**valid, "child_failed": True}, False, "child_failed"),
            ("missing_child_failed", {k: v for k, v in valid.items() if k != "child_failed"},
             False, "child_failed"),
            ("body_ok_false", {**valid, "body_ok": False}, False, "no_artifacts"),
            ("self_mark", {**valid, "self_marked": True}, False, "closeout_self_mark"),
            ("self_mark_string", {**valid, "self_marked": "true"}, False, "closeout_self_mark"),
            ("by_not_runner", {**valid, "by": "someone"}, False, "closeout_self_mark"),
            (
                "short_circuit_self_mark_before_same_model",
                {**valid, "self_marked": True, "reviewer_model": "model-a"},
                False,
                "closeout_self_mark",
            ),
            (
                "short_circuit_same_model_before_no_artifacts",
                {**valid, "reviewer_model": "model-a", "artifacts": []},
                False,
                "same_model",
            ),
            (
                "short_circuit_no_artifacts_before_child_failed",
                {**valid, "artifacts": [], "child_failed": True},
                False,
                "no_artifacts",
            ),
            (
                "short_circuit_child_failed_before_sha_mismatch",
                {**valid, "child_failed": True, "sha_after": "b" * 64},
                False,
                "child_failed",
            ),
        ]
        failed = 0
        for name, record, want_independent, want_reason in cases:
            if want_reason is not None and want_reason not in REASON_CODES:
                print(f"FAIL {name}: unknown expected reason {want_reason}")
                failed += 1
                continue
            got_independent, got_reason = judge_independent(record)
            ok = got_independent == want_independent and got_reason == want_reason
            print(f"{'PASS' if ok else 'FAIL'} {name}: independent={got_independent} reason={got_reason}")
            failed += 0 if ok else 1
        print(f"SUMMARY pass={len(cases) - failed} fail={failed} of {len(cases)}")
        return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="CM-47 五条反刷绿门")
    parser.add_argument("--record", metavar="PATH", help="读取一条 record JSON 并判定")
    parser.add_argument("--selftest", action="store_true", help="跑内置自测")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    if args.record:
        try:
            record = json.loads(Path(args.record).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            print(f"ERROR cannot read record {args.record}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(record, dict):
            print(f"ERROR record must be a JSON object: {args.record}", file=sys.stderr)
            return 2
        independent, reason = judge_independent(record)
        print(json.dumps({"independent": independent, "reason": reason}, ensure_ascii=False))
        return 0 if independent else 2
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
