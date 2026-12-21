# NOTICE —— 本目录的第三方来源

`vendor/` 下文件不是本项目原创，逐字节复制自公开仓
`hermes-capability-forest`（https://github.com/ohtokaah-sys/hermes-capability-forest），
MIT License, Copyright (c) 2026 ohtokaah-sys（见 `vendor/LICENSE`）。

| 文件 | 上游路径 | 上游 sha256 | 状态 |
|---|---|---|---|
| `quality_selfcheck.py` | `tools/quality_selfcheck.py` | `DFBB99835C9CB51922ADC5046F566ECC42B543EAAF35EEA2C97093A22EBE6832` | vendored, unmodified |
| `quality_thresholds.json` | `tools/quality_thresholds.json` | `FCDF16470469AFB5FAF7BA73272CA009B4340E5403ADF8CCCA5005466A2D55B8` | vendored, unmodified |

用途：作为 CM-02 / CM-47 共用「结构闸」的参考实现（文件 ≤600 行、函数 ≤80 行、
嵌套 ≤4、圈复杂度 ≤15、`--record` 只降不升）。它不是代码审查流水线本身，
只是同一文档体系里被复用的结构阈值闸。

上游 NOTICE 说明其来源为 `DSH_kaah/xq_monitor/xd_audit/quality_selfcheck.py`（vendored, modified），
逻辑未改，只把路径与注释脱敏。本目录保持上游原样，不二次修改。
