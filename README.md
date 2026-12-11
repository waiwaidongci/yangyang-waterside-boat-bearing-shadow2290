# yangyang-waterside-boat-bearing-shadow

近岸服务船的轴承报警谱段和转速区间进入服务后，由船舶轴承信号索引影子切换流程输出核对告警谱覆盖后签发的影子索引切换回执。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:20014/health
docker compose down
```

Compose 默认绑定本机端口 20014，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 尾轴试台：标定谱复测

在现有动作服务上新增了标定谱复测：机务员从当前诊断选一帧读数，带上表的刻度（细表 1、粗表 100）
和试台标定卡开单；服务按各块表独立四舍五入核对 8 条谱线与总表，列出全部相符卡，
并在最多 8 张卡、12 个测点与轮机长限定接线次数内合成可照着走的亮灭决策单，
按船厂加权总接线数与轮机长最慢趟次数做帕累托选单，支持并发首胜、报灯号幂等、
重启恢复与多单帧隔离。完整口径与字段见 [标定谱复测说明](docs/CALIBRATION.md)，
可执行样例见 [examples/calibration-retest.http](examples/calibration-retest.http)。

```sh
python3 -m unittest tests.test_calibration -v
python3 -m service --db state/cal-demo.sqlite3 demo --scenario fixtures/calibration-retest.json
python3 -m service --db state/cal-demo.sqlite3 actions | grep calibration
```

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    dispatch.py        Issue reproducible online decisions, manage leases, and gate shadow promotion.
    editions.py        Prepare an immutable candidate edition and compare-and-swap its active head.
    events.py          Attribute feedback and report bounded samples by publication epoch.
    live_sources.py    Keep an ordered live feed with quarantined payloads and source binding epochs.
    strategy.py        Decision inputs, operator previews, and the service-specific policy.
    workflow.py        Wire the operator's actions to publication, input, and exposure transactions.
    calibration_core.py  标定谱复测纯规则：独立舍入匹配、精确帕累托判定树与选单
    calibration.py       标定卡/帧收件箱、复测单持久化、报灯首胜与幂等动作
  calibration.py      标定谱复测的便捷导入出口
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试（含 test_calibration.py）
fixtures/            演示步骤及可复用业务示例输入（含 calibration-retest.json）
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)
