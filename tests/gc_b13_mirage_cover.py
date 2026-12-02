"""gridclear-bugfix-13 失败测乙：出清看板把二次演算显示成首次（覆盖假通）。

夹具「已对账结果被二次演算覆盖」的另一册：对账完成意味着结果已对外确认，
看板必须钉住对账版快照；对账后的二次演算只是新草稿，绝不允许在看板上
冒充首次正式结果（假通）。本册与对账行覆盖（gc_b13_reconcile_cover）分册，
各自盯各自的修复点，禁止单点救齐三红。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

BUGFIX_ID = "gridclear-bugfix-13"
LOCK_KEY = "对账覆盖卡位"

_MARK_DDL = """
CREATE TABLE IF NOT EXISTS reconcile_marks(
  period_id INTEGER PRIMARY KEY,
  snapshot_id INTEGER NOT NULL,
  last_run_id INTEGER NOT NULL DEFAULT 0,
  lock_key TEXT NOT NULL,
  note TEXT,
  reconciled_by TEXT NOT NULL,
  reconciled_at TEXT NOT NULL
);
"""


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _auth(c: TestClient, user="dispatcher", password="grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_open_period(c: TestClient) -> int:
    return c.get("/api/market/periods", headers=_auth(c)).json()["items"][0]["id"]


def _chain_to_formal(c: TestClient, h: dict, pid: int) -> tuple[int, float]:
    """关闸→正式出清→封存→正式结算回写，返回（快照号， 对账版边际价）。"""
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    assert run.status_code == 200
    body = run.json()
    snap_id = body["snapshot_id"]
    assert c.post(f"/api/snapshots/{snap_id}/seal", headers=h).status_code == 200
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 200
    return snap_id, float(body["marginal_price_yuan_mwh"])


def _plant_reconcile_mark(pid: int, snap_id: int) -> None:
    """夹具「已对账结果被二次演算覆盖」：落下对账标记（对账覆盖卡位）。"""
    with connect() as conn:
        conn.execute(_MARK_DDL)
        last_run = conn.execute(
            "SELECT COALESCE(MAX(id),0) m FROM clearing_runs WHERE period_id=?", (pid,)
        ).fetchone()["m"]
        conn.execute(
            """INSERT INTO reconcile_marks(period_id,snapshot_id,last_run_id,lock_key,note,
               reconciled_by,reconciled_at) VALUES (?,?,?,?,?,?,?)""",
            (
                pid,
                snap_id,
                last_run,
                f"{LOCK_KEY}:period:{pid}",
                f"{BUGFIX_ID} 夹具：已对账结果被二次演算覆盖",
                "dispatcher",
                now_iso(),
            ),
        )
        conn.commit()


def _dashboard(c: TestClient, h: dict, pid: int) -> dict:
    resp = c.get(f"/api/market/dashboard/{pid}", headers=h)
    assert resp.status_code == 200
    return resp.json()


def test_dashboard_pins_reconciled_snapshot_after_second_run():
    """对账后二次演算（新草稿）不得顶掉看板上的对账版快照。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id, _price = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)

    trial = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial", "price_cap": 300.0},
    )
    assert trial.status_code == 200, "对账后只允许开新草稿号复算"

    board = _dashboard(c, h, pid)
    assert board["reconciled"] is True, "看板必须暴露对账态"
    assert board["reconcile_snapshot_id"] == snap_id
    assert board["latest_snapshot"]["id"] == snap_id, (
        "看板把二次演算草稿显示成首次正式结果（覆盖假通）"
    )
    assert board["latest_snapshot"]["snapshot_status"] == "sealed"
    assert board["post_reconcile_draft_runs"] >= 1, "对账后草稿演算须单独计数展示"
    assert board["latest_run_is_post_reconcile_draft"] is True


def test_dashboard_marginal_price_stays_reconciled_version():
    """对账版边际价是对外确认值，二次演算的不同价格不得上板冒充。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id, reconciled_price = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)

    trial = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial", "price_cap": 300.0},
    )
    trial_price = float(trial.json()["marginal_price_yuan_mwh"])
    assert trial_price != reconciled_price, "夹具须构造出与对账版不同的草稿价"

    board = _dashboard(c, h, pid)
    shown = float(board["latest_snapshot"]["marginal_price"])
    assert shown == reconciled_price, "看板边际价必须保持对账版"
    assert shown != trial_price, "看板把二次演算草稿价显示成首次价（假通）"


def test_dashboard_before_reconcile_still_shows_latest():
    """特性留存：未对账时看板仍展示最新快照（修复不得误伤正常链路）。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    snap_id = run.json()["snapshot_id"]
    assert c.post(f"/api/snapshots/{snap_id}/seal", headers=h).status_code == 200

    trial = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "trial"})
    trial_snap = trial.json()["snapshot_id"]

    board = _dashboard(c, h, pid)
    assert board["reconciled"] is False
    assert board["latest_snapshot"]["id"] == trial_snap, "未对账时看板照旧跟最新快照"
    assert board["post_reconcile_draft_runs"] == 0


def test_draft_snapshot_never_disguised_as_sealed():
    """二次演算草稿在快照册里仍是 trial，对账版仍是 sealed，不得换位。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id, _price = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)

    trial = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial", "price_cap": 300.0},
    )
    trial_snap = trial.json()["snapshot_id"]

    snaps = {
        s["id"]: s
        for s in c.get("/api/snapshots", headers=h).json()["items"]
        if s["period_id"] == pid
    }
    assert snaps[snap_id]["snapshot_status"] == "sealed", "对账版快照须保持封存"
    assert snaps[trial_snap]["snapshot_status"] == "trial", "二次演算只能留在草稿册"
    assert snaps[trial_snap]["run_mode"] == "trial"
