# Changelog

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 规范，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added
- 运维工具集扩充：`tools/replay_task.py` 支持脱离 runtime、纯 SQL 重放并比对产物摘要。
- 部署清单：Helm Chart、Kubernetes NetworkPolicy 与 HPA 模板。
- `docs/compat.md`：MCP Tasks 扩展与 A2A v1.0 的字段级对照。

### Changed
- 文档补全系统化运行手册与 STRIDE 威胁模型。

### Fixed
- （预留）暂无。

## [1.0.0] - 2026-12-12

首个稳定版。核心承诺：**零第三方依赖**（纯标准库）、**单文件 SQLite**、
**可在 Python 3.8~3.13 全矩阵上运行**。

### Added
- **契约层（contract）**：A2A v1.0 九态状态机与 MCP Tasks 五态投影的双向映射；
  终态不可回退；`requestState` 采用 HMAC 密封。
- **持久层（store）**：单文件 SQLite + WAL；tasks / task_events / artifacts /
  messages / idempotency / meta / leases 七张表；内容寻址产物存储；
  部分唯一索引实现幂等；schema 版本化迁移。
- **运行时（runtime）**：worker / scheduler / supervisor；租约 + fencing token；
  协作式软超时；确定性重放；分道（lane）隔离；指数退避 + 抖动重试；
  critical / best_effort 两档副作用日志。
- **网关（gateway）**：`POST /rpc`（MCP JSON-RPC）、`POST /a2a`（A2A JSON-RPC）、
  `GET /healthz`、`GET /metrics`（Prometheus 文本）、`GET /.well-known/agent-card.json`；
  SSE 增量推送（`GET /tasks/{id}/events` 与 `message/stream`）。
- **CLI**：`task` / `run` / `ops` / `doctor` / `version` 子命令树；
  退出码语义化（0 成功 / 1 失败 / 2 用法错 / 3 冲突）。
- **示例**：`examples/01_hello_task.py` 起手式。
- **部署**：Dockerfile（多阶段、非 root）、docker-compose、Kubernetes 清单、
  Helm Chart、systemd unit、nginx 反代、supervisor 配置。
- **运维工具**：`tools/` 下压测、库检查、重放、迁移校验、导出五件套。
- **文档**：`docs/metrics.md`、`docs/runbook.md`、`docs/threat-model.md`、
  `docs/compat.md` 及 16 篇 ADR。

### Changed
- 状态在库内统一存储为 A2A 的 SCREAMING_SNAKE 字符串，MCP 小写仅在边界投影。

### Security
- 默认拒绝匿名访问的写端点；`requestState` 与 `idempotency key` 均校验完整性。
- 网关对请求体设置上限，防大 body DoS。

[Unreleased]: https://github.com/tasklane/tasklane/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/tasklane/tasklane/releases/tag/v1.0.0
