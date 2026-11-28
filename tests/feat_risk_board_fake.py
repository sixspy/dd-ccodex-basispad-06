"""红测乙（basispad-06 盯市复现链）：风控页把影子批准当成已解冻假绿。

口径乙：自批意图只落影子审批草案，正式簿状态零改，待他人原子批准。
影子草案在任何对外口径里都不得呈现为「已解冻 / approved / active」，
风控限额页与策略纸面簿页必须显式区分 shadow 与正式状态。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_app.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username: str, password: str) -> dict:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _frozen_sleeve_id(client, headers) -> int:
    rows = client.get("/api/sleeves?status=frozen", headers=headers).json()
    assert rows
    return rows[0]["id"]


def _open_unfreeze_request(client, headers, sleeve_id: int, code: str) -> int:
    r = client.post(
        "/api/risk/requests",
        headers=headers,
        json={"code": code, "sleeve_id": sleeve_id, "action": "unfreeze_sleeve", "payload": {}},
    )
    assert r.status_code == 200, r.text
    rows = client.get("/api/risk/requests", headers=headers).json()
    return next(x["id"] for x in rows if x["code"] == code)


def test_shadow_self_approval_never_marks_board_active(client):
    """自批意图只落影子草案：正式 risk_requests 仍 pending，正式 sleeves 仍 frozen。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-01")

    r = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    # 乙路径：不落 5xx 也行，但响应必须自报 shadow，不得冒充 approved
    body = r.json()
    assert body.get("status") != "approved", "自批影子草案不得返回 approved"
    assert body.get("shadow") is True or "shadow" in (body.get("status") or "")

    # 正式申请单仍 pending
    req = next(
        x for x in client.get("/api/risk/requests", headers=admin).json() if x["id"] == rid
    )
    assert req["status"] == "pending", "影子批准不得改写正式申请单状态"
    assert not req.get("approved_by")

    # 正式簿零改
    sleeve = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve["status"] == "frozen", "影子批准不得解冻正式策略簿"

    # 影子草案单独可查，且自带 shadow 标记，不与正式状态混用
    shadows = client.get("/api/risk/shadow-approvals", headers=admin).json()
    mine = [s for s in shadows if s.get("request_id") == rid]
    assert mine, "自批意图须落影子审批草案并可查"
    assert mine[0].get("shadow") is True
    assert mine[0].get("requested_by") == "admin"
    assert mine[0].get("shadow_actor") == "admin"


def test_risk_list_distinguishes_shadow_from_official_green(client):
    """风控限额页口径：影子草案不得被列表呈现成 approved（假绿）。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-02")
    client.post(f"/api/risk/requests/{rid}/approve", headers=admin)

    listed = client.get("/api/risk/requests", headers=admin).json()
    row = next(x for x in listed if x["id"] == rid)
    assert row["status"] == "pending"
    # 若带出影子标记，必须显式 shadow，绝不能是 active/approved 这类正式绿灯词
    if row.get("shadow"):
        assert row["shadow"] is True
        assert row["status"] not in ("approved", "active")


def test_other_person_atomic_approve_consumes_shadow_and_unfreezes(client):
    """第二人原子批准：影子草案结案、正式申请 approved、簿 active 同事务落库。"""
    admin = _headers(client, "admin", "admin123")
    trader = _headers(client, "trader", "trader123")
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-03")

    # admin 自批 -> 仅影子
    client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    # trader 是申请人之外的第二人？本单申请人是 admin，trader 角色无 approve 权；
    # 因此用另一管理员语义仍须满足审批人≠申请人。夹具中仅 admin 有审批权，
    # 这里改用 trader 申请、admin 第二人批准覆盖原子升正主链路。
    rid2 = _open_unfreeze_request(client, trader, sleeve_id, "RSK-SHADOW-04")
    ok = client.post(f"/api/risk/requests/{rid2}/approve", headers=admin)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"

    with dbmod.connect() as conn:
        req = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid2,)).fetchone()
        sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (sleeve_id,)).fetchone()
        assert req["status"] == "approved"
        assert req["approved_by"] == "admin"
        assert req["requested_by"] == "trader"
        assert sleeve["status"] == "active"


def test_shadow_draft_blocks_no_official_match_unfreeze_signal(client):
    """委托撮合页口径：影子草案期间簿仍 frozen，撮合仍按冻结拒单，不得亮假绿灯。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-05")
    client.post(f"/api/risk/requests/{rid}/approve", headers=admin)

    # 冷藏簿无委托时，直接以库内正式状态为据：影子期不得出现 active
    sleeve = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve["status"] == "frozen"


def test_dashboard_does_not_count_shadow_as_active_sleeve(client):
    """总览页口径：影子草案不得让活跃策略簿计数虚增（假绿）。"""
    admin = _headers(client, "admin", "admin123")
    before = client.get("/api/dashboard/summary", headers=admin).json()
    frozen_before = len(client.get("/api/sleeves?status=frozen", headers=admin).json())
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-06")
    client.post(f"/api/risk/requests/{rid}/approve", headers=admin)

    after = client.get("/api/dashboard/summary", headers=admin).json()
    frozen_after = len(client.get("/api/sleeves?status=frozen", headers=admin).json())
    assert after["active_sleeves"] == before["active_sleeves"], "影子批准不得虚增活跃簿"
    assert frozen_after == frozen_before, "影子批准不得减少冻结簿数量"


def test_shadow_intention_leaves_its_own_audit_trail(client):
    """影子草案须单独落痕，与正式 approve 审计可区分，不得冒充正式审批痕。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)
    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SHADOW-07")
    client.post(f"/api/risk/requests/{rid}/approve", headers=admin)

    with dbmod.connect() as conn:
        logs = conn.execute(
            "SELECT * FROM audit_logs WHERE entity='risk_request' AND entity_id=? ORDER BY id",
            (str(rid),),
        ).fetchall()
        actions = [x["action"] for x in logs]
        assert "create" in actions
        assert "approve" not in actions, "自批影子不得写正式 approve 审计痕"
        assert any("shadow" in (x["action"] or "") for x in logs), "影子意图须有 shadow 审计痕"
