# code-review-kit —— CM-47 契约代码审查（独立工程）

一个自包含、可单独 git 管理的工程：代码审查实现 + opencode 接入（skill / command / agent）。
按 `hermes-capability-forest` CM-47「代码审查流水线」的公开实现规格重建，不依赖其私有脚本。

核心理念：**审完能查**。每条结论绑 `sha256`、有产物、有台账；文件一改旧结论自动失效。

## 结构

```
code-review-kit/
├─ .opencode/                      ← opencode 项目级接入
│  ├─ skills/code-review/SKILL.md
│  ├─ commands/review.md           → /review
│  └─ agents/reviewer-ds.md, reviewer-glm.md
└─ code-review/                    ← 实现本体
   ├─ runner.py                   四段流水线 + 收口台账
   ├─ judge_independent.py        五条反刷绿门 + 五 reason 码
   ├─ hygiene_check.py            机械规则（AST+正则）
   ├─ inspect.py                  巡检：哈希变了→红
   ├─ acceptance.py               契约等价性验收
   ├─ providers.py                模型 provider（可替换）
   ├─ rubric.md                   可替换的审查标准
   ├─ vendor/                     结构闸参考实现（MIT，见 NOTICE）
   └─ samples/known_defects.py
```

## 怎么用

**方式一：把本工程当作 opencode 工作目录**

在本目录运行 opencode，项目级 `.opencode/` 会被自动发现，可直接用 `/review <文件>` 或让 agent 加载 `code-review` 技能。

**方式二：复制到别的项目**

把 `.opencode/` 与 `code-review/` 一起复制到目标项目根目录即可；skill 里的路径都是相对项目根的 `code-review/...`。

**命令行**

```bash
python code-review/acceptance.py          # 契约验收，末行 SUMMARY pass=N fail=0

python code-review/hygiene_check.py <file> --baseline code-review/state/hygiene_baseline.json --strict

python code-review/runner.py --files <a.py> --batch-size 1 \
  --models coding-plan/deepseek-v4-1-flash-261214,coding-plan/glm-5-3-flash-260828 \
  --independent-pass --reviewer-model coding-plan/glm-5-3-flash-260828 --topic review

python code-review/inspect.py --ledger code-review/state/closeout.jsonl
```

## 契约三件套（不可改）

1. 输出 JSON 不变量：安全或逻辑项非空 → `passed=false`；去重后上限 8 条。
2. 五个 reason 码 + 短路顺序：`closeout_self_mark → same_model → no_artifacts → child_failed → sha_mismatch`。
3. 哈希/幂等：`sha256(文件字节)` 审查前后各一次；去重键 `sha256("logic\0"+文本)[:16]`；失败尝试留 `attempted_artifacts`。

**可替换**：provider、存储路径、并发数、提示词 / `rubric.md`。

## 注意

- 模型 ID 是本机 coding plan 的（`deepseek-v4-1-flash` / `glm-5-3-flash`）；换环境时改 `.opencode/agents/*.md` 与命令示例。
- 机械规则只覆盖 Python AST；JS/Java 需接 ESLint / PMD / Semgrep。
- `code-review/state/`（台账与产物）被 gitignore，不入库。
- `vendor/` 为 MIT 第三方参考实现，来源与 sha 见 `vendor/NOTICE.md`。
