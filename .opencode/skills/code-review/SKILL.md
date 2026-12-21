---
name: code-review
description: 按 CM-47 契约做代码审查——机械规则→多模型并行→独立复审（五条反刷绿门）→收口绑 sha256 台账。用在"审完要能回查、文件一改旧结论失效"的场景。
---

# 代码审查（CM-47 契约实现）

本 skill 指向项目内 `code-review/` 的实现。目标不是多抓 bug，是**审完能查**：结论绑
`sha256`、有产物、有台账；文件一改旧结论自动失效。

## 什么时候用

- 用户要求审查改动、跑代码审查、给某个文件出审查结论；
- 需要留下可回查的审查证据（谁审的、哪个模型、文件变没变、是不是假绿）。

## 流程（不要跳步）

1. **机械规则先过（零模型成本）**
   ```bash
   python code-review/hygiene_check.py <file> --baseline code-review/state/hygiene_baseline.json --strict
   ```
   命中带 `file:line` 与代码原文；`--strict` 只拦新增，存量只记录。

2. **多模型并行审 + 独立复审（收口台账）**
   ```bash
   python code-review/runner.py --files <a.py,b.py> --batch-size 1 \
     --models coding-plan/deepseek-v4-1-flash-261214,coding-plan/glm-5-3-flash-260828 \
     --independent-pass --reviewer-model coding-plan/glm-5-3-flash-260828 \
     --topic <主题> --models-report code-review/state/models.json
   ```
   评审模型必须 ≠ 作者模型；同模型会被判 `same_model`，不计独立复审。

3. **巡检（可选，交付前）**
   ```bash
   python code-review/inspect.py --ledger code-review/state/closeout.jsonl
   ```
   哈希变了 → `STALE` 且 rc=1，旧结论作废。

## 契约红线（不可改）

- 输出 JSON 不变量：安全或逻辑项非空则 `passed=false`；去重后上限 8 条。
- 五个 reason 码与短路顺序：`closeout_self_mark` → `same_model` → `no_artifacts` → `child_failed` → `sha_mismatch`。
- 哈希口径：`sha256(文件字节)` 审查前后各一次；去重键 `sha256("logic\0"+文本)[:16]`。
- `independent: true` 只能由 `runner.py` 依据证据写，**禁止手工改台账**。

## 审查标准

`code-review/rubric.md` 是**可替换**的默认清单。换团队标准不影响契约可比性；但不要把它删掉。
模型返回不可解析 / 空正文时判 `no_artifacts`，不得降级为通过。

## 验收

```bash
python code-review/acceptance.py        # 末行 SUMMARY pass=N fail=0 才算契约对齐
```
