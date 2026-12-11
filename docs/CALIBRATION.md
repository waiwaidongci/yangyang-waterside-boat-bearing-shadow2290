# 尾轴试台 · 标定谱复测

在既有振动诊断服务（同一套 SQLite、动作分发、CLI 与 HTTP）上新增的标定谱复测能力。
核心代码在 `service/domain/calibration_core.py`（纯规则与精确决策树）与
`service/domain/calibration.py`（持久化动作），便捷导入路径为 `service.calibration`。

## 业务口径

- 尾轴试台有 **8 条谱线**。读数单位是表上的“格”；标定卡功率单位统一为**细格**，噪底为零。
- 刻度 `scale` 表示“表上一格抵多少细格”：细表 `scale=1`，粗表 `scale=100`。
- 每块表（8 个谱线块 + 1 个总表块）**独立四舍五入（半数进一）**：
  `显示值 = floor(2*细格值/scale + 1) / 2` 的整数写法 `(2*p + scale) // (2*scale)`。
  谱线按各卡功率分别折算，总表按 8 条谱线功率之和独立折算。
- 一张卡能读出一帧，当且仅当 **8 条谱线折算值与帧上读数逐条相等，且总表折算值与帧总读数相等**。
- 只要有卡相符，该帧即可复测，诊断结论中的 `energy_anomaly` 置为 `false`
  （粗表八条都读 1、总表读 12 而朴素求和只有 8 的“能量异常”是独立舍入造成的）。
  没有任何卡相符时返回 `readings_mismatch`（读数不合）。

开篇算例：细表 `[142,149×7]`、总表 1185，与卡 `powers=[142,149×7]` 在 `scale=1` 下完全一致；
同一卡在 `scale=100` 下八条线都折算为 1、总和 1185 折算为 12，故**细、粗两档都认得它**。
粗表总读数为 13 时（要求总细格落在 1250–1349），八条线都为 1 时各卡总和至多 1192，
因此**一张卡也对不上**。

## 卡片与测点

- 一次开单最多 **8 张相符卡**、试台最多 **12 个测点**。
- 每张卡：`id`、`powers`（恰好 8 个非负整数细格功率）、`lamps`（每个测点的亮灭，
  `1/亮/on` 与 `0/灭/off` 均可）、`frequency`（过去一百次试车出现次数，0–100）。
- 测点顺序取请求顶层 `points`；缺省时按各卡灯图首次出现顺序并集。
- 卡可随开单内联提交，也可先用 `register-calibration-cards` 入库，再用 `card_ids` 引用。

## 开单判定（四种结果）

`create-calibration-retest-order`（或只读预览 `calibration-retest-preview`）返回
`outcome`：

| outcome | 含义 | 处理 |
| --- | --- | --- |
| `mismatch` | 没有卡能读出这组数 | 开单动作返回 HTTP 422 `readings_mismatch`（`details` 含帧与空匹配）；预览返回 200 |
| `direct` | 恰好一张卡相符 | 直接认卡，订单 `status=completed`、`identified_card` 为该卡，0 次接线 |
| `unworkable` | 多卡相符，但测点无法在 `max_wirings` 限次内分清 | 422 `retest_unworkable`，`details.reason` 为 `cards_are_not_distinguishable_by_the_points` 或 `wiring_limit_too_small`（附 `min_max_depth`） |
| `issued` | 可在限次内分清 | 开出复测单，`status=open`，给出决策树与预计指标 |

轮机长的硬限次字段为 `max_wirings`（别名 `limit_wirings`/`max_connections`，1–100，缺省 12）。

## 复测单与两人目标

服务对相符卡集合做**精确**的子集动态规划，枚举全部非支配二叉判定树
（每个内部节点接一个测点，亮/灭各走一支，叶子认定一张卡），并输出：

- `plan.tree`：嵌套决策树；`plan.nodes`：带节点 id 的扁平单（`next_on`/`next_off`）；
- `plan.routes`：每张卡一条路，逐级写明 `step/point/lamp/lamp_label`；
- `plan.instructions`：可直接照读的中文接线说明；
- `plan.depths`：每张卡走到底的接线次数；
- `plan.total_wirings`：按卡出现次数加权的一百趟总接线数 `Σ frequency_j * depth_j`（船厂口径）；
- `plan.max_wirings`：最慢一趟的接线次数（轮机长口径）；
- `plan.pareto_frontier`：全部帕累托候选 `(total_wirings, max_wirings, depths, chosen)`；
- `plan.selection`：选择理由与两人目标的达成情况。

目标字段 `target_total`（船厂，一百趟总次数）与 `target_max_depth`（轮机长，单趟最多次数）。
按题面“少于目标都算达成”，`selection.target_*.achieved` 用严格小于判定；
同时给出 `within_target`（`<=`）与带符号 `gap`。

选单规则：

1. 若存在同时严格达到两个目标的帕累托方案，在其中取 `(total_wirings, max_wirings)` 最小者
   （`rationale=both_targets_achieved`，一起兑现）。
2. 否则目标冲突，由服务定一份单：取加权总次数最小、再取最慢趟次最小的帕累托方案
   （`rationale=targets_conflict_service_arbitration`）。
3. 所选单必在帕累托前沿上：任何替代单若让一方更优且不让另一方更差，就会被换单规则采纳
   （纯函数 `service.calibration.swap_recommendation` 可单独验证该规则）。
4. 开单响应同时展示预计总次数与最慢趟次。

八卡示例（`fixtures/calibration-retest.json` 与 `tests/test_calibration.py` 同源）：
常见卡 `common` 出现 65 次且测点 `pa` 一亮即单独认出；其余七卡各 5 次，
由 `q1/q2/q3` 的七种组合区分（`common` 的三测点组合取未用的 `111`）。
硬限 4、目标 `target_total=200`、`target_max_depth=3` 时，服务选定
`(total_wirings=200, max_wirings=4)`：`common` 深度 1，`rare7` 深度 3，其余六卡深度 4，
`65*1 + 5*(3 + 6*4) = 200`；帕累托前沿为 `{(200,4),(300,3)}`，两目标在等号处均不满足严格“少于”，
服务按规则定单并把两个预计数都展示给两人。

## 接线报灯与订单状态

- `report-calibration-lamp`：请求必带 `order_id` 与当前步的 `point`，以及 `lamp`
  （`0/1`、`灭/亮`、`off/on` 等均可）；可选 `step` 做序号核对、`report_id`（原报灯号）做幂等。
- 服务按已报灯色重放决策树定位当前节点；`point` 必须等于该步要求的测点，否则 409
  `wrong_point`（并回 `expected_point/expected_step`）；订单走完后再报为 409 `order_completed`。
- 同一订单同一步的并发相反灯色，由 `BEGIN IMMEDIATE` 写事务串行化：**先办成的一次登记**，
  后到者读到已推进状态而收到 409；`cal_report` 上有 `UNIQUE(order_id, step)` 与
  `report_key UNIQUE` 双保险。
- 凭原 `report_id` 重试返回首次回执（`report_replayed=true`），不新增接线登记；
  同一 `report_id` 携带不同内容返回 409 `report_key_conflict`。
- `get-calibration-retest-order` 凭单号返回冻结帧、卡、整份单、已报灯色
  （`reports/path`）、`next_point/next_step`、`status` 与走完后的 `identified_card`。
  所有状态在 SQLite，进程重启（新建 `Application` 指向同一库）后完整可查。
- 订单在开单时冻结帧与卡快照；之后采集器送来的新帧只进 `cal_frame` 收件箱，
  不影响任何在途订单。两张单各认自己的帧，一张走完只写自己的订单与报灯表，
  不改另一张单或诊断结论。

## 动作清单（CLI 子命令与 `POST /v1/actions/{name}` 同名）

| 动作 | 说明 |
| --- | --- |
| `calibration-match`（别名 `match-calibration-cards`） | 纯判定：列出所有能读出该组读数的卡及总表核对结果 |
| `calibration-diagnose`（别名 `diagnose-calibration-frame`） | 含朴素差值与标定后 `energy_anomaly/verdict` 的诊断 |
| `current-calibration-diagnosis`（别名 `diagnose-current-calibration`、`latest-calibration-diagnosis`） | 对收件箱最新帧（或 `frame_id` 指定帧）与卡目录做诊断，即“连续查当前诊断”的入口 |
| `calibration-retest-preview`（别名 `preview-calibration-retest`、`plan-calibration-retest`） | 开单前完整分析与选单，不写库 |
| `receive-calibration-frame`（别名 `ingest-calibration-frame`） | 接收一帧当前诊断读数，返回 `frame_id` |
| `list-calibration-frames` / `get-calibration-frame` | 当前诊断帧收件箱 |
| `register-calibration-cards`（别名 `put-calibration-cards`） / `list-calibration-cards` | 标定卡目录 |
| `create-calibration-retest-order`（别名 `open-calibration-retest`、`create-retest-order`、`issue-calibration-retest`） | 开单（或直接认卡/报不合） |
| `get-calibration-retest-order`（别名 `read-calibration-order`、`get-retest-order`） | 凭单号取复测单与进度 |
| `list-calibration-retest-orders` | 订单列表（可按 `status` 过滤） |
| `report-calibration-lamp`（别名 `submit-calibration-lamp`、`record-calibration-lamp`、`report-lamp`） | 报当前步测点亮灭 |

写动作同时声明了传输层幂等：HTTP 可带 `Idempotency-Key` 头，CLI 可带 `--request-id`。

## 本地验证

```sh
python3 examples/calibration_demo.py           # 13 项断言的端到端叙事演示（临时库）
python3 -m unittest tests.test_calibration -v     # 25 条规格测试
python3 -m unittest                               # 全量 102 条
python3 -m service --db /tmp/cal.sqlite3 demo \
  --scenario fixtures/calibration-retest.json     # 12 步端到端演示
python3 -m service actions | tr ',' '\n' | grep calibration
python3 -m service --db /tmp/cal.sqlite3 serve    # 默认 127.0.0.1:8080
```

HTTP 样例见 `examples/calibration-retest.http`。性能口径：同一套卡与刻度看同一帧，
连续 20 次 `calibration-match` 结果完全一致，且至少 19 次单次耗时不超过 60 ms
（`tests/test_calibration.py::WorkflowTests::test_twenty_repeated_judgments_identical_and_fast`）。
