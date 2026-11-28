"""风控限额与双人审批。

basispad-06：解冻策略簿必须 pending 申请且审批人≠申请人，通过后同事务改簿状态。
口径乙：自批意图只落影子审批草案（risk_shadow_approvals），正式簿状态零改，
待他人原子批准。审批路径经 race_risk_unfreeze 命名锁互斥，争用败方只写争用痕。
"""
from __future__ import annotations

import json
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from locks import ResourceBusy, named_guard
from models import RISK_ACTIONS
from policies import assert_writable_role

router = APIRouter(prefix="/api/risk", tags=["risk"])

RACE_RESOURCE_PREFIX = "race_risk_unfreeze"


class LimitBody(BaseModel):
    sleeve_id: int
    instrument_id: int | None = None
    max_position: float
    max_order_notional: float


class RiskReqBody(BaseModel):
    code: str
    sleeve_id: int
    action: str
    payload: dict = {}


def _race_resource(rid: int) -> str:
    return f"{RACE_RESOURCE_PREFIX}:{rid}"


@router.get("/limits")
def list_limits(user=Depends(current_user)):
    with connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM risk_limits ORDER BY id").fetchall()]


@router.post("/limits")
def upsert_limit(body: LimitBody, user=Depends(require_roles("admin"))):
    with connect() as conn:
        existing = conn.execute(
            "SELECT * FROM risk_limits WHERE sleeve_id=? AND IFNULL(instrument_id,-1)=IFNULL(?, -1)",
            (body.sleeve_id, body.instrument_id),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE risk_limits SET max_position=?, max_order_notional=?, status='active' WHERE id=?",
                (body.max_position, body.max_order_notional, existing["id"]),
            )
            lid = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO risk_limits(sleeve_id,instrument_id,max_position,max_order_notional,status)"
                " VALUES(?,?,?,?,?)",
                (body.sleeve_id, body.instrument_id, body.max_position, body.max_order_notional, "active"),
            )
            lid = cur.lastrowid
        audit(conn, user["username"], "upsert", "risk_limit", lid, f"sleeve={body.sleeve_id}")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM risk_limits WHERE id=?", (lid,)).fetchone())


@router.get("/requests")
def list_requests(status: str | None = None, user=Depends(current_user)):
    sql = "SELECT * FROM risk_requests"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC"
    with connect() as conn:
        rows = []
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            shadow = conn.execute(
                "SELECT 1 FROM risk_shadow_approvals WHERE request_id=? AND consumed=0",
                (d["id"],),
            ).fetchone()
            d["shadow"] = bool(shadow)
            rows.append(d)
        return rows


@router.get("/shadow-approvals")
def list_shadow_approvals(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM risk_shadow_approvals ORDER BY id DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["shadow"] = True
            out.append(d)
        return out


@router.post("/requests")
def create_request(body: RiskReqBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    if body.action not in RISK_ACTIONS:
        raise HTTPException(400, f"action 须为 {RISK_ACTIONS}")
    with connect() as conn:
        if conn.execute("SELECT 1 FROM risk_requests WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "code 已存在")
        now = time.time()
        cur = conn.execute(
            "INSERT INTO risk_requests(code,sleeve_id,action,payload_json,status,requested_by,approved_by,created_at,decided_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                body.code,
                body.sleeve_id,
                body.action,
                json.dumps(body.payload, ensure_ascii=False),
                "pending",
                user["username"],
                None,
                now,
                None,
            ),
        )
        rid = cur.lastrowid
        audit(conn, user["username"], "create", "risk_request", rid, body.code)
        conn.commit()
        return {"id": rid, "status": "pending"}


def _apply_decision(conn, row, payload: dict, actor: str) -> None:
    """正式写路径：簿状态/限额与申请单在同一事务内联查改写。"""
    if row["action"] == "freeze_sleeve":
        conn.execute("UPDATE sleeves SET status='frozen' WHERE id=?", (row["sleeve_id"],))
        audit(conn, actor, "freeze", "sleeve", row["sleeve_id"], f"risk_request={row['code']}")
    elif row["action"] == "unfreeze_sleeve":
        conn.execute("UPDATE sleeves SET status='active' WHERE id=?", (row["sleeve_id"],))
        audit(conn, actor, "unfreeze", "sleeve", row["sleeve_id"], f"risk_request={row['code']}")
    elif row["action"] in ("raise_limit", "cut_limit"):
        max_pos = float(payload.get("max_position", 0))
        max_notional = float(payload.get("max_order_notional", 0))
        inst = payload.get("instrument_id")
        existing = conn.execute(
            "SELECT * FROM risk_limits WHERE sleeve_id=? AND IFNULL(instrument_id,-1)=IFNULL(?, -1)",
            (row["sleeve_id"], inst),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE risk_limits SET max_position=?, max_order_notional=? WHERE id=?",
                (max_pos, max_notional, existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO risk_limits(sleeve_id,instrument_id,max_position,max_order_notional,status)"
                " VALUES(?,?,?,?,?)",
                (row["sleeve_id"], inst, max_pos, max_notional, "active"),
            )


def _record_race_loss(rid: int, actor: str, reason: str) -> None:
    """争用败方落痕：独立短连接有界重试，等胜者事务释放 SQLite 写锁后成功；
    只写争用痕，不改任何正式区。遇长持外部锁则有界放弃，不拖垮后续请求。"""
    deadline = time.time() + 1.5
    while True:
        try:
            trace_conn = connect()
            try:
                trace_conn.execute("PRAGMA busy_timeout=800")
                audit(
                    trace_conn,
                    actor,
                    "race_lost",
                    "risk_request",
                    rid,
                    f"{RACE_RESOURCE_PREFIX} contention lost by {actor}: {reason}",
                )
                trace_conn.commit()
                return
            finally:
                trace_conn.close()
        except sqlite3.OperationalError:
            if time.time() >= deadline:
                return
            time.sleep(0.05)


@router.post("/requests/{rid}/approve")
def approve_request(rid: int, user=Depends(require_roles("admin"))):
    resource = _race_resource(rid)
    with connect() as conn:
        try:
            with named_guard(conn, resource, user["username"], "approve"):
                row = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid,)).fetchone()
                if not row:
                    raise HTTPException(404, "申请不存在")
                if row["status"] != "pending":
                    raise HTTPException(409, "非 pending")
                now = time.time()

                # 口径乙：申请人自批意图只落影子草案，正式簿零改
                if row["requested_by"] == user["username"]:
                    conn.execute(
                        "INSERT OR IGNORE INTO risk_shadow_approvals"
                        "(request_id,sleeve_id,action,requested_by,shadow_actor,consumed,created_at)"
                        " VALUES(?,?,?,?,?,0,?)",
                        (
                            rid,
                            row["sleeve_id"],
                            row["action"],
                            row["requested_by"],
                            user["username"],
                            now,
                        ),
                    )
                    audit(
                        conn,
                        user["username"],
                        "shadow_self_approve",
                        "risk_request",
                        rid,
                        f"shadow draft only; official board untouched; {row['code']}",
                    )
                    conn.commit()
                    return {
                        "ok": True,
                        "status": "shadow",
                        "shadow": True,
                        "message": "自批意图仅落影子草案，正式簿状态零改，待他人原子批准",
                    }

                payload = json.loads(row["payload_json"] or "{}")
                # 正式写路径：簿状态/限额 + 申请单 + 影子结案，同一事务提交
                _apply_decision(conn, row, payload, user["username"])
                conn.execute(
                    "UPDATE risk_requests SET status='approved', approved_by=?, decided_at=? WHERE id=?",
                    (user["username"], now, rid),
                )
                conn.execute(
                    "UPDATE risk_shadow_approvals SET consumed=1 WHERE request_id=?",
                    (rid,),
                )
                audit(conn, user["username"], "approve", "risk_request", rid, row["code"])
                conn.commit()
                return {"ok": True, "status": "approved"}
        except ResourceBusy as busy:
            # 争用败方：进程内闸门即挡，正式区零改，独立连接只写争用痕
            _record_race_loss(rid, user["username"], f"blocked by {busy.holder}")
            raise HTTPException(409, f"审批互斥争用败方: {busy.detail}")


@router.post("/requests/{rid}/reject")
def reject_request(rid: int, user=Depends(require_roles("admin"))):
    resource = _race_resource(rid)
    with connect() as conn:
        try:
            with named_guard(conn, resource, user["username"], "reject"):
                row = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid,)).fetchone()
                if not row:
                    raise HTTPException(404, "申请不存在")
                if row["status"] != "pending":
                    raise HTTPException(409, "非 pending")
                # 拒绝同样禁止申请人单人决断
                if row["requested_by"] == user["username"]:
                    raise HTTPException(409, "禁止自批自决")
                conn.execute(
                    "UPDATE risk_requests SET status='rejected', approved_by=?, decided_at=? WHERE id=?",
                    (user["username"], time.time(), rid),
                )
                conn.execute(
                    "UPDATE risk_shadow_approvals SET consumed=1 WHERE request_id=?",
                    (rid,),
                )
                audit(conn, user["username"], "reject", "risk_request", rid, row["code"])
                conn.commit()
                return {"ok": True, "status": "rejected"}
        except ResourceBusy as busy:
            _record_race_loss(rid, user["username"], f"blocked by {busy.holder}")
            raise HTTPException(409, f"审批互斥争用败方: {busy.detail}")
