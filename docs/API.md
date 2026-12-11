# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 标定谱复测动作

`calibration-match`、`calibration-diagnose`、`calibration-retest-preview`、
`receive-calibration-frame`、`list/get-calibration-frames`、
`register/list-calibration-cards`、`create/get/list-calibration-retest-order`、
`report-calibration-lamp` 及若干别名同样走上述通用分发。请求/响应口径、
四舍五入匹配、帕累托选单、并发首胜与幂等规则见 [CALIBRATION.md](CALIBRATION.md)，
请求样例见 `examples/calibration-retest.http`。业务拒绝沿用同一错误信封：
读数不合为 422 `readings_mismatch`，限次内分不清为 422 `retest_unworkable`，
错测点/重复步骤/并发落败为 409（`wrong_point`、`order_completed`、`report_key_conflict`），
单号或帧不存在为 404。
