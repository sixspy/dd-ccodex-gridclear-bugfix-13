"""gridclear-bugfix-13 失败测甲：已对账正式出清结果被二次演算覆盖。

夹具「已对账结果被二次演算覆盖」：关闸 → 正式出清 → 封存快照 → 正式结算回写
→ 落下对账标记（对账覆盖卡位）。随后模拟二次演算覆盖链路，断言甲写法落库语义：
- 对账态核验与演算覆盖闸须同事务：已对账则二次正式演算整笔失败（409），
  正式结果零覆盖（行数、行号、电量、金额逐项不变）；
- 对账标记一旦落下，二次演算只能开新草稿号（trial），不得再落正式封存链；
- 对账确认接口本身幂等受卡位保护：重复对账 409，且全程留痕可审计。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

BUGFIX_ID = "gridclear-bugfix-13"
LOCK_KEY = "对账覆盖卡位"

# 夹具建账 DDL：与正式落库结构保持一致（period_id 主键即对账覆盖卡位）。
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


def _chain_to_formal(c: TestClient, h: dict, pid: int) -> int:
    """跑通 关闸→正式出清→封存→正式结算回写，返回已封存快照号。"""
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    assert run.status_code == 200
    snap_id = run.json()["snapshot_id"]
    assert c.post(f"/api/snapshots/{snap_id}/seal", headers=h).status_code == 200
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 200
    assert post.json()["inserted"] >= 1
    return snap_id


def _plant_reconcile_mark(pid: int, snap_id: int) -> None:
    """夹具「已对账结果被二次演算覆盖」：直接落下对账标记（对账覆盖卡位）。"""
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


def _formal_rows(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal' ORDER BY id""",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def _row_count(table: str, pid: int) -> int:
    with connect() as conn:
        return conn.execute(
            f"SELECT COUNT(*) c FROM {table} WHERE period_id=?", (pid,)
        ).fetchone()["c"]


def test_reconciled_period_rejects_second_formal_run():
    """已对账时段的二次正式演算必须被演算覆盖闸整笔拦下（同事务失败）。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)

    runs_before = _row_count("clearing_runs", pid)
    snaps_before = _row_count("clearing_snapshots", pid)
    formal_before = _formal_rows(pid)

    resp = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    assert resp.status_code == 409, "已对账结果禁止二次演算覆盖：正式演算须整笔失败"
    assert _row_count("clearing_runs", pid) == runs_before, "拦截后不得新增演算流水"
    assert _row_count("clearing_snapshots", pid) == snaps_before, "拦截后不得新增快照"
    assert _formal_rows(pid) == formal_before, "正式出清结果必须零覆盖"

    audits = c.get("/api/audit/logs", headers=h, params={"action": "二次演算拦截"}).json()["items"]
    assert any(a["target"] == f"period:{pid}" for a in audits), "拦截必须留痕到操作审计"


def test_formal_rows_survive_second_run_seal_and_repost():
    """覆盖链全走一遍（再演算→再封存→再回写），正式结算行逐项零覆盖。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)
    formal_before = _formal_rows(pid)
    assert len(formal_before) >= 1

    c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    for s in c.get("/api/snapshots", headers=h).json()["items"]:
        if s["period_id"] == pid and s["snapshot_status"] == "pending_seal":
            c.post(f"/api/snapshots/{s['id']}/seal", headers=h)
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 409, "已对账后禁止正式结算二次回写"
    assert _formal_rows(pid) == formal_before, "对账行被二次演算链路覆盖"


def test_second_run_after_reconcile_only_opens_new_draft():
    """补强核对一三：对账标记落下后，二次演算只能开新草稿号（trial）。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)
    formal_before = _formal_rows(pid)

    resp = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "trial"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_mode"] == "trial"
    assert body["persisted_formal_snapshot"] is False, "草稿演算不得落正式封存链"
    seal = c.post(f"/api/snapshots/{body['snapshot_id']}/seal", headers=h)
    assert seal.status_code == 409, "试算草稿快照不可封存升正"
    assert _formal_rows(pid) == formal_before


def test_reconcile_api_marks_period_and_rejects_repeat():
    """对账确认接口：落卡位、留痕、重复对账 409。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)

    resp = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid, "note": "月末对账"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["reconciled"] is True
    assert body["snapshot_id"] == snap_id
    assert body["lock_key"] == f"{LOCK_KEY}:period:{pid}"

    again = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid})
    assert again.status_code == 409, "对账覆盖卡位不可重复抢占"

    audits = c.get("/api/audit/logs", headers=h, params={"action": "对账确认"}).json()["items"]
    hits = [a for a in audits if a["target"] == f"period:{pid}"]
    assert len(hits) == 1, "对账确认必须且只能留痕一次"


def test_reconcile_requires_sealed_snapshot_and_formal_rows():
    """对账前置：须已封存快照且有正式结算行；只读账号禁入。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)

    early = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid})
    assert early.status_code == 409, "无封存快照无正式行，不可对账"

    c.post(f"/api/gates/{pid}/close", headers=h)
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    c.post(f"/api/snapshots/{run.json()['snapshot_id']}/seal", headers=h)
    no_formal = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid})
    assert no_formal.status_code == 409, "无正式结算行，不可对账"

    vh = _auth(c, "viewer", "view123")
    denied = c.post("/api/settlements/reconcile", headers=vh, json={"period_id": pid})
    assert denied.status_code == 403
