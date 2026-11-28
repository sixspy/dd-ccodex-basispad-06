"""写路径资源锁。

双轨互斥：
- 进程内 threading.Lock 闸门：同进程并发（含 TestClient 多线程）在入口即串行化，
  败方立即拿 409，不与 SQLite 写锁互相阻塞；
- write_locks 表：跨进程/压测脚本可见的持锁视图，TTL 语义保留。
basispad-06 审批路径挂 race_risk_unfreeze 命名资源，争用败方只写争用痕。
"""
from __future__ import annotations

import threading
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/locks", tags=["locks"])

# 资源名 -> 进程内互斥闸门
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(resource: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(resource)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[resource] = lock
        return lock


class LockBody(BaseModel):
    resource: str
    reason: str = ""
    ttl_sec: int = 120


class ResourceBusy(HTTPException):
    def __init__(self, resource: str, holder: str):
        super().__init__(409, f"资源锁定中: {resource} by {holder}")
        self.resource = resource
        self.holder = holder


def acquire_lock(conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120) -> None:
    now = time.time()
    conn.execute("DELETE FROM write_locks WHERE expires_at < ?", (now,))
    row = conn.execute("SELECT * FROM write_locks WHERE resource=?", (resource,)).fetchone()
    if row and row["holder"] != holder and row["expires_at"] > now:
        raise ResourceBusy(resource, row["holder"])
    conn.execute("DELETE FROM write_locks WHERE resource=?", (resource,))
    conn.execute(
        "INSERT INTO write_locks(resource,holder,reason,expires_at) VALUES(?,?,?,?)",
        (resource, holder, reason, now + ttl_sec),
    )


def release_lock(conn, resource: str, holder: str) -> None:
    conn.execute("DELETE FROM write_locks WHERE resource=? AND holder=?", (resource, holder))


class named_guard:
    """上下文管理器：进程内闸门 + 库内命名锁双轨，败方抛 ResourceBusy。

    用法::

        with named_guard(conn, "race_risk_unfreeze:3", "admin"):
            ...  # 临界区，同一连接内提交
    """

    def __init__(self, conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120):
        self.conn = conn
        self.resource = resource
        self.holder = holder
        self.reason = reason
        self.ttl_sec = ttl_sec
        self._gate = _process_lock(resource)
        self._entered_gate = False

    def __enter__(self):
        # 非阻塞抢闸门：抢不到说明同进程另一路正在临界区
        if not self._gate.acquire(blocking=False):
            raise ResourceBusy(self.resource, self.holder)
        self._entered_gate = True
        try:
            acquire_lock(self.conn, self.resource, self.holder, self.reason, self.ttl_sec)
        except HTTPException:
            # 库内命名锁被异名持有者占用：释放本路闸门，避免后续自锁
            self._gate.release()
            self._entered_gate = False
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            release_lock(self.conn, self.resource, self.holder)
        finally:
            if self._entered_gate:
                self._gate.release()
                self._entered_gate = False
        return False


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_locks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@router.post("/acquire")
def api_acquire(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        acquire_lock(conn, body.resource, user["username"], body.reason, body.ttl_sec)
        conn.commit()
    return {"ok": True, "resource": body.resource, "holder": user["username"]}


@router.post("/release")
def api_release(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release_lock(conn, body.resource, user["username"])
        conn.commit()
    return {"ok": True}
