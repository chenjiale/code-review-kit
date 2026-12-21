#!/usr/bin/env python3
"""多模型并行审 + 独立复审 + 五条门 + 收口台账 —— CM-47 契约等价实现。

四段流水线（契约：CM-47）：
    1. 机械规则先过（可选 --hygiene-check，零模型成本，单独也可跑）
    2. 多模型并行审：--models 每个模型并发各审一遍，结论分文件存，不合成共识
    3. 独立复审：--independent-pass 时换另一路模型重审，五条门全过才记 independent
    4. 收口：结论绑 sha256，写 JSONL 台账；文件一改旧结论自动失效

契约三件套（不可改）：
    - 输出 JSON 不变量：安全或逻辑项非空则 passed=false；去重后上限 8 条
    - 五个 reason 码语义与短路顺序（见 judge_independent.py）
    - 哈希与幂等口径：sha256(文件字节) 前后各一次；去重键 sha256("logic\\0"+文本)[:16]
provider、存储路径、并发数、提示词措辞均可替换，不影响可比性。

用法示例：
    python runner.py --files a.py --batch-size 1 \
        --models coding-plan/deepseek-v4-1-flash-261214,coding-plan/qwen3-32b-20250429 \
        --independent-pass --reviewer-model coding-plan/qwen3-32b-20250429 \
        --topic EXP-1
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import providers  # noqa: E402
from judge_independent import judge_independent  # noqa: E402

MAX_FINDINGS = 8
CATEGORIES = ("logic", "security", "style", "suggestion")
DEFAULT_LEDGER = Path(__file__).resolve().parent / "state" / "closeout.jsonl"
DEFAULT_ARTIFACTS = Path(__file__).resolve().parent / "state" / "artifacts"
DEFAULT_RUBRIC = Path(__file__).resolve().parent / "rubric.md"
_IO_LOCK = threading.Lock()

OUTPUT_CONTRACT = """输出格式（严格 JSON，不要解释、不要 Markdown 代码块）：
{"passed": true | false,
 "findings": [{"category": "logic|security|style|suggestion", "file": "路径", "line": 1, "text": "一句话说明"}]}
规则：
- 只要存在 security 或 logic 类发现，passed 必须为 false；
- findings 去重后最多 8 条；
- 没有发现时 findings 为 []。"""


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _combined_digest(items: list[tuple[Path, bytes]]) -> str:
    digest = hashlib.sha256()
    for target, data in items:
        digest.update(f"# file: {target}\n".encode("utf-8"))
        digest.update(data)
        digest.update(b"\n\n")
    return digest.hexdigest()


def dedupe_key(text: str) -> str:
    """契约去重键：sha256("logic\\0" + 文本)[:16]。"""
    return hashlib.sha256(b"logic\0" + text.encode("utf-8")).hexdigest()[:16]


def normalize_verdict(raw: dict) -> dict:
    """强制输出 JSON 不变量（契约：安全或逻辑项非空则 passed=false、去重后上限 8 条）。"""
    passed = bool(raw.get("passed", True))
    findings: list[dict] = []
    seen: set[str] = set()
    for item in raw.get("findings", []) or []:
        if isinstance(item, str):
            category, text = "suggestion", item
            file_ref, line_ref = None, None
        elif isinstance(item, dict):
            raw_category = str(item.get("category") or "suggestion").strip().lower()
            category = raw_category if raw_category in CATEGORIES else "suggestion"
            text = str(item.get("text") or item.get("message") or "").strip()
            file_ref, line_ref = item.get("file"), item.get("line")
        else:
            continue
        if not text:
            continue
        key = dedupe_key(text)
        if key in seen:
            continue
        seen.add(key)
        findings.append({"category": category, "file": file_ref, "line": line_ref, "text": text})
    if any(f["category"] in ("logic", "security") for f in findings):
        passed = False
    return {"passed": passed, "findings": findings[:MAX_FINDINGS]}


def parse_verdict(text: str) -> dict | None:
    if not text or not text.strip():
        return None
    body = text.strip()
    fence = re.match(r"^```[a-zA-Z]*\s*", body)
    if fence:
        body = body[fence.end():]
    body = body.rsplit("```", 1)[0].strip() if "```" in body else body
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        raw = json.loads(body[start:end + 1])
    except json.JSONDecodeError:
        return None
    return normalize_verdict(raw) if isinstance(raw, dict) else None


def build_prompt(rubric: str, name: str, content: str) -> str:
    return (
        "你是只读代码审查员，只输出 JSON，不改文件。\n\n"
        + OUTPUT_CONTRACT
        + "\n\n审查清单：\n"
        + rubric.strip()
        + f"\n\n待审文件：{name}\n-----\n{content}\n-----\n"
    )


def assign_batches(targets: list[Path], batch_size: int) -> list[list[Path]]:
    if batch_size <= 1:
        return [[target] for target in targets]
    batches: list[list[Path]] = []
    current: list[Path] = []
    current_bytes = 0
    for target in targets:
        size = target.stat().st_size
        if current and current_bytes + size > batch_size:
            batches.append(current)
            current, current_bytes = [], 0
        current.append(target)
        current_bytes += size
    if current:
        batches.append(current)
    return batches


def sanitize(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:80]


def write_artifact(artifacts_dir: Path, topic: str, sha8: str, model: str, role: str,
                   parsed: dict | None, raw: str) -> Path:
    stem = f"{sanitize(topic)}.{sha8}.{sanitize(model)}.{role}"
    with _IO_LOCK:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        if parsed is not None:
            path = artifacts_dir / f"{stem}.json"
            path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            path = artifacts_dir / f"{stem}.txt"
            path.write_text(raw or "<empty>", encoding="utf-8")
    return path


def _invoke_provider(model: str, prompt: str, args) -> str:
    if args.provider == "stub":
        if args.stub_mutate:
            with _IO_LOCK:
                for target in args._stub_targets:
                    with open(target, "a", encoding="utf-8") as handle:
                        handle.write("\n# mutated by stub provider during review\n")
        return args.stub_response
    base_url, api_key, model_id, _provider = providers.resolve(model, args.base_url, args.api_key)
    return providers.call_model(base_url, api_key, model_id, prompt)


def _finish_arm(model: str, role: str, raw: str, args, sha8: str, artifacts_dir: Path,
                report: dict) -> tuple[dict | None, str]:
    report["raw"] = bool(raw and raw.strip())
    parsed = parse_verdict(raw)
    artifact = write_artifact(artifacts_dir, args.topic, sha8, model, role, parsed, raw)
    report["artifact"] = str(artifact)
    if parsed is None:
        report["error"] = "no_artifacts (unparseable/empty)"
    else:
        report["ok"] = True
    return parsed, str(artifact)


def run_arm(model: str, role: str, prompt: str, args, sha8: str, artifacts_dir: Path) -> dict:
    """跑一路模型，返回该臂的结果（verdict / report / artifact / child_failed）。"""
    started = time.time()
    report = {"model": model, "role": role, "ok": False, "error": None, "artifact": None}
    try:
        raw = _invoke_provider(model, prompt, args)
    # reason: any provider failure must become child_failed, never a silent pass
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["duration_ms"] = int((time.time() - started) * 1000)
        return {"model": model, "role": role, "verdict": None, "report": report,
                "artifact": None, "ok": False, "child_failed": True}
    parsed, artifact = _finish_arm(model, role, raw, args, sha8, artifacts_dir, report)
    report["duration_ms"] = int((time.time() - started) * 1000)
    return {"model": model, "role": role, "verdict": parsed, "report": report,
            "artifact": artifact, "ok": parsed is not None, "child_failed": False}


def review_batch(batch: list[Path], args) -> dict:
    contents = []
    raw_before = []
    file_hashes_before = []
    for target in batch:
        data = target.read_bytes()
        text = data.decode("utf-8", errors="replace")
        contents.append((target, text))
        raw_before.append((target, data))
        file_hashes_before.append(sha256_bytes(data))
    names = [p.name if len(batch) == 1 else str(p) for p in batch]
    combined = "\n\n".join(f"# file: {p}\n{text}" for p, text in contents)
    sha_before = _combined_digest(raw_before)
    sha8 = sha_before[:8]
    args._stub_targets = batch

    rubric = ""
    if args.rubric.exists():
        rubric = args.rubric.read_text(encoding="utf-8")
    prompt = build_prompt(rubric, ", ".join(names), combined)

    author_model = args.models[0]
    reviewer_model = None
    if args.independent_pass:
        reviewer_model = args.reviewer_model
        if not reviewer_model:
            reviewer_model = next((m for m in args.models if m != author_model), author_model)

    jobs = [(model, "author") for model in args.models]
    if args.independent_pass:
        jobs.append((reviewer_model, "reviewer"))

    def _run_job(job: tuple[str, str]) -> dict:
        model, role = job
        return run_arm(model, role, prompt, args, sha8, args.artifacts_dir)

    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        results = list(executor.map(_run_job, jobs))

    args.artifacts = [r["artifact"] for r in results if r["ok"] and r["artifact"]]
    args.attempted_artifacts = [r["artifact"] for r in results if not r["ok"] and r["artifact"]]
    args.arm_reports.extend(r["report"] for r in results)
    args.child_failed = any(r["child_failed"] for r in results)

    models_attempted = [model for model, _ in jobs]
    verdicts: dict[str, dict] = {}
    reviewer_verdict = None
    for result in results:
        if result["role"] == "author":
            if result["verdict"] is not None:
                verdicts[result["model"]] = result["verdict"]
        else:
            reviewer_verdict = result["verdict"]

    body_ok = bool(verdicts) if not args.independent_pass else reviewer_verdict is not None
    if args.independent_pass and reviewer_verdict is not None:
        verdict_key = reviewer_model if reviewer_model not in verdicts else f"{reviewer_model}#reviewer"
        verdicts[verdict_key] = reviewer_verdict

    # 重新取哈希：审查期间文件被改 -> 记录 sha_mismatch
    raw_after = []
    for target in batch:
        raw_after.append((target, target.read_bytes()))
    sha_after = _combined_digest(raw_after)

    file_hashes_after = [sha256_bytes(data) for _, data in raw_after]
    record: dict = {
        "file": ",".join(str(p) for p in batch) if len(batch) > 1 else str(batch[0]),
        "sha256": sha_after,
        "sha_before": sha_before,
        "sha_after": sha_after,
        "files": [
            {"file": str(p), "sha256": sha_after_file, "sha_before": sha_before_file}
            for p, sha_after_file, sha_before_file in zip(batch, file_hashes_after, file_hashes_before)
        ],
        "topic": args.topic,
        "by": "runner",
        "author_model": author_model,
        "reviewer_model": reviewer_model,
        "models_attempted": models_attempted,
        "review_mode": ("multi_model+independent" if args.independent_pass
                        else ("multi_model" if len(args.models) > 1 else "single")),
        "independent": False,
        "independent_reason": None,
        "body_ok": body_ok,
        "child_failed": args.child_failed,
        "artifacts": list(args.artifacts),
        "attempted_artifacts": list(args.attempted_artifacts),
        "min_reviewers": 2 if args.independent_pass else 1,
        "verdicts": {model: {"passed": v["passed"], "findings": len(v["findings"])} for model, v in verdicts.items()},
        "ts": now_iso(),
    }
    if args.hygiene_check:
        record["mechanical_rc"] = run_mechanical(batch, args.hygiene_check)
    if args.independent_pass:
        record["independent"], record["independent_reason"] = judge_independent(record)
    return record


def run_mechanical(batch: list[Path], script: Path) -> int | None:
    worst = 0
    for target in batch:
        try:
            proc = subprocess.run([sys.executable, str(script), str(target)],
                                  capture_output=True, text=True, timeout=120)
            worst = max(worst, proc.returncode)
        except (OSError, subprocess.TimeoutExpired):
            return None
    return worst


def append_ledger(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def write_models_report(path: Path, args, records: list[dict]) -> None:
    payload = {"topic": args.topic, "generated_at": now_iso(), "arms": args.arm_reports,
               "files": [r["file"] for r in records]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="CM-47 代码审查流水线（等价实现）")
    parser.add_argument("--files", required=True, help="逗号分隔的文件路径")
    parser.add_argument("--batch-size", type=int, default=1, help="每批字节阈值；1=逐文件（便于归因）")
    parser.add_argument("--models", required=True, help="作者臂，逗号分隔")
    parser.add_argument("--independent-pass", action="store_true", help="开启独立复审")
    parser.add_argument("--reviewer-model", default=None, help="评审模型；默认按作者反选")
    parser.add_argument("--topic", default="review", help="产物文件名前缀")
    parser.add_argument("--models-report", type=Path, default=None, help="模型调用明细输出")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER, help="收口台账 JSONL")
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS)
    parser.add_argument("--rubric", type=Path, default=DEFAULT_RUBRIC, help="可替换的审查清单")
    parser.add_argument("--hygiene-check", type=Path, default=None, help="机械规则脚本，跑一次并记账")
    parser.add_argument("--provider", choices=("openai", "stub"), default="openai")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--stub-response", default='{"passed": true, "findings": []}')
    parser.add_argument("--stub-mutate", action="store_true", help="stub 调用时改动目标文件（验收 sha_mismatch）")
    args = parser.parse_args()

    args.models = [m.strip() for m in args.models.split(",") if m.strip()]
    targets = [Path(p.strip()) for p in args.files.split(",") if p.strip()]
    if not args.models:
        print("ERROR empty --models", file=sys.stderr)
        return 2
    if not targets:
        print("ERROR empty --files", file=sys.stderr)
        return 2
    missing = [t for t in targets if not t.exists()]
    if missing:
        print(f"ERROR missing files: {missing}", file=sys.stderr)
        return 2

    args.arm_reports: list[dict] = []
    records: list[dict] = []
    for batch in assign_batches(targets, args.batch_size):
        record = review_batch(batch, args)
        append_ledger(args.ledger, record)
        records.append(record)
        status = "INDEPENDENT" if record["independent"] else f"NOT({record['independent_reason']})"
        print(f"RECORD file={record['file']} mode={record['review_mode']} {status} sha={record['sha256'][:8]}")

    if args.models_report:
        write_models_report(args.models_report, args, records)
    print(f"SUMMARY records={len(records)} ledger={args.ledger}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
