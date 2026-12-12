# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# tasklane 镜像（多阶段）。
#
# 为什么分两阶段：
#   构建 wheel 需要 pip / setuptools / 编译缓存，这些不该出现在最终镜像里；
#   运行镜像只保留一份已装好的虚拟环境，镜像更小、攻击面更小。
#
# 为什么用 venv 而不是直接 pip install 进系统 site-packages：
#   把整个 /opt/venv 一次性 COPY 到运行阶段，路径干净、可预测，
#   升级/回滚只需换这层，不污染系统解释器目录。
#
# 关于 README：pyproject 的 readme 指向 README.md，但构建上下文里不一定带了它。
#   这里显式兜底合成一个最小 README，保证 `pip install .` 一定不会因缺文件而失败。
# ---------------------------------------------------------------------------

# ============================ 构建阶段 ============================
FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /src

# 先拷元数据再拷源码：改代码时能复用前面"装依赖/建 venv"的缓存层。
COPY pyproject.toml setup.cfg MANIFEST.in ./
COPY tasklane ./tasklane

# 兜底 README（见文件头说明）；已存在则不覆盖。
RUN [ -f README.md ] || printf '# tasklane (container build)\n' > README.md

# 建独立 venv 并把本项目装进去。--no-deps 是多余的保险：本项目本就零依赖，
# 加上它可以防止未来有人误加依赖时"悄悄被装进来"。
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install --no-deps .

# ============================ 运行阶段 ============================
FROM python:3.13-slim AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # 默认把库放在卷上；容器重建后数据仍在
    TASKLANE_DB=/data/tasklane.db \
    TASKLANE_HOST=0.0.0.0 \
    TASKLANE_PORT=8787

# 只带 venv，不重复装 pip/setuptools 之外的编译链。
COPY --from=builder /opt/venv /opt/venv

# 非 root 运行：容器逃逸时攻击者拿到的不是宿主机 root。
# gid/uid 固定 10001，K8s 的 securityContext 对齐这个值即可。
RUN groupadd --system --gid 10001 tasklane \
 && useradd --system --uid 10001 --gid tasklane \
        --home-dir /data --shell /usr/sbin/nologin tasklane \
 && mkdir -p /data \
 && chown -R tasklane:tasklane /data /opt/venv

USER tasklane
WORKDIR /data

# 声明卷：SQLite 库与 WAL 边车文件都落在这里。
VOLUME ["/data"]

EXPOSE 8787

# 健康检查直接打 /healthz。slim 镜像没有 curl，用 Python 标准库发 HTTP，
# 避免为了一条检查再装一个包（也符合零依赖理念）。
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import sys,urllib.request; \
r=urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=2); \
sys.exit(0 if r.status==200 else 1)"

# 入口固定 `python -m tasklane`，子命令由 CMD / 编排层覆盖（serve / worker / doctor ...）。
ENTRYPOINT ["python", "-m", "tasklane"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--db", "/data/tasklane.db"]
