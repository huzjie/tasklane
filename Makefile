# tasklane 开发者 Makefile（POSIX）。
#
# 设计约束：
#  * 一律 `python -m <module>` 调用，而不是直接敲 `tasklane`——
#    前者保证"用的是当前解释器里那份代码"，不会误跑 PATH 上另一个全局安装。
#  * PYTHON 变量可在命令行覆盖：`make test PYTHON=python3.11`。
#  * 只依赖标准库：lint 目标用 compileall + 可选 flake8，缺 flake8 时优雅降级。

PYTHON ?= python
DB     ?= tasklane.db
PORT   ?= 8787
HOST   ?= 127.0.0.1

.PHONY: help install test lint doctor serve bench clean dist check

help: ## 列出所有可用目标
	@echo "tasklane — 可用目标："
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## 以可编辑模式安装（开发用）
	$(PYTHON) -m pip install -e .

test: ## 跑全部单元测试（零依赖，unittest）
	$(PYTHON) -m unittest discover -s tests -q

lint: ## 语法检查 + （可选）flake8
	$(PYTHON) -m compileall -q tasklane tools examples
	@$(PYTHON) -c "import shutil,sys; sys.exit(0 if shutil.which('flake8') else 1)" \
		&& $(PYTHON) -m flake8 tasklane tools examples \
		|| echo "flake8 未安装，已跳过风格检查（语法已通过 compileall）"

check: lint test ## lint + test 的组合，CI 与本地提交前统一入口

doctor: ## 体检当前数据库/环境
	$(PYTHON) -m tasklane doctor --db $(DB)

serve: ## 起网关（默认 127.0.0.1:8787）
	$(PYTHON) -m tasklane serve --host $(HOST) --port $(PORT) --db $(DB)

bench: ## 内置基准
	$(PYTHON) -m tasklane ops bench --db $(DB) --n 500

clean: ## 清理构建产物与缓存（不碰数据库）
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.py[co]' -delete

dist: clean ## 构建 sdist + wheel
	$(PYTHON) -m pip install --quiet build
	$(PYTHON) -m build
	@echo "产物在 dist/："; ls -1 dist/
