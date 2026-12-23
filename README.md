# code-review-kit —— CM-47 契约代码审查（独立工程）

一个自包含、可单独 git 管理的工程：代码审查实现 + opencode 接入（skill / command / agent）。
按 `hermes-capability-forest` CM-47「代码审查流水线」的公开实现规格重建，不依赖其私有脚本。

核心理念：**审完能查**。每条结论绑 `sha256`、有产物、有台账；文件一改旧结论自动失效。

## 一、这个方案（CM-47 契约）到底在说什么

一句话：**它不管「怎么审代码」，只管「怎么证明你确实审过、而且结论没被造假或篡改」。**

它要解决的是一类很常见的「假绿」（看起来通过、其实没审）：

- 模型调用失败或返回空，却被当成「没问题」；
- 模型返回的不是 JSON，程序解析失败后悄悄跳过；
- 同一个模型自己审自己，还标成「独立复审」；
- 审查过程中文件被改了，结论却还挂在旧文件上；
- 人手工往台账里写一句「已通过」。

所以方案定义了一条**证据链**：

1. 审之前对文件算一次 `sha256`，审完再算一次，两次必须一致；
2. 每个模型的原始结论单独存成产物文件（artifact），解析失败也要留 `.txt` 原文；
3. 最后写一条台账记录（ledger），绑上 sha、模型、产物路径、判定；
4. 文件以后一改，重新巡检时 sha 对不上，旧结论自动作废（`STALE`）。

它还规定了四件不可改的东西（「契约三件套」加验收）：

| 规定 | 内容 |
| --- | --- |
| 输出 JSON 不变量 | 有 `security` 或 `logic` 项时 `passed` 必须为 `false`；去重后最多 8 条 |
| 五个 reason 码 | `closeout_self_mark` → `same_model` → `no_artifacts` → `child_failed` → `sha_mismatch`，按这个顺序短路 |
| 哈希/幂等口径 | `sha256(文件字节)` 前后各一次；去重键 `sha256("logic\0"+文本)[:16]`；失败尝试也要留痕 |
| 验收三条命令 | 已知缺陷样本必须非零退出；同模型必须被 `same_model` 挡住；文件改动后必须出现 `sha_mismatch` |

**它明确不管「代码好坏怎么判」**——审查标准放在 `rubric.md`，是可替换的。所以这套东西的定位是「审查的公证处和流水线」，不是「审查的评委」。

## 二、核心词先对齐

| 词 | 意思 |
| --- | --- |
| 作者臂 / 评审臂 | 作者臂 = 先审的模型（可以多个）；评审臂 = 再换一个模型独立重审 |
| 产物 artifact | 某个模型对某个文件返回的 JSON 结论，按 topic + sha8 + 模型 + 角色分文件存；解析失败存 `.txt` 原文 |
| 台账 ledger | `state/closeout.jsonl`，一行一条 JSON 记录，绑定 sha、模型、产物、判定 |
| `independent` | 五条门全过才为 `true`；否则 `false` + `independent_reason` |
| 机械臂 | 不调模型、只用 AST/正则跑的规则检查，零成本 |
| baseline | 机械规则的存量基线，`--strict` 只拦「新增」，不拦存量 |

## 三、每个文件是干嘛的

### 1. `hygiene_check.py` —— 机械臂（零模型）

**作用**：不花模型钱，先把「已知形态」的坏味道扫一遍，输出带 `file:line` 和代码原文。

覆盖 8 条规则：

| 编号 | 查什么 |
| --- | --- |
| H001 | 裸 `except:` |
| H002 | 异常被吞（handler 里只有 `pass`/`continue`/`break`/`...` 等空操作） |
| H003 | fail-open（异常处理里 `return True` / `return 1`） |
| H004 | 硬编码凭据（`password = "..."` 这类正则，输出和基线 key 都做脱敏） |
| H005 | 可变默认参数（`def f(items=[])`、`lambda x=[]`） |
| H006 | `eval` / `exec` |
| H007 | `subprocess` 的 `shell=True` / `shell=1` |
| H008 | `== None` / `!= None` |

实现方式：`ast.parse` 遍历语法树（H001–H003、H005–H008），再按行跑正则（H004）。每条命中生成一个 `key = 文件::规则::代码文本哈希`。

按文件后缀分发到多语言 adapter（统一 finding 结构、输出格式和 baseline 口径）：

| 后缀 | 工具 | 规则前缀 | 默认调用 |
| --- | --- | --- | --- |
| `.py` | 内置 Python AST + 正则 | `H001`–`H008` | 无外部依赖 |
| `.js` / `.jsx` / `.mjs` / `.cjs` / `.ts` / `.tsx` | ESLint | `ESLINT:<ruleId>` | 优先项目 `node_modules/eslint/bin/eslint.js`，否则 PATH 中 `eslint` |
| `.java` | PMD（自动识别 6/7 命令格式） | `PMD:<rule>` | PATH 中 `pmd`，默认规则集 `rulesets/java/quickstart.xml` |

外部工具相关参数：

```bash
--eslint-bin <path>        # 指定 ESLint 可执行文件/JS 脚本
--eslint-config <path>     # 指定 ESLint 配置（如 eslint.config.js）
--pmd-bin <path>           # 指定 PMD 可执行文件
--pmd-ruleset <path|name>  # 指定 PMD 规则集文件或内置规则名
--external-timeout <sec>   # 单个外部工具调用超时，默认 120 秒
```

外部工具不存在、配置错误、超时、返回非法 JSON 或非预期退出码时统一返回 `2`（fail-closed），不会静默跳过。ESLint 用 `--format json --no-color` 读取 `messages[]`，PMD 用 `-f json` 读取 `files[].violations[]`，都会转成统一的 `file/line/rule/message/code/key`；目录扫描自动收集上述扩展名并跳过 `node_modules`、`.git`、`__pycache__`、`.venv`/`venv`。

两种模式：

- `--record`：把当前所有命中写成基线（首次可创建基线文件）；
- `--strict`：只把「不在基线里的新增」当失败（退出码 1）；`2` 表示用法/读文件/基线错误。

当前仓库里机械检查对 6 个生产模块 0 命中，`samples/known_defects.py` 的 8 条已知缺陷在基线中；`--strict` 结果为 `new=0`。

### 2. `runner.py` —— 总调度（四段流水线）

**作用**：整个审查的主程序。流程是：

1. **读文件 + 前后哈希**：读内容、算 `sha_before`（单文件用文件字节 sha256，多文件批次用组合摘要，逐文件哈希写入 `files[]`）；
2. **多模型作者臂**：对 `--models` 里每个模型各调一次，提示词 = 输出契约 + `rubric.md` + 文件内容（并声明文件内容是不可信数据）；
3. **独立复审**：`--independent-pass` 时用 `--reviewer-model` 再调一次，且 reviewer 不能被写成作者模型；
4. **收口**：重算 `sha_after`，组装 record，调 `judge_independent` 判是否独立，追加到 `closeout.jsonl`。

关键函数：

- `normalize_verdict()`：强制不变量——去重（`sha256("logic\0"+文本)[:16]`）、最多 8 条、有 logic/security 就把 `passed` 压成 `false`；重复文本保留更高严重级别；
- `parse_verdict()`：兼容 JSON 代码块，取第一个 `{` 到最后一个 `}` 解析 JSON；finding 文本里出现三反引号不会被误截断；解析失败返回 `None`；
- `write_artifact()`：解析成功写 `.json`，失败写 `.txt`（原文留痕），并清理同 stem 的另一种扩展名；
- `run_arm()`：调一个模型；provider 异常或产物写入失败会把 `child_failed` 置真，返回 `None`，绝不静默通过；解析失败则进入 `no_artifacts`；
- `review_batch()`：单个文件的完整流程（前后 sha、作者臂、评审臂、record）；
- `append_ledger()`：JSONL 追加；
- `run_mechanical()`：可选 `--hygiene-check`，跑一次机械脚本并把退出码记进 record。

产物文件名是 `topic + sha8 + model + role`（带安全归一化短哈希防冲突），所以每个模型每个角色互不覆盖；`verdicts` 里按模型名记录通过与否和条数，不合成「共识」。`--timeout` 控制单次模型请求/机械脚本超时，默认 600 秒。

### 3. `judge_independent.py` —— 五条反刷绿门

**作用**：给一条 record 判「这次独立复审成不成立」，返回 `(independent, reason)`。这是契约最核心的部分。

按顺序短路：

| 顺序 | 门 | 不满足时 reason |
| --- | --- | --- |
| 1 | `by` 必须是 `runner`/`code-review-runner`，且没有 `self_marked`（未知值按自标处理） | `closeout_self_mark` |
| 2 | 作者模型、评审模型都存在且归一化后不相等 | `same_model` |
| 3 | 有评审模型、`body_ok` 为 `True`、`artifacts` 非空且每个产物是受大小限制的普通文件并解析为 JSON 对象 | `no_artifacts` |
| 4 | 模型调用/子进程没有失败（`child_failed` 必须显式为 `False`） | `child_failed` |
| 5 | `sha_before == sha_after` 且都是 64 位十六进制 sha256 | `sha_mismatch` |
| 全过 | — | `(True, None)` |

另外带 `--selftest`（当前 20 个用例）和 `--record <json>`（单独判一条）。

### 4. `providers.py` —— 模型调用层（可替换）

**作用**：把「模型名」解析成「baseURL + apiKey + 真实模型 ID」，然后发 OpenAI 兼容的 `POST {baseURL}/chat/completions`。

凭据解析顺序：命令行 `--base-url/--api-key` → 环境变量 `CR_BASE_URL/CR_API_KEY` → `~/.config/opencode/opencode.json(c)` 里的 provider 配置（支持 JSONC 注释和 BOM）。

模型串写法：`coding-plan/deepseek-v4-1-flash-261214` 会拆成 provider 段和模型段。调用失败统一抛 `ProviderError`，让上层记成 `child_failed` 或 `no_artifacts`，不会变成「通过」。出于安全考虑默认不跟随重定向、拒绝非回环的明文 `http://`、限制响应体大小、校验 base URL 不含 query/fragment。

`--provider stub` 是给验收用的假模型，不走网络。

### 5. `inspect.py` —— 事后巡检

**作用**：拿台账里的每条记录，重新算当前文件的 sha256 去比对。

- 文件没了、路径越界、非法记录或哈希变了 → 打印 `STALE`，退出码 1；
- 全部一致 → 退出码 0；
- 台账不存在/不可读/为空 → 退出码 2。

这就是「文件一改，旧结论自动失效」的落地。当前最终台账巡检结果是 `checked=6 stale=0`。

### 6. `acceptance.py` —— 自验收（当前 21 项）

**作用**：证明这套实现和契约等价。它用 `stub` 假模型跑端到端，不花模型钱，检查：

- 机械臂对 `samples/known_defects.py` 必须返回 1 且命中 H004/H007；
- 同模型 → `same_model`；
- sha 变了/格式不对 → `sha_mismatch`；
- 五条门全过；
- 短路顺序（`self_mark` 先于 `same_model` 先于 `no_artifacts`，`child_failed` 先于 `sha_mismatch`）；
- `no_artifacts`、`body_ok`、`child_failed` 门；
- `logic`/`security` 非空 → `passed=false`；字符串 `"false"` 不误判为真；
- 相同文本去重成 1 条、最多 8 条；合法 JSON 里的三反引号保留；
- stub 端到端：`independent=true`、台账 sha 与文件一致；
- 改动文件后巡检判红；
- 审查期间文件被改（`--stub-mutate`）→ `sha_mismatch`。

当前 `SUMMARY pass=21 fail=0`。

### 7. `rubric.md` —— 审查标准（可替换）

**作用**：告诉模型「什么算问题」。分四类：`logic`、`security`、`style`、`suggestion`，并约定只报有证据的问题、给出 `file:line` 和一句话理由、没把握放 suggestion。它明确标了「可替换，不影响契约可比性」。

### 8. `samples/known_defects.py` —— 已知缺陷夹具

**作用**：故意写 8 种坏味道（裸 except、吞异常、fail-open、可变默认、eval、`== None`、`shell=True`、硬编码密钥），专门给 `acceptance.py` 验证「机械臂必须报出来」。不是运行代码。

### 9. `vendor/quality_selfcheck.py` + `quality_thresholds.json` —— 第三方参考实现

**作用**：从 `hermes-capability-forest` 逐字节复制的 MIT 代码（NOTICE 记了来源和 sha256）。它是另一套「结构闸」：文件 ≤600 行、函数 ≤80 行、嵌套 ≤4、圈复杂度 ≤15、宽 except 统计，以及「基线只降不升」的棘轮。它**不是**审查流水线的一部分，runner 默认不会调用它，留作参考和可选接入。

### 10. `.opencode/` —— 接入层（给人/agent 用）

| 文件 | 作用 |
| --- | --- |
| `commands/review.md` | `/review` 命令：告诉 agent 先跑机械臂、再跑 runner、最后汇总 |
| `skills/code-review/SKILL.md` | 技能说明：什么时候用、三步流程、契约红线 |
| `agents/reviewer-ds.md` / `reviewer-economy.md` | 两个只读审查子代理（禁 edit/shell，固定模型，只输出 JSON） |

注意：这两个 agent 是 opencode 交互式用法；`runner.py` 那条线是直接走 HTTP 调模型，两套入口共用同一份 `rubric.md`。

### 11. `state/` —— 运行时证据目录（gitignore）

存放 `closeout.jsonl` 台账、`artifacts/` 产物、`models.json` 模型调用明细、`review-report.md` 人工汇总和 `archive/` 历史轮次台账；重跑审查会生成新记录，旧文件哈希变化后旧记录可归档保留。

## 四、一次运行怎么串起来

```bash
# 1) 机械臂先过：存量在基线里，只拦新增
python code-review/hygiene_check.py code-review --baseline code-review/state/hygiene_baseline.json --strict

# 1b) 多语言机械臂（JS/TS 走 ESLint，Java 走 PMD，可分别指定配置/规则集）
python code-review/hygiene_check.py src \
  --eslint-config eslint.config.js --pmd-ruleset rulesets/java/quickstart.xml \
  --baseline code-review/state/hygiene_baseline.json --strict

# 2) 多模型并行审 + 独立复审（当前可用组合）
python code-review/runner.py --files code-review/a.py,code-review/b.py --batch-size 1 \
  --models coding-plan/deepseek-v4-1-flash-261214 \
  --independent-pass --reviewer-model coding-plan/deepseek-v4-1-flash-economy-261214 \
  --topic review --models-report code-review/state/models.json

# 3) 巡检：哈希变了 -> STALE，rc=1
python code-review/inspect.py --ledger code-review/state/closeout.jsonl

# 4) 验收流水线契约本身
python code-review/acceptance.py
```

实际展开就是：

```
runner.py 对每个文件：
  读内容 → sha_before
  → 作者臂调用 → 存 artifact
  → 独立评审臂调用 → 存 artifact
  → 重算 sha_after
  → judge_independent() 判 independent / reason
  → 追加 closeout.jsonl
```

如果模型超时或解析失败，会让对应臂失败并记入 `child_failed` / `no_artifacts`，不会静默通过；如果文件在审查期间变化，会由前后 sha 比对判 `sha_mismatch`。当前仓库最终一轮对 6 个生产模块得到 6 条 `independent=true` 记录，`acceptance.py` 21/21，`inspect.py` 为 `checked=6 stale=0`。

## 五、为什么代码里有那些看起来「多余」的防护

- **前后各算一次 sha**：防审查期间文件被改；
- **评审模型 ≠ 作者模型**：防自己审自己；reviewer 也不能混进作者模型列表；
- **产物按模型/角色分开存，失败也写 `.txt` 留痕**：方便回查，不丢证据；
- **`judge` 严格按顺序短路**：保证 reason 码唯一、可比较；
- **模型结果不合成「共识」**：保留每个模型的原始判定，避免把分歧藏起来；
- **`no_artifacts` 不算通过**：模型空返回/乱返回时，宁可判不通过；
- **机械规则用 baseline**：存量不挡路，新增必须处理；
- **提示词声明文件内容不可信 + 输出强校验**：降低提示注入和畸形 JSON 的影响；
- **`inspect` 巡检和 `acceptance` 自验收**：保证「旧结论会失效」和「契约本身没被改坏」。

## 六、和别的代码审查 skill 的区别

| 维度 | 常见代码审查 skill | 本工程（CM-47 契约实现） |
|---|---|---|
| 形态 | 主要是 prompt / 对话式审查，模型回答即结论 | 可执行流水线 + 文件台账 + 产物目录 + opencode 接入 |
| 目标 | 尽量多发现 bug、给修改建议 | 先保证**审完能查、可验证、不可假绿**，再谈发现质量 |
| 结论有效期 | 文件改了之后旧结论仍留在对话里，难以判断是否过期 | 结论绑定 `sha256`，`inspect.py` 自动把过期结论判 `STALE` |
| 独立性 | 通常单模型一次审查，或模型自审 | 多模型并行 + 独立复审门；同模型会被 `same_model` 拦住 |
| 失败处理 | 模型空返回/解析失败容易被忽略或降级 | 统一判 `no_artifacts` / `child_failed`，fail-closed，不得降级为通过 |
| 审查期间变更 | 很难发现 | 前后 `sha256` 比对，期间改动判 `sha_mismatch` |
| 机械规则 | 往往混在 prompt 里，成本高且不稳定 | 独立 AST + 正则脚本，零模型成本，baseline + strict 管存量/新增 |
| 输出约束 | 自由文本或弱 JSON 约定 | 结果 JSON 不变量强校验：含 logic/security 则 `passed=false`，去重后上限 8 条 |
| 可替换性 | 绑定具体模型/提示词 | provider、模型、存储路径、`rubric.md` 可替换；契约三件套固定 |
| 自验收 | 多依赖人工观察 | 有 `acceptance.py`、`judge_independent.py --selftest`、`inspect.py` 等契约验收 |
| 适用场景 | 日常快速问建议 | 交付证据、团队契约、审计回查、CI/门禁集成 |

> 它不是要替代 ESLint / PMD / Semgrep 等专业静态分析工具，也不是「模型越强越准」的审查提示词集合；它的核心价值是给 AI 审查加上**可执行的证据链和反刷绿门禁**，让审查结论可回查、可失效、可验收。

## 目录结构

```
code-review-kit/
├─ .opencode/                      ← opencode 项目级接入
│  ├─ skills/code-review/SKILL.md
│  ├─ commands/review.md           → /review
│  └─ agents/reviewer-ds.md, reviewer-economy.md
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
  --models coding-plan/deepseek-v4-1-flash-261214 \
  --independent-pass --reviewer-model coding-plan/deepseek-v4-1-flash-economy-261214 --topic review

python code-review/inspect.py --ledger code-review/state/closeout.jsonl
```

## 契约三件套（不可改）

1. 输出 JSON 不变量：安全或逻辑项非空 → `passed=false`；去重后上限 8 条。
2. 五个 reason 码 + 短路顺序：`closeout_self_mark → same_model → no_artifacts → child_failed → sha_mismatch`。
3. 哈希/幂等：`sha256(文件字节)` 审查前后各一次；去重键 `sha256("logic\0"+文本)[:16]`；失败尝试留 `attempted_artifacts`。

**可替换**：provider、存储路径、并发数、提示词 / `rubric.md`。

## 注意

- 模型 ID 是本机 coding plan 的（`deepseek-v4-1-flash` / `deepseek-v4-1-flash-economy`）；换环境时改 `.opencode/agents/*.md` 与命令示例。
- 机械规则内置 Python AST 规则，并通过 adapter 接入 ESLint（JS/TS）与 PMD（Java）；使用前需本机安装对应工具并配置规则集，其他语言可继续接 Semgrep 等。
- `code-review/state/`（台账与产物）被 gitignore，不入库。
- `vendor/` 为 MIT 第三方参考实现，来源与 sha 见 `vendor/NOTICE.md`。
