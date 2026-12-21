---
description: 按 CM-47 契约审查文件/改动（机械规则 + 多模型并行 + 独立复审 + 收口台账）
---

按契约审查以下目标：$ARGUMENTS

1. 先跑机械规则（零模型）：
   `python code-review/hygiene_check.py <目标文件> --baseline code-review/state/hygiene_baseline.json --strict`
2. 再跑审查流水线（多模型并行 + 独立复审，收口绑 sha256）：
   `python code-review/runner.py --files <目标文件> --batch-size 1 --models coding-plan/deepseek-v4-1-flash-261214,coding-plan/glm-5-3-flash-260828 --independent-pass --reviewer-model coding-plan/glm-5-3-flash-260828 --topic review`
3. 最后汇总：贴出机械命中（带 file:line）、runner 的台账结论（independent / reason / sha），以及需要人判断的点。

约束：不要手工往台账写 `independent: true`；模型空返回或产物不可解析按 `no_artifacts` 处理，不得当作通过。审查标准见 `code-review/rubric.md`（可替换）。
