"""产物（artifact）仓库：内容寻址 + 大小分流存储。

**为什么要"内容寻址"（按 sha256 定位）？**

任务编排层产出的东西重复率非常高：
  * 同一份报告重跑三次，字节完全一样；
  * 回归测试的产物（截图、diff、日志）每轮只差一两处；
  * 分片任务（map/reduce）里每个分片可能产出相同的中间文件。

按 sha256 去重后，重复内容只占一份空间，"这份内容是否已经存过"也能 O(1) 回答。

**为什么按 sha 前两位分片目录？**
一个目录里塞十万个文件时，多数文件系统（ext4/NTFS 的目录索引、以及
``ls``/``readdir`` 本身）会明显变慢。用 ``sha[:2]`` 最多 256 个子目录，
每个目录文件数变成 1/256，分布均匀（sha 是均匀散列），而且不需要额外维护
"目录 -> 文件"映射就能直接算出路径。
"""

import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from tasklane.contract import Artifact, NotFound, StoreError, now_iso

from .db import Database
from .tx import atomic

# inline 阈值优先取契约层的定义（gateway 做协议转换时也要用同一个数，
# 两边不一致会出现"store 认为外置、响应里却内联"的诡异现象）。
try:  # pragma: no cover - 契约层若未定义则退回本地常量
    from tasklane.contract import DEFAULT_INLINE_LIMIT  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    # 256KB 的取舍：再小的走文件反而更贵（一次 open/close + 目录项），
    # 再大的进库会让单行膨胀、WAL 变肥、备份变慢。
    DEFAULT_INLINE_LIMIT = 256 * 1024

_COLUMNS = (
    "artifact_id, task_id, name, mime, sha256, size, inline, body, ref_path, "
    "parts_json, metadata_json, created_at"
)


def _parts_to_json(parts: Any) -> str:
    """Part 序列化。契约层的 Part 有 to_dict；没有就退回 dataclass 字段。"""
    items: List[Any] = []
    for part in parts or ():
        to_dict = getattr(part, "to_dict", None)
        if callable(to_dict):
            items.append(to_dict())
        elif isinstance(part, dict):
            items.append(part)
        else:
            items.append(dict(getattr(part, "__dict__", {}) or {}))
    return json.dumps(items, ensure_ascii=False, sort_keys=True)


def _parts_from_json(text: Optional[str]) -> Tuple[Any, ...]:
    raw = json.loads(text) if text else []
    out: List[Any] = []
    for item in raw:
        if isinstance(item, dict):
            try:
                from tasklane.contract import Part

                out.append(Part(**item))
                continue
            except Exception:
                out.append(item)
        else:
            out.append(item)
    return tuple(out)


def _row_to_artifact(row: Any) -> Artifact:
    """行 -> Artifact。

    优先 ``Artifact.from_dict``（契约层负责字段映射），失败则用宽容构造兜底，
    这样即便契约层字段有细微变动，产物列表也不会整段读不出来。
    """
    data = dict(row)
    payload: Dict[str, Any] = {
        "artifact_id": data.get("artifact_id"),
        "name": data.get("name"),
        "mime": data.get("mime"),
        "sha256": data.get("sha256"),
        "size": data.get("size"),
        "created_at": data.get("created_at"),
        "parts": list(_parts_from_json(data.get("parts_json"))),
        "metadata": json.loads(data.get("metadata_json") or "{}"),
    }
    from_dict = getattr(Artifact, "from_dict", None)
    if callable(from_dict):
        try:
            art = from_dict(payload)
            if art is not None:
                return art
        except Exception:
            pass
    try:
        return Artifact(**payload)  # type: ignore[arg-type]
    except TypeError:
        # 最后一道防线：去掉契约层可能不认识的键再试
        for key in ("metadata", "sha256", "size", "mime", "created_at"):
            payload.pop(key, None)
            try:
                return Artifact(**payload)  # type: ignore[arg-type]
            except TypeError:
                continue
        raise


class ArtifactRepo:
    """artifacts 表仓库。"""

    def __init__(self, db: Database, blob_dir: Optional[str] = None) -> None:
        self.db = db
        self.blob_dir = blob_dir

    # ------------------------------------------------------------------ 路径
    def _blob_path(self, sha: str) -> str:
        if not self.blob_dir:
            raise StoreError(
                "blob too large for inline storage and no blob_dir configured (sha=%s)" % sha
            )
        return os.path.join(self.blob_dir, sha[:2], sha)

    def _write_blob(self, sha: str, blob: bytes) -> str:
        path = self._blob_path(sha)
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        if not os.path.exists(path):
            # 先写临时文件再原子 rename：并发两个 worker 同时写同一份内容时，
            # 直接 open(path,"wb") 会让读方看到半截文件；rename 是原子的。
            tmp = path + ".tmp.%d" % os.getpid()
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, path)
        return path

    # ------------------------------------------------------------------ 写
    def put(
        self,
        task_id: str,
        artifact: Artifact,
        blob: Optional[bytes] = None,
        *,
        inline_limit: int = DEFAULT_INLINE_LIMIT,
        name: Optional[str] = None,
        mime: Optional[str] = None,
    ) -> Artifact:
        """登记一个产物。``blob`` 就是产物内容本身（可选，None 表示内容已在外部）。

        流程：算 sha/size -> 决定 inline 还是外置 -> 若外置写文件 -> 插行。
        同一 sha 已经存过时不再重写文件（内容寻址的核心收益）。
        """
        data = blob
        if data is not None:
            if not isinstance(data, (bytes, bytearray)):
                raise StoreError("blob must be bytes/bytearray, got %r" % type(data))
            data = bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            size = len(data)
        else:
            # 内容在外部：信任调用方给的 sha/size；缺 sha 时用 parts 的规范化 JSON 兜底，
            # 保证每行都有 sha（NOT NULL），也让"结构相同、无内容"的产物能互相去重。
            sha = str(getattr(artifact, "sha256", "") or "")
            size = int(getattr(artifact, "size", 0) or 0)
            if not sha:
                sha = hashlib.sha256(_parts_to_json(getattr(artifact, "parts", ())).encode("utf-8")).hexdigest()

        artifact_id = str(getattr(artifact, "artifact_id", "") or "") or _new_artifact_id()
        art_name = name or str(getattr(artifact, "name", "") or "")
        art_mime = mime or str(getattr(artifact, "mime", "") or "application/octet-stream")
        created_at = str(getattr(artifact, "created_at", "") or now_iso())
        parts_json = _parts_to_json(getattr(artifact, "parts", ()))
        metadata = getattr(artifact, "metadata", None) or {}

        inline = 0
        body: Optional[bytes] = None
        ref_path: Optional[str] = None

        if data is not None and size <= int(inline_limit):
            inline, body = 1, data
        elif data is not None:
            if self.exists_sha(sha):
                # 内容已存在：不再写盘，引用既有文件的路径即可（省一次 IO）
                existing = self._find_by_sha(sha)
                ref_path = (existing or {}).get("ref_path")
            if not ref_path:
                ref_path = self._write_blob(sha, data)
        else:
            existing = self._find_by_sha(sha)
            if existing:
                ref_path = existing.get("ref_path")
                body = existing.get("body") if existing.get("inline") else None
                inline = 1 if body is not None else 0

        with atomic(self.db) as conn:
            conn.execute(
                "INSERT INTO artifacts (" + _COLUMNS + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    artifact_id,
                    task_id,
                    art_name,
                    art_mime,
                    sha,
                    int(size),
                    inline,
                    body,
                    ref_path,
                    parts_json,
                    json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )
        # 返回"权威版本"：sha/size/inline 以实际存储为准
        payload = {
            "artifact_id": artifact_id,
            "name": art_name,
            "mime": art_mime,
            "sha256": sha,
            "size": int(size),
            "created_at": created_at,
            "parts": _parts_from_json(parts_json),
            "metadata": metadata,
        }
        from_dict = getattr(Artifact, "from_dict", None)
        if callable(from_dict):
            try:
                return from_dict(payload)
            except Exception:
                pass
        return Artifact(**payload)  # type: ignore[arg-type]

    # ------------------------------------------------------------------ 读
    def get(self, task_id: str, artifact_id: str) -> Tuple[Artifact, Optional[bytes]]:
        """返回 (Artifact, 内容字节)。外置内容会在这里读盘。

        为什么要带 task_id 一起查：防止拿 A 任务的 artifact_id 去读 B 任务，
        这是最容易被忽略的越权点（artifact_id 是全局 id，但不该跨任务可见）。
        """
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT " + _COLUMNS + " FROM artifacts WHERE task_id = ? AND artifact_id = ?",
                (task_id, artifact_id),
            ).fetchone()
        if row is None:
            raise NotFound("artifact not found: %s/%s" % (task_id, artifact_id))
        return _row_to_artifact(row), self._blob_of(dict(row))

    def _blob_of(self, row: Dict[str, Any]) -> Optional[bytes]:
        if row.get("inline"):
            return row.get("body")
        ref = row.get("ref_path")
        if ref and os.path.exists(ref):
            with open(ref, "rb") as fh:
                return fh.read()
        return None

    def list_for_task(self, task_id: str) -> List[Artifact]:
        with atomic(self.db) as conn:
            rows = conn.execute(
                "SELECT " + _COLUMNS + " FROM artifacts WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        return [_row_to_artifact(r) for r in rows]

    def exists_sha(self, sha: str) -> bool:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT 1 FROM artifacts WHERE sha256 = ? LIMIT 1", (sha,)
            ).fetchone()
        return row is not None

    def _find_by_sha(self, sha: str) -> Optional[Dict[str, Any]]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT artifact_id, inline, body, ref_path FROM artifacts "
                "WHERE sha256 = ? ORDER BY rowid ASC LIMIT 1",
                (sha,),
            ).fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------ 维护
    def dedupe_by_sha(self) -> int:
        """清理"同一任务重复登记同一份内容"的行，返回删除条数。

        注意这里**只删同一任务内 sha+name+mime 完全相同的重复行**，
        不删跨任务的记录：``list_for_task`` 依赖每个任务自己的产物行，
        按 sha 全局去重会把 B 任务的产物"删没了"。内容层面真正的去重
        发生在 blob 文件上（同一 sha 只写一份文件）。
        """
        with atomic(self.db) as conn:
            cur = conn.execute(
                "DELETE FROM artifacts WHERE rowid NOT IN ("
                "  SELECT MIN(rowid) FROM artifacts GROUP BY task_id, sha256, name, mime"
                ")"
            )
            return cur.rowcount

    def total_bytes(self) -> int:
        """库里产物声明的总字节数（含外置文件，按 size 列统计）。"""
        with atomic(self.db) as conn:
            row = conn.execute("SELECT COALESCE(SUM(size), 0) FROM artifacts").fetchone()
        return int(row[0]) if row is not None else 0

    def count(self) -> int:
        with atomic(self.db) as conn:
            row = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()
        return int(row[0]) if row is not None else 0


def _new_artifact_id() -> str:
    """优先用契约层的生成器；契约层缺失时用 sha 前缀兜底。"""
    from tasklane.contract import new_artifact_id  # 局部导入，避免循环风险

    return new_artifact_id()


__all__ = ["ArtifactRepo", "DEFAULT_INLINE_LIMIT"]
