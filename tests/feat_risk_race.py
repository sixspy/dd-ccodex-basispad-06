"""红测争用（basispad-06 盯市复现链）：风控解冻审批互斥。

两路并发抢同一笔 unfreeze_sleeve 审批：
- 成者：申请 approved + 簿 active，同事务落库；
- 败者：正式区零改，只允许写一条争用痕（audit action 含 race_risk_unfreeze）。
无锁双成（两个 200、两条 approved）即判红。
"""
from __future__ import annotations

import os
import sys
import threading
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

RACE_RESOURCE = "race_risk_unfreeze"


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _token(client, username: str, password: str) -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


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


def test_concurrent_approve_same_request_only_one_wins(client):
    """两路抢同一审批：恰好一成一败，败者只写争用痕，正式区零改。"""
    trader_h = {"Authorization": f"Bearer {_token(client, 'trader', 'trader123')}"}
    admin_h = {"Authorization": f"Bearer {_token(client, 'admin', 'admin123')}"}
    sleeve_id = _frozen_sleeve_id(client, admin_h)
    rid = _open_unfreeze_request(client, trader_h, sleeve_id, "RSK-RACE-01")

    barrier = threading.Barrier(2)
    results: list[dict] = []
    results_lock = threading.Lock()

    def worker():
        # 每线程独立连接/客户端，避免共享 TestClient 状态
        local = TestClient(app)
        barrier.wait()
        resp = local.post(f"/api/risk/requests/{rid}/approve", headers=admin_h)
        with results_lock:
            results.append({"status_code": resp.status_code, "body": resp.json() if resp.content else {}})

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    assert len(results) == 2, "两路争用都须返回"
    codes = [r["status_code"] for r in results]
    # 恰好一个 200；败者必须是冲突类响应，不得双成
    assert codes.count(200) == 1, f"无锁双成: {codes}"
    loser = [c for c in codes if c != 200]
    assert loser and loser[0] in (409, 500), f"败者响应码异常: {codes}"

    with dbmod.connect() as conn:
        req = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid,)).fetchone()
        sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (sleeve_id,)).fetchone()
        # 正式区只允许一次落库
        assert req["status"] == "approved"
        assert req["approved_by"] == "admin"
        assert sleeve["status"] == "active"

        # 败者只写争用痕：race_risk_unfreeze 资源名须出现在审计里
        race_logs = conn.execute(
            "SELECT * FROM audit_logs WHERE detail LIKE ? OR action LIKE ? ORDER BY id",
            (f"%{RACE_RESOURCE}%", f"%{RACE_RESOURCE}%"),
        ).fetchall()
        assert race_logs, "争用败方须留 race_risk_unfreeze 争用痕"
        # 争用痕不得冒充正式 approve
        for log in race_logs:
            assert log["action"] != "approve", "争用痕不得写成正式 approve"

        # 正式 approve 痕恰好一条
        approve_logs = conn.execute(
            "SELECT * FROM audit_logs WHERE entity='risk_request' AND entity_id=? AND action='approve'",
            (str(rid),),
        ).fetchall()
        assert len(approve_logs) == 1, "正式 approve 落痕只能一条"


def test_approve_uses_named_race_lock_resource(client):
    """锁压脚本挂载点：审批路径须经 race_risk_unfreeze 命名锁，锁视图可见。"""
    trader_h = {"Authorization": f"Bearer {_token(client, 'trader', 'trader123')}"}
    admin_h = {"Authorization": f"Bearer {_token(client, 'admin', 'admin123')}"}
    sleeve_id = _frozen_sleeve_id(client, admin_h)
    rid = _open_unfreeze_request(client, trader_h, sleeve_id, "RSK-RACE-02")

    # 先由异名持有者（trader）占住命名锁，admin 审批必须被挡（409）且正式区零改
    lock_resp = client.post(
        "/api/locks/acquire",
        headers=trader_h,
        json={"resource": f"{RACE_RESOURCE}:{rid}", "reason": "lock-press", "ttl_sec": 120},
    )
    assert lock_resp.status_code == 200, lock_resp.text

    blocked = client.post(f"/api/risk/requests/{rid}/approve", headers=admin_h)
    assert blocked.status_code == 409, blocked.text
    assert RACE_RESOURCE in blocked.json().get("detail", ""), "409 须点名 race_risk_unfreeze 锁"

    with dbmod.connect() as conn:
        req = conn.execute("SELECT * FROM risk_requests WHERE id=?", (rid,)).fetchone()
        sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (sleeve_id,)).fetchone()
        assert req["status"] == "pending"
        assert sleeve["status"] == "frozen"
        # 锁视图仍可见外部持锁
        held = [
            dict(r)
            for r in conn.execute("SELECT * FROM write_locks WHERE resource=?", (f"{RACE_RESOURCE}:{rid}",)).fetchall()
        ]
        assert held and held[0]["holder"] == "trader"

    # 持有者释放后第二人可正常批准
    client.post(
        "/api/locks/release",
        headers=trader_h,
        json={"resource": f"{RACE_RESOURCE}:{rid}"},
    )
    ok = client.post(f"/api/risk/requests/{rid}/approve", headers=admin_h)
    assert ok.status_code == 200, ok.text
