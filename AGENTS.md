# 给 AI 编码代理的项目约定（AGENTS.md）

你正在修改 **tasklane** —— 一个长任务编排层。请在动手前读完本文件。
这里的每条约定都是踩过坑换来的，违反它们大概率会让 CI 变红或引入跨平台 bug。

## 1. 零依赖：只能用 Python 标准库

- **禁止**新增任何 `import` 自第三方库的语句（`requests`、`pydantic`、`yaml`、`attrs`……）。
- 需要 HTTP 服务 → `http.server`；需要 JSON → `json`；需要 HMAC → `hmac`+`hashlib`；
  需要并发 → `threading`；需要 SQLite → `sqlite3`。
- 测试同样只能用 `unittest`（`python -m unittest discover -s tests`）。
- 如果某功能真的标准库做不到，**停下**并在结果里说明，不要自作主张装依赖。

## 2. Python 3.8 语法兼容

CI 矩阵最低到 3.8。以下写法在这台机器上能跑，但在 3.8 上**会炸**：

| 不要用（3.9+） | 用这个替代 |
| --- | --- |
| `list[int]` / `dict[str, int]` 作为运行期注解 | `List[int]` / `Dict[str, int]`（从 `typing` 导入），或加 `from __future__ import annotations` |
| `X \| Y` 联合类型 | `Union[X, Y]` 或 `Optional[X]` |
| `match` 语句 | `if/elif` |
| `str.removeprefix/removesuffix` | 手写切片判断 |
| `functools.cache` | `functools.lru_cache(maxsize=None)` |
| 括号内海象运算符滥用 | 普通赋值 |

**推荐**：每个模块首行加 `from __future__ import annotations`，能规避绝大部分泛型注解问题。
新代码务必在 3.8 思维下写；不确定就查 `python3.8 -c` 或对照上表。

## 3. 跨平台：路径一律 `os.path.join`

- 拼路径**只能**用 `os.path.join(...)`，**绝不能**手写 `\` 或 `/`。
  历史 bug：Windows 上把 `os.path.join` 结果又用 `/` 拼，导致 `tasklane\data/x.db` 这种混合分隔符，
  `sqlite3` 在某些路径下打不开或被误判成 `:memory:`。
- 换行、编码显式指定：`open(..., encoding="utf-8")`。
- 任何涉及文件系统的新逻辑，都要能在 Windows 上过 CI（矩阵里专门跑 Windows）。

## 4. 测试先行

- 先写 `tests/test_*.py` 里的 `unittest` 用例，再写实现。
- 修 bug 时先写一个能稳定复现的用例，再改代码，最后确认它由红转绿。
- `make test` 与 `make lint` 必须全绿。Python 3.8 语法问题由 `make lint` 的 compileall 兜底。

## 5. 不许改公共 API 签名

- `tasklane/**/*.py` 里已有的**公共函数 / 类 / 方法签名**（参数名、顺序、默认值、返回类型）
  未经允许**不得修改**。别的模块和用户直接依赖它们。
- 需要扩展行为时：加**可选**关键字参数（带默认值）而不是改名/改序；
  或新增函数而不是改旧函数。破坏性变更必须配 ADR + CHANGELOG 的 `BREAKING CHANGE`。
- 不要重命名已存在的模块文件或包目录。

## 6. 边界意识

- 不属于本次任务的目录（示例、别人的子包、README 等）不要顺手改。
- 尤其：只改被点名的文件；不确定就先读文件确认现状再动手。

## 7. 提交前自检

```bash
make lint    # compileall + flake8(可选)
make test    # unittest 全绿
python -m tasklane doctor --db /tmp/check.db   # CLI 能起来
```

三条都过再收工。任何一条红的，不许报"完成"。
