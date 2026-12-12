"""持久层的物理表结构定义。

为什么单独一个文件放 DDL，而不是散在各个 repo 里？
因为 schema 是**全局共享的契约**：tasks / events / artifacts / leases 之间有隐含的
对应关系（一个任务的事件、产物、租约都挂在同一个 task_id 上），把它们写在一起，
迁移和排查"某列到底存什么"的时候不用满仓库翻。

**状态值存储约定（很重要，踩过坑）**
A2A 与 MCP 对同一件事有两套命名：
  - A2A：``TASK_STATE_WORKING``（SCREAMING_SNAKE，枚举值本身就是这个名字）
  - MCP：``working``（lowercase）
库里**统一只存 A2A 的字符串值**（即 ``A2aTaskState.TASK_STATE_WORKING.value``）。
理由：
  1. 只存一套表示，避免同一个 task 因为来源协议不同而出现两种 state 字符串，
     导致 ``WHERE state = ?`` 这种下推到 SQL 的过滤失效（读的时候还得 OR 两遍）。
  2. 协议转换放在边界层（gateway）做，持久层不做翻译，职责单一。
"""

from typing import List

# 当前 schema 版本。每次改表结构就 +1，并在 migrations.MIGRATIONS 里补一个函数。
SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# 建表语句
#
# 全部使用 IF NOT EXISTS：迁移函数会被重复调用（进程重启、并发启动），
# 幂等是硬要求，见 migrations.py 的说明。
#
# 关于时间列：统一存 ``now_iso()`` 产出的 UTC 字符串 "2026-12-12T05:00:00Z"。
# 定长同格式的 ISO-8601 UTC 字符串在 SQLite 里**可以直接用 < > 比较**（字典序 ==
# 时间序），所以 ``lease_expires_at < ?`` 这类下推 WHERE 是正确且能走索引的。
# 千万不要混入本地时区字符串或带毫秒/不带毫秒两种格式，字典序会瞬间错乱。
# ---------------------------------------------------------------------------
DDL: List[str] = [
    # ---------------- tasks ----------------
    # 主表。notice: output_json / pending_input_json / error_json 允许 NULL，
    # 因为它们在任务生命周期里天然是"还没有"的状态，用 NULL 而不是 'null'/'{}'
    # 可以让 WHERE output_json IS NULL 这种查询有意义。
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id            TEXT PRIMARY KEY,
        context_id         TEXT NOT NULL,
        kind               TEXT NOT NULL,
        state              TEXT NOT NULL,
        result_type        TEXT NOT NULL,
        input_json         TEXT NOT NULL,
        output_json        TEXT,
        pending_input_json TEXT,
        request_state      TEXT,
        -- 挂起请求的指纹：worker 恢复时用它判断"用户这次给的答案是不是针对同一个问题"，
        -- 防止一个问题被回答两次 / 旧答案套到新问题上。NOT NULL DEFAULT '' 是为了
        -- 让"没有挂起"和"有挂起但指纹为空"都能被等值比较命中，省掉 NULL 三值逻辑。
        request_state_hash TEXT NOT NULL DEFAULT '',
        attempts           INTEGER NOT NULL DEFAULT 0,
        max_attempts       INTEGER NOT NULL DEFAULT 3,
        error_json         TEXT,
        lease_owner        TEXT,
        lease_expires_at   TEXT,
        deadline_at        TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL,
        trace_id           TEXT NOT NULL DEFAULT '',
        idem_key           TEXT,
        parent_task_id     TEXT,
        -- 产物清单（Artifact.to_dict 的数组）。**必须存在这一列**：
        -- 产物正文在 artifacts 表里，但「这个任务交付了哪几件」是任务的属性。
        -- 少了这一列，worker 把产物写进 artifacts 表、任务视图却永远是空数组，
        -- 客户端看到「完成但没有交付物」—— 一个不报错、只是少了东西的缺陷，
        -- 排查起来要翻三层表才发现。默认 '[]' 而不是 NULL，省掉空值分支。
        artifacts_json     TEXT NOT NULL DEFAULT '[]',
        metadata_json      TEXT NOT NULL DEFAULT '{}'
    )
    """,
    # 按状态找任务是最热的查询（调度器扫"该跑的"、监控面板画分布），
    # 带上 updated_at 让"同一状态内按最近活跃排序"也能用上索引的第二列。
    "CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, updated_at)",
    # 一个会话（context）下的任务列表：A2A 的 tasks/list 常见过滤条件。
    "CREATE INDEX IF NOT EXISTS idx_tasks_context ON tasks(context_id)",
    # 按 kind + state 过滤（不同 kind 的超时/并发策略不同）。
    "CREATE INDEX IF NOT EXISTS idx_tasks_kind_state ON tasks(kind, state)",
    # 租约过期回收：claim_due / requeue_expired 都靠这一列过滤。
    "CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(lease_expires_at)",
    # 子任务树。
    "CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id)",
    # 幂等键唯一索引。**必须是部分索引（partial index）**：
    # 绝大多数任务的 idem_key 是 NULL，普通唯一索引虽然也允许多个 NULL，
    # 但显式写 WHERE 让意图明确、索引体积更小，也避免将来有人误以为
    # "NULL 也算值" 而改成 NOT NULL。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uniq_tasks_idem
        ON tasks(idem_key) WHERE idem_key IS NOT NULL
    """,
    # ---------------- task_events ----------------
    # 事件流是"任务为什么变成现在这样"的唯一证据链。
    # seq 用 AUTOINCREMENT：普通 INTEGER PRIMARY KEY 会复用被删除的最大 rowid，
    # 而事件是被 prune 删过的，复用 seq 会让"从 since_seq 之后拉增量"的订阅者漏事件。
    # AUTOINCREMENT 保证单调递增、永不复用。
    """
    CREATE TABLE IF NOT EXISTS task_events (
        seq        INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id    TEXT NOT NULL,
        event_type TEXT NOT NULL,
        from_state TEXT,
        to_state   TEXT,
        message    TEXT,
        data_json  TEXT,
        at         TEXT NOT NULL,
        actor      TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, seq)",
    # ---------------- artifacts ----------------
    # 产物表。inline=1 表示 body 里有内容（小产物直接塞库，省一个文件）；
    # inline=0 表示内容在外部文件里，ref_path 指向它（大产物不进库，
    # 否则 SQLite 单行几十 MB 会让 WAL 膨胀、备份变慢）。
    # parts_json 是 A2A 的 Part 列表，永远存着——即使 body 在外置文件里，
    # 元信息（mime、文件名、part 结构）也必须在库里，否则产物不可发现。
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        artifact_id   TEXT PRIMARY KEY,
        task_id       TEXT NOT NULL,
        name          TEXT NOT NULL,
        mime          TEXT NOT NULL,
        sha256        TEXT NOT NULL,
        size          INTEGER NOT NULL,
        inline        INTEGER NOT NULL DEFAULT 0,
        body          BLOB,
        ref_path      TEXT,
        parts_json    TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id)",
    # 内容寻址：按 sha 反查"这份内容是否已经存过"。
    "CREATE INDEX IF NOT EXISTS idx_artifacts_sha ON artifacts(sha256)",
    # ---------------- messages ----------------
    # 对话消息（A2A message/send）。这里只做持久化，本子包没有 MessageRepo，
    # 由运行时层按需读写——建表放在这里是因为它和 tasks 属于同一份库契约。
    """
    CREATE TABLE IF NOT EXISTS messages (
        message_id    TEXT PRIMARY KEY,
        context_id    TEXT NOT NULL,
        task_id       TEXT,
        role          TEXT NOT NULL,
        parts_json    TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at    TEXT NOT NULL,
        seq           INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_messages_context ON messages(context_id, seq)",
    # ---------------- idempotency ----------------
    # 提交幂等：同一个 idem_key 只允许对应一个 task_id。
    # 单独建表而不是只靠 tasks.idem_key 上的唯一索引，是为了支持
    # "先占位、后建任务"：请求先占住键，避免并发两个请求同时创建两个任务，
    # 其中一个在写 tasks 时才发现冲突，那时候副作用（推送、计费）已经发出去了。
    """
    CREATE TABLE IF NOT EXISTS idempotency (
        idem_key    TEXT PRIMARY KEY,
        task_id     TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )
    """,
    # ---------------- meta ----------------
    # 存 schema 版本、实例 id 这类"关于库本身"的元数据。
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # ---------------- leases ----------------
    # 精细租约：tasks.lease_owner 只是"谁在跑"的粗粒度标记，
    # 这张表额外带 token，用来防"过期 worker 复活后释放掉新 worker 的租约"
    # 这种经典的脑裂（split-brain）场景。见 leases.py。
    """
    CREATE TABLE IF NOT EXISTS leases (
        task_id      TEXT PRIMARY KEY,
        owner        TEXT NOT NULL,
        token        TEXT NOT NULL,
        acquired_at  TEXT NOT NULL,
        expires_at   TEXT NOT NULL,
        heartbeat_at TEXT NOT NULL
    )
    """,
]


# ---------------------------------------------------------------------------
# 连接级 PRAGMA
#
# journal_mode=WAL：**这是本项目能用的前提**。默认的 rollback journal 下，
# 写事务会阻塞所有读；而长任务编排层天然有大量轮询读（前端拉状态、worker 扫队列、
# 监控面板统计），一旦某个写事务卡住，所有读都会排队。WAL 让"读不阻塞写、写不阻塞读"，
# 轮询才不会把写入挡在门外。代价是会有 -wal / -shm 两个伴生文件，备份要带上。
#
# synchronous=NORMAL：WAL 下 NORMAL 只在 checkpoint 时 fsync，
# 极端断电可能丢最近若干事务但不会损坏库。任务编排层可以接受"重跑一个任务"，
# 不接受"每次提交都等磁盘"。
#
# busy_timeout=5000：**没有它，并发下必然出错**。SQLite 遇到写锁时默认立刻返回
# SQLITE_BUSY（而不是等），在多进程/多线程访问同一个库文件时表现为随机的
# "database is locked" 异常。设置超时让 SQLite 自己等 5 秒重试，
# 绝大多数瞬时争用就消失了。注意它和 connect(timeout=...) 是两套机制，
# 这里显式设置保证不管谁建连接都生效。
#
# temp_store=MEMORY：排序/GROUP BY 的临时表放内存，避免往磁盘写临时文件，
# 对小结果集（分页列表、按状态聚合）是纯收益。
# ---------------------------------------------------------------------------
PRAGMAS: List[str] = [
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
    "PRAGMA temp_store=MEMORY",
]
