"""红测甲（basispad-06 盯市复现链）：申请人自批解冻申请。

全仓统一口径乙：自批意图只落影子审批草案，正式策略簿状态零改；
非 pending 则整笔拒写。本测钉死「正式区零改」：自批不得把正式策略簿
写成 active，也不得把申请单写成 approved。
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
    assert rows, "夹具须含 frozen 策略簿（冷藏观察簿 SLV-COLD）"
    return rows[0]["id"]


def _open_unfreeze_request(client, headers, sleeve_id: int, code: str) -> int:
    r = client.post(
        "/api/risk/requests",
        headers=headers,
        json={"code": code, "sleeve_id": sleeve_id, "action": "unfreeze_sleeve", "payload": {}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    rows = client.get("/api/risk/requests", headers=headers).json()
    return next(x["id"] for x in rows if x["code"] == code)


def test_self_approve_unfreeze_leaves_official_board_frozen(client):
    """申请人自批解冻：整笔拒写，正式策略簿零改，仍为 frozen。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)

    rid = _open_unfreeze_request(client, admin, sleeve_id, "RSK-SELF-01")

    # 申请人 admin 自己点批准 —— 乙路径：只落影子草案，正式区零改
    r = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    if r.status_code == 200:
        body = r.json()
        assert body.get("shadow") is True and body.get("status") == "shadow", r.text
    else:
        assert r.status_code in (403, 409), r.text

    # 正式策略簿状态零改
    sleeve = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve["status"] == "frozen", "自批后正式策略簿不得变 active"

    # 申请单仍是 pending，approved_by 留空
    req = next(
        x for x in client.get("/api/risk/requests", headers=admin).json() if x["id"] == rid
    )
    assert req["status"] == "pending", "自批不得把申请单写成 approved"
    assert not req.get("approved_by"), "自批不得落 approved_by"


def test_patch_sleeve_cannot_self_unfreeze_frozen_board(client):
    """策略簿 PATCH 不得成为单人解冻的旁路：frozen 簿不能被直接改成 active。"""
    admin = _headers(client, "admin", "admin123")
    sleeve_id = _frozen_sleeve_id(client, admin)

    r = client.patch(f"/api/sleeves/{sleeve_id}", headers=admin, json={"status": "active"})
    assert r.status_code in (403, 409), r.text

    sleeve = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve["status"] == "frozen", "PATCH 旁路不得单人解冻正式簿"


def test_approve_non_pending_request_is_rejected_and_board_untouched(client):
    """非 pending 申请整笔拒写：已决申请重复批准不得改任何正式状态。"""
    admin = _headers(client, "admin", "admin123")
    trader = _headers(client, "trader", "trader123")
    sleeve_id = _frozen_sleeve_id(client, admin)

    rid = _open_unfreeze_request(client, trader, sleeve_id, "RSK-SELF-02")

    # 第二人（admin ≠ trader）批准，正式解冻
    ok = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    assert ok.status_code == 200, ok.text
    sleeve = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve["status"] == "active"

    # 重复批准同一已决申请：整笔拒写，簿状态零改
    again = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    assert again.status_code in (403, 409), again.text
    sleeve2 = client.get(f"/api/sleeves/{sleeve_id}", headers=admin).json()
    assert sleeve2["status"] == "active"


def test_other_admin_approve_unfreezes_in_one_transaction(client):
    """绿线锚点：审批人≠申请人时，批准同事务把簿状态改 active 并双签落痕。"""
    admin = _headers(client, "admin", "admin123")
    trader = _headers(client, "trader", "trader123")
    sleeve_id = _frozen_sleeve_id(client, admin)

    rid = _open_unfreeze_request(client, trader, sleeve_id, "RSK-SELF-03")
    r = client.post(f"/api/risk/requests/{rid}/approve", headers=admin)
    assert r.status_code == 200, r.text

    # 审批人与簿状态联查：同一事务后两边一致
    with dbmod.connect() as conn:
        req = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid,)).fetchone()
        sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (sleeve_id,)).fetchone()
        assert req["status"] == "approved"
        assert req["requested_by"] == "trader"
        assert req["approved_by"] == "admin"
        assert req["requested_by"] != req["approved_by"]
        assert sleeve["status"] == "active"
        # 双签落痕：申请与批准各一条审计
        logs = conn.execute(
            "SELECT * FROM audit_logs WHERE entity='risk_request' AND entity_id=? ORDER BY id",
            (str(rid),),
        ).fetchall()
        actions = [x["action"] for x in logs]
        assert "create" in actions and "approve" in actions
        approve_log = next(x for x in logs if x["action"] == "approve")
        assert approve_log["actor"] == "admin"
        # 簿状态变更也须有审计痕
        sleeve_logs = conn.execute(
            "SELECT * FROM audit_logs WHERE entity='sleeve' AND entity_id=? ORDER BY id",
            (str(sleeve_id),),
        ).fetchall()
        assert any(x["detail"] is not None for x in sleeve_logs)
