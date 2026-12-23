#!/usr/bin/env python3
"""契约等价性验收 —— 三条命令 + 短路顺序 + 去重上限 + 输出不变量 + 端到端。

契约（CM-47「实现规格」）验收三条：
    1. 机械规则对已知缺陷样本必须非零退出
    2. 同模型重跑必须被 same_model 挡住
    3. 文件改动后必须出现 sha_mismatch

运行：python acceptance.py
退出码：0 = 全部 PASS；1 = 有 FAIL。
"""
from __future__ import annotations

import atexit
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402
from judge_independent import judge_independent  # noqa: E402

ROOT = Path(__file__).resolve().parent
PY = sys.executable

_ARTIFACT_DIR = tempfile.TemporaryDirectory()
atexit.register(_ARTIFACT_DIR.cleanup)
_VALID_ARTIFACT = Path(_ARTIFACT_DIR.name) / "a.json"
_VALID_ARTIFACT.write_text('{"passed": true, "findings": []}', encoding="utf-8")

_checks = 0
_failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global _checks, _failures
    _checks += 1
    if not ok:
        _failures += 1
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" :: {detail}" if detail else ""))


def base_record() -> dict:
    return {
        "by": "runner",
        "author_model": "model-a",
        "reviewer_model": "model-b",
        "body_ok": True,
        "artifacts": [str(_VALID_ARTIFACT)],  # 有效产物
        "child_failed": False,
        "sha_before": "a" * 64,
        "sha_after": "a" * 64,
    }


def run_cmd(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        return subprocess.CompletedProcess(cmd, 124, stdout=stdout, stderr=stderr)
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, stdout="", stderr=f"{type(exc).__name__}: {exc}")


def run_stub(directory: Path, mutate: bool) -> tuple[subprocess.CompletedProcess, Path, Path]:
    target = directory / "target.py"
    target.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    ledger = directory / "closeout.jsonl"
    artifacts = directory / "artifacts"
    cmd = [
        PY, str(ROOT / "runner.py"),
        "--files", str(target), "--batch-size", "1",
        "--models", "model-a", "--independent-pass", "--reviewer-model", "model-b",
        "--topic", "accept", "--ledger", str(ledger), "--artifacts-dir", str(artifacts),
        "--provider", "stub",
    ]
    if mutate:
        cmd.append("--stub-mutate")
    proc = run_cmd(cmd)
    return proc, target, ledger


def last_record(ledger: Path) -> dict | None:
    try:
        lines = [line for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError):
        return None
    if not lines:
        return None
    try:
        record = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def main() -> int:
    # 契约验收 1：机械规则对已知缺陷样本必须非零退出
    sample = ROOT / "samples" / "known_defects.py"
    proc = run_cmd([PY, str(ROOT / "hygiene_check.py"), str(sample)])
    check("mechanical_known_defect_nonzero",
          proc.returncode == 1 and "H004" in proc.stdout and "H007" in proc.stdout,
          f"rc={proc.returncode}, stdout_lines={len(proc.stdout.splitlines())}")

    # 契约验收 2：同模型重跑必须被 same_model 挡住
    record = {**base_record(), "reviewer_model": "model-a"}
    independent, reason = judge_independent(record)
    check("same_model_blocked", (independent, reason) == (False, "same_model"),
          f"got ({independent}, {reason})")

    # 契约验收 3：文件改动后必须出现 sha_mismatch
    record = {**base_record(), "sha_after": "b" * 64}
    independent, reason = judge_independent(record)
    check("sha_mismatch_blocked", (independent, reason) == (False, "sha_mismatch"),
          f"got ({independent}, {reason})")

    # 五条门全过
    independent, reason = judge_independent(base_record())
    check("five_gates_pass", (independent, reason) == (True, None), f"got ({independent}, {reason})")

    # 短路顺序：self_mark 先于 same_model；same_model 先于 no_artifacts
    record = {**base_record(), "self_marked": True, "reviewer_model": "model-a"}
    check("short_circuit_self_mark_first", judge_independent(record) == (False, "closeout_self_mark"))
    record = {**base_record(), "reviewer_model": "model-a", "artifacts": []}
    check("short_circuit_same_model_before_no_artifacts", judge_independent(record) == (False, "same_model"))

    # no_artifacts / child_failed
    check("no_artifacts_blocked", judge_independent({**base_record(), "artifacts": []}) == (False, "no_artifacts"))
    check("body_ok_blocked", judge_independent({**base_record(), "body_ok": False}) == (False, "no_artifacts"))
    check("child_failed_blocked", judge_independent({**base_record(), "child_failed": True}) == (False, "child_failed"))

    # 输出 JSON 不变量：安全或逻辑项非空 => passed=false
    verdict = runner.normalize_verdict({"passed": True, "findings": [{"category": "logic", "text": "bug"}]})
    check("invariant_passed_false_on_logic", verdict["passed"] is False, f"passed={verdict['passed']}")
    verdict = runner.normalize_verdict({"passed": True, "findings": [{"category": " Security ", "text": "leak"}]})
    check("invariant_passed_false_on_security", verdict["passed"] is False, f"passed={verdict['passed']}")
    verdict = runner.normalize_verdict({"passed": "false", "findings": []})
    check("invariant_passed_string_false", verdict["passed"] is False, f"passed={verdict['passed']}")
    parsed = runner.parse_verdict(
        '{"passed": false, "findings": [{"category": "suggestion", "text": "```"}]}'
    )
    check("parse_verdict_keeps_backticks",
          bool(parsed and parsed.get("findings"))
          and parsed["findings"][0].get("text") == "```")

    # 去重键 + 上限 8
    verdict = runner.normalize_verdict({"passed": True, "findings": [{"category": "suggestion", "text": "same"} for _ in range(12)]})
    check("dedupe_same_text_once", len(verdict["findings"]) == 1, f"n={len(verdict['findings'])}")
    verdict = runner.normalize_verdict({"passed": True, "findings": [{"category": "suggestion", "text": f"f{i}"} for i in range(10)]})
    check("dedupe_cap_eight", len(verdict["findings"]) == 8, f"n={len(verdict['findings'])}")

    # 多语言机械臂 adapter（用假 ESLint/PMD，不依赖本机工具）
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        js_file = directory / "a.js"
        js_file.write_text("eval(userInput);\n", encoding="utf-8")
        java_file = directory / "A.java"
        java_file.write_text(
            "class A {\n  void f() {\n    String ip = \"10.0.0.1\";\n  }\n}\n",
            encoding="utf-8",
        )
        fake_eslint = directory / "fake_eslint.py"
        fake_eslint.write_text(
            "import json, sys\n"
            "path = sys.argv[-1]\n"
            "print(json.dumps([{\"filePath\": path, \"messages\": ["
            "{\"ruleId\": \"no-eval\", \"severity\": 2, \"line\": 1, \"message\": \"eval is unsafe\"}]}]))\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        fake_pmd = directory / "fake_pmd.py"
        fake_pmd.write_text(
            "import json, sys\n"
            "if \"--version\" in sys.argv or \"-version\" in sys.argv:\n"
            "    print(\"PMD 7.0.0\")\n"
            "    raise SystemExit(0)\n"
            "path = sys.argv[sys.argv.index(\"-d\") + 1]\n"
            "print(json.dumps({\"files\": [{\"filename\": path, \"violations\": ["
            "{\"beginline\": 3, \"description\": \"hardcoded ip\", \"rule\": \"AvoidUsingHardCodedIP\"}]}]}))\n"
            "raise SystemExit(4)\n",
            encoding="utf-8",
        )
        adapter_cmd = [
            PY, str(ROOT / "hygiene_check.py"), str(js_file), str(java_file),
            "--eslint-bin", str(fake_eslint), "--pmd-bin", str(fake_pmd),
            "--external-timeout", "30",
        ]
        proc = run_cmd(adapter_cmd)
        check("mechanical_eslint_pmd_adapters",
              proc.returncode == 1
              and "ESLINT:no-eval" in proc.stdout
              and "PMD:AvoidUsingHardCodedIP" in proc.stdout,
              f"rc={proc.returncode}, stdout={proc.stdout.strip()[:160]}")
        baseline_file = directory / "adapter_baseline.json"
        rec = run_cmd(adapter_cmd + ["--baseline", str(baseline_file), "--record"])
        strict = run_cmd(adapter_cmd + ["--baseline", str(baseline_file), "--strict"])
        check("mechanical_adapter_baseline_strict",
              rec.returncode == 0 and strict.returncode == 0 and "new=0" in strict.stdout,
              f"record_rc={rec.returncode}, strict_rc={strict.returncode}")
        missing = run_cmd([PY, str(ROOT / "hygiene_check.py"), str(js_file),
                           "--eslint-bin", str(directory / "missing-eslint")])
        check("mechanical_missing_tool_rc2", missing.returncode == 2,
              f"rc={missing.returncode}")

    # 端到端（stub provider）：独立复审成立 + 哈希绑定
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        proc, target, ledger = run_stub(directory, mutate=False)
        ok = proc.returncode == 0 and ledger.exists()
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-1] if (proc.stderr or proc.stdout).strip() else ""
        check("e2e_stub_runner", ok, detail)
        if ok:
            record = last_record(ledger) or {}
            check("e2e_independent_true",
                  record.get("independent") is True
                  and "independent_reason" in record
                  and record.get("independent_reason") is None,
                  f"reason={record.get('independent_reason')}")
            files = record.get("files") or []
            check("e2e_ledger_sha_bound",
                  bool(files) and isinstance(files[0], dict)
                  and files[0].get("sha256") == runner.sha256_file(target))

            # 巡检：文件改动后旧结论失效判红
            target.write_text(target.read_text(encoding="utf-8") + "\n# changed after closeout\n", encoding="utf-8")
            patrol = run_cmd([PY, str(ROOT / "inspect.py"), "--ledger", str(ledger)])
            check("e2e_inspect_stale_after_change", patrol.returncode == 1 and "STALE changed" in patrol.stdout,
                  f"rc={patrol.returncode}")

    # 端到端（stub provider）：审查期间文件被改 => sha_mismatch
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        proc, _, ledger = run_stub(directory, mutate=True)
        ok = proc.returncode == 0 and ledger.exists()
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        check("e2e_stub_mutate_runner", ok, detail[-1] if detail else "")
        if ok:
            record = last_record(ledger) or {}
            check("e2e_sha_mismatch_reason",
                  record.get("independent") is False
                  and record.get("independent_reason") == "sha_mismatch",
                  f"reason={record.get('independent_reason')}")

    print(f"SUMMARY pass={_checks - _failures} fail={_failures} of {_checks}")
    return 0 if _failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
