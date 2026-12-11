# 近岸服务船的轴承报警谱段和转速区间的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`search-bearing-alarms` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-bearing-index` | `edition`、`accepted` |
| 2 | `publish-bearing-index` | `edition`、`epoch` |
| 3 | `bind-vibration-exporter` | `generation` |
| 4 | `ingest-bearing-bands` | `recorded` |
| 5 | `bind-vibration-exporter` | `generation` |
| 6 | `ingest-bearing-bands` | `recorded` |
| 7 | `search-bearing-alarms` | `selected`、`epoch` |
| 8 | `record-bearing-review` | `recorded`、`item` |
| 9 | `ingest-bearing-bands` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `search-bearing-alarms` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `ingest-bearing-bands` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `search-bearing-alarms` | `selected` |
| 16 | `stage-bearing-index` | `edition` |
| 17 | `publish-bearing-index` | HTTP 409 |
| 18 | `mirror-search-query` | `unsafe`、`lost` |
| 19 | `publish-bearing-index` | `edition`、`epoch` |
| 20 | `ingest-bearing-bands` | HTTP 409 |
| 21 | `sample-outcomes` | 业务成功 |
