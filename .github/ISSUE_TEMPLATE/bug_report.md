---
name: Bug 报告
about: 报告一个缺陷，帮我们更快定位
title: "[bug] "
labels: ["bug", "triage"]
assignees: ""
---

## 现象

<!-- 一句话说清楚：你期望发生什么，实际发生了什么。 -->

## 复现步骤

1.
2.
3.

**最小复现**（能贴代码最好，零依赖环境下我们最欢迎可跑的脚本）：

```python
# 你的最小复现脚本
```

## 环境信息

- tasklane 版本：<!-- `tasklane version` 的输出 -->
- Python 版本：<!-- `python -V` -->
- 操作系统：
- 部署方式：<!-- 本机 / Docker / Compose / K8s / systemd -->
- 数据库：单文件 SQLite，路径 <!-- 是否复用旧库 -->

## 诊断信息

请附上以下输出（**注意脱敏，别贴 token / 密钥**）：

```text
$ tasklane doctor --db <你的库路径>
```

如涉及任务本身：

```text
$ tasklane task show <task-id> --events --json
```

## 附加信息

<!-- 日志、截图、你们特殊的使用场景等。 -->
