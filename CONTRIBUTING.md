# 贡献指南

感谢你愿意为 tasklane 出力。请先花五分钟读完这篇，能省下后面来回沟通的时间。

## 一、零依赖铁律（最重要）

tasklane 的存在意义就是「`pip install` 之后在任何内网、离线、air-gapped 环境里直接跑」。
因此：

- **运行期依赖、构建期依赖、测试期依赖一律为零**。只用 Python 标准库。
- 提交 PR 时如果有人 `import requests`、`import pydantic`、`import yaml`——
  对不起，会直接被打回。哪怕是"只用来跑测试"也不行，测试也得能用 `python -m unittest` 跑。
- 需要的能力自己写小实现：HTTP 用 `http.server`，JSON 用 `json`，HMAC 用 `hmac` + `hashlib`。
- 想引入依赖时，正确的做法是先写一篇 ADR 论证"为什么标准库做不到"，
  走完评审再动。目前 16 篇 ADR 里没有一条批准引入第三方依赖。

判断标准很简单：**把这个补丁拿到一台断网的机器上，`pip download` 什么都下不到，
它还能不能工作？** 能，才算合格。

## 二、ADR（架构决策记录）流程

凡是"会影响未来很多代码"的决策，都要落一篇 ADR，而不是散落在 PR 评论里。

1. 在 `adr/` 下新建 `NNNN-kebab-title.md`，编号接续现有的最大值（当前到 `0016`）。
2. 使用固定结构：**标题 / 状态 / 日期 / 背景 / 决策 / 后果（正面 + 负面都要写）/ 替代方案**。
3. 状态取值：`Proposed` → `Accepted` / `Rejected`；被后续决策取代时标 `Superseded by NNNN`。
4. 日期用 `YYYY-MM-DD`。
5. 只写"当时为什么这么定"，不要事后改写成"看起来一直都对"。负面后果必须诚实列出，
   否则这篇 ADR 只是在自我表扬，失去档案价值。

## 三、提交规范（Conventional Commits）

提交信息格式：

```
<type>(<scope>): <简述>

<可选正文：为什么这么改，而不是改了什么>
```

- `type`：`feat` / `fix` / `docs` / `refactor` / `perf` / `test` / `build` / `ci` / `chore` / `revert`
- `scope`：`contract` / `store` / `runtime` / `gateway` / `cli` / `deploy` / `docs` / `tools`
- 简述用祈使句，中文英文都行，但同一 PR 内保持一种语言。
- **破坏性变更**必须在正文写 `BREAKING CHANGE:` 段落。

示例：

```
feat(runtime): 软超时改为协作式中断

signal.alarm 只能作用于主线程，且会打断 SQLite 调用。
改为在 handler 的检查点轮询 deadline，超时时抛 TaskTimeout。
```

## 四、测试先行

- 新功能先写测试（`tests/` 下 `test_*.py`，用 `unittest`），再写实现。
- `make test` 必须全绿才算数；新增模块请让覆盖率不掉。
- 涉及并发/向量的 bug，先补一个能稳定复现的用例，再修复。

## 五、不碰别人的边界

- 改 `tasklane/**/*.py` 的公共 API 签名前，先在 Issue 里说清楚，并同步更新 ADR 与 `docs/compat.md`。
- 跨平台是历史重灾区：任何拼接路径都用 `os.path.join`，**绝不能**手写 `/` 或 `\`。
  CI 的 Windows 矩阵就是为了抓这类回归。

## 六、提交 PR 前自检清单

- [ ] `make lint` 通过（compileall + flake8）
- [ ] `make test` 全绿
- [ ] 没有新增任何第三方依赖
- [ ] 新增/变更的公共行为有对应测试与文档
- [ ] 影响架构的决策补了 ADR
- [ ] 提交信息符合 Conventional Commits
