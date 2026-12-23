# code-review —— 按 CM-47 契约实现的代码审查流水线

从 `hermes-capability-forest` 的 CM-47「代码审查流水线」与配套技术报告提炼，按它公开的
**实现规格**重写的一份**等价实现**。核心不是「多抓 bug」，而是**审完能查**：每条结论都绑
`sha256`、有产物、有台账，文件一改旧结论自动失效。

> 原始三个脚本（`code-review-runner.py` / `code_hygiene_check.py` / `quality_personal_gate.py`）
> 属私有部署，公开仓核不到；本目录是按契约重建的独立实现，不依赖原脚本。

## 这个方案在说什么

一句话：**它不管「怎么审代码」，只管「怎么证明你确实审过、而且结论没被造假或篡改」。**

它解决的是「假绿」：模型空返回/解析失败被当成通过、同模型自审还标独立复审、审查期间文件被改却还挂旧结论、人手工写台账「已通过」。对应证据链：

1. 审前算 `sha256`，审后再算一次，两次必须一致；
2. 每个模型的原始结论单独存成 artifact（解析失败也留 `.txt` 原文）；
3. 收口写一条 ledger（`state/closeout.jsonl`），绑定 sha、模型、产物路径、判定；
4. 文件以后改动，`inspect.py` 发现 sha 对不上，旧结论自动失效（`STALE`）。

不可改的契约三件套：输出 JSON 不变量（含 `security`/`logic` 则 `passed=false`、去重后上限 8 条）、五个 reason 码与短路顺序（`closeout_self_mark → same_model → no_artifacts → child_failed → sha_mismatch`）、`sha256(文件字节)` 前后各一次与去重键 `sha256("logic\0"+文本)[:16]`。**它不规定「代码好坏怎么判」**，那部分在可替换的 `rubric.md`；定位是「审查的公证处和流水线」，不是「审查的评委」。完整的逐文件说明和一次运行流程见仓库根目录 `README.md` 第 1–6 节。

## 核心词

| 词 | 意思 |
| --- | --- |
| 作者臂 / 评审臂 | 作者臂 = 先审模型；评审臂 = 换另一个模型独立重审 |
| artifact | 某模型对某文件的 JSON 结论（失败时 `.txt` 原文） |
| ledger | `state/closeout.jsonl`，一行一条记录，绑定 sha/模型/产物/判定 |
| `independent` | 五条门全过才为 `true`，否则 `false` + `independent_reason` |
| 机械臂 | AST/正则规则检查，不花模型成本 |
| baseline | 机械规则存量基线，`--strict` 只拦新增 |

## 目录

| 文件 | 作用 |
|---|---|
| `runner.py` | 四段流水线：多模型并行审 + 独立复审 + 五条门 + 收口台账 |
| `judge_independent.py` | 五条反刷绿门 + 五个 reason 码（契约核心） |
| `hygiene_check.py` | 机械规则（Python AST + 正则 + ESLint/PMD adapter），零模型成本，输出带 `file:line` |
| `inspect.py` | 收口巡检：哈希变了旧结论失效、按此判红 |
| `acceptance.py` | 契约等价性验收（三条命令 + 短路/去重/不变量 + 端到端） |
| `providers.py` | 模型 provider 抽象（OpenAI 兼容 + stub；可替换） |
| `rubric.md` | 可替换的审查清单（契约不管「怎么判好坏」，这里补） |
| `vendor/` | 结构闸参考实现（MIT，来自 capability 仓 `tools/quality_selfcheck.py`） |
| `samples/known_defects.py` | 已知缺陷样本（验收机械臂用） |
| `state/` | 台账与产物（运行时生成，已 gitignore） |

## 每个文件做什么（速览）

- **`hygiene_check.py`**：零模型机械臂，输出 `file:line` 与代码原文；支持 `--record` 建基线、`--strict` 只拦新增。按后缀分发：`.py` 内置 AST/正则 H001–H008；`.js/.jsx/.mjs/.cjs/.ts/.tsx` 走 ESLint `--format json`（规则前缀 `ESLINT:`）；`.java` 走 PMD `-f json`（规则前缀 `PMD:`）。外部工具缺失/配置错误/输出非法返回 `2`，可用 `--eslint-bin`、`--eslint-config`、`--pmd-bin`、`--pmd-ruleset`、`--external-timeout` 配置。
- **`runner.py`**：主流程：读文件算 `sha_before` → 作者臂并行审 → 独立评审臂复审 → 重算 `sha_after` → `judge_independent()` 判门 → 追加台账；解析失败/异常分别落 `no_artifacts`/`child_failed`，不静默通过。
- **`judge_independent.py`**：五条反刷绿门，按契约顺序短路；`--selftest` 覆盖 20 个边界，`--record` 可单独判一条。
- **`providers.py`**：解析 `provider/model` 到 `baseURL + apiKey + model_id`，走 OpenAI 兼容 HTTP 调用；失败统一 `ProviderError`；`stub` 用于验收。
- **`inspect.py`**：重算台账里文件的 sha256，比对一致返回 0，`STALE` 返回 1，台账不存在/不可读/为空返回 2。
- **`acceptance.py`**：stub 端到端自验收（当前 21 项），锁定契约不变量、短路顺序、去重上限、独立复审与巡检失效。
- **`rubric.md`**：可替换审查标准（logic/security/style/suggestion）。
- **`samples/known_defects.py`**：已知缺陷夹具，只给机械臂验收用。
- **`vendor/`**：MIT 第三方结构闸参考实现，不属于默认流水线。
- **`state/`**：运行时台账、产物、模型明细与归档。

## 一次运行怎么串起来

```
hygiene_check.py --strict（机械臂，只拦新增）
  → runner.py --files ... --independent-pass --reviewer-model ...
      每文件：读内容 → sha_before → 作者臂 artifact → 评审臂 artifact
      → sha_after → judge_independent() → 追加 closeout.jsonl
  → inspect.py --ledger ...（文件改了旧结论 STALE）
  → acceptance.py（契约自验收）
```

当前最终一轮对 6 个生产模块得到 6 条 `independent=true` 记录，`acceptance.py` 21/21，`inspect.py` 为 `checked=6 stale=0`。

## 快速开始

```bash
# 机械规则（零模型）
python code-review/hygiene_check.py path/to/file.py
python code-review/hygiene_check.py path/to/file.py --baseline code-review/state/hygiene_baseline.json --record
python code-review/hygiene_check.py path/to/file.py --baseline code-review/state/hygiene_baseline.json --strict

# 多语言机械规则（JS/TS -> ESLint，Java -> PMD）
python code-review/hygiene_check.py src \
  --eslint-config eslint.config.js --pmd-ruleset rulesets/java/quickstart.xml \
  --baseline code-review/state/hygiene_baseline.json --strict

# 完整审查（多模型并行 + 独立复审），provider 默认读 opencode 配置
python code-review/runner.py --files a.py,b.py --batch-size 1 \
  --models coding-plan/deepseek-v4-1-flash-261214 \
  --independent-pass --reviewer-model coding-plan/deepseek-v4-1-flash-economy-261214 \
  --topic EXP-1 --models-report code-review/state/models.json

# 巡检：哈希变了 -> STALE，rc=1
python code-review/inspect.py --ledger code-review/state/closeout.jsonl
```

## 契约对齐

**不可改的三件套**（改了就不是等价实现）：

1. **输出 JSON 不变量**：安全或逻辑项非空则 `passed=false`；去重后上限 8 条（`runner.normalize_verdict`）。
2. **五个 reason 码 + 短路顺序**：`closeout_self_mark` → `same_model` → `no_artifacts` → `child_failed` → `sha_mismatch`（`judge_independent.py`）。
3. **哈希与幂等口径**：`sha256(文件字节)` 审查前后各一次；发现去重键 `sha256("logic\0"+文本)[:16]`；失败尝试留痕 `attempted_artifacts`。

**可自由替换**：provider、存储路径、并发数、提示词 / 审查清单措辞。

**五条门**（全过才写 `independent: true`）：① 模型返回正文 ② 产物非空且可解析 JSON ③ 审查期间 sha256 未变 ④ 评审模型 ≠ 作者模型 ⑤ 收口路径不许自标（只有 runner 能写）。

## 等价性验收（三条命令）

```bash
# 1) 机械规则对已知缺陷样本必须非零退出
python code-review/hygiene_check.py code-review/samples/known_defects.py; echo rc=$?   # rc == 1

# 2) 同模型重跑必须被 same_model 挡住
python code-review/judge_independent.py --selftest        # 含 same_model 用例

# 3) 文件改动后必须出现 sha_mismatch
python code-review/acceptance.py                          # 含 stub 端到端，末行 SUMMARY pass=N fail=0
```

## 台账字段

`file, sha256, sha_before, sha_after, files[], topic, by, author_model, reviewer_model,
models_attempted, review_mode, independent, independent_reason, body_ok, child_failed,
artifacts[], attempted_artifacts[], min_reviewers, verdicts, ts`

要点：记录绑 `sha256`；`artifacts` 与 `attempted_artifacts` 分开存（失败尝试也留痕）；`files[]` 逐文件哈希供巡检用。

## 已知短板（照原文，不粉饰）

- 机械规则内置 Python AST 规则，并通过 adapter 接入 ESLint（JS/TS）与 PMD（Java）；使用前需本机安装对应工具/规则集，其他语言可再接 Semgrep 等（`rubric` 与模型审仍可复用）。
- 本机 coding-plan 实测可用：`deepseek-v4-1-flash` / `deepseek-v4-1-flash-economy` / `deepseek-v4-pro` / `ark-code-latest`；
  `glm-5-3-flash`、`glm-5-4` 在完整文件 prompt 上可能 120s 读超时；`qwen3-32b`、`doubao-*` 在该 plan 返回 `UnsupportedModel`
  （换 plan / provider 即可，不影响契约）。
- 竞态（TOCTOU 等）静态判定不可靠，机械臂不做猜测。
- 审查标准（rubric）是默认值，质量取决于你替换成什么。
- 判定规则在部分类别有反向副作用，别把「命中数」当成「准确率」。

## Provenance

`vendor/quality_selfcheck.py` 与 `vendor/quality_thresholds.json` 来自
`hermes-capability-forest`（MIT License, Copyright (c) 2026 ohtokaah-sys），逐字节复制；
见 `vendor/NOTICE.md`。其余文件为按 CM-47 契约重写。
