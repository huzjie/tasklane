# tools/ —— 运维工具集

这些脚本**独立于主包**，可以单独拷走使用；只要机器上有 Python 标准库就能跑。
它们不进入 wheel（`pyproject.toml` 里已排除 `tools*`），也不会被主包的公共 API 变更波及。
共同的约定：

- **只读优先**：除 `loadgen.py`（会向运行中的网关提交任务）外，其余都以 `mode=ro` 只读打开库。
- **纯标准库**：不引任何第三方包，断网可用。
- **面向生产**：默认就能对着生产库跑，不会意外写库。

| 工具 | 用途 | 典型命令 |
| --- | --- | --- |
| `loadgen.py` | 压测：N 并发提交 M 个任务，输出 p50/p95/p99 与吞吐 | `python tools/loadgen.py --url http://127.0.0.1:8787 --concurrency 16 --count 2000` |
| `inspect_db.py` | 直连 SQLite 看表结构 / 行数 / 索引 / 执行计划 | `python tools/inspect_db.py --db x.db --explain "SELECT * FROM tasks WHERE state=?"` |
| `replay_task.py` | 按事件表重放任务并与落库输出比对（不依赖 runtime） | `python tools/replay_task.py --db x.db --task <id> --verbose` |
| `migrate_check.py` | 检查 schema 版本与结构漂移 | `python tools/migrate_check.py --db x.db` |
| `export_bundle.py` | 任务 + 事件 + 产物导出成可移植 JSON 包 | `python tools/export_bundle.py --db x.db --out bundle.json` |

## 排障推荐顺序

1. **`migrate_check.py`** —— 先确认库结构和版本没问题，排除"对着旧库跑新代码"。
2. **`inspect_db.py`** —— 看状态分布、过期租约、WAL 体积、热点查询是否走索引。
3. **`replay_task.py --task <id>`** —— 针对某个具体任务，重建它的状态时间线与输出。
4. **`loadgen.py`** —— 怀疑性能/并发问题时，对网关做一次可控压测。
5. **`export_bundle.py`** —— 需要把现场数据打包给他人分析（脱敏后）时用。

## 退出码约定

- `0` 正常；`1` 发现问题（漂移/比对不一致/压测全失败）；`2` 输入错误（库文件不存在等）。
  便于脚本在 CI / 巡检里判定。

更多运维剧本见仓库根目录的 `docs/runbook.md`，指标含义见 `docs/metrics.md`。
