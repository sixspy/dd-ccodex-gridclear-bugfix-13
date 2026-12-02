"""gridclear-bugfix-13 争用失败测：抢「对账覆盖卡位」双成。

对账覆盖卡位是每时段唯一的原子槽位：两个并发请求同时抢卡位，
必须一胜一负（200/409），绝不允许双成。同理，对账标记落下后，
并发双请求压二次正式演算必须双双被闸（409/409），双成即事故。
配套压测脚本：scripts/race_gc_b13_cover.py。
"""
from __future__ import annotations

import threading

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


def _chain_to_formal(c: TestClient, h: dict, pid: int) -> int:
    """关闸→正式出清→封存→正式结算回写，返回已封存快照号。"""
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    assert run.status_code == 200
    snap_id = run.json()["snapshot_id"]
    assert c.post(f"/api/snapshots/{snap_id}/seal", headers=h).status_code == 200
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 200
    return snap_id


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


def _fire_concurrent(path: str, payload: dict, n: int = 2) -> list[int]:
    """并发双请求：每线程独立 TestClient，同一栅栏同时起跑。"""
    headers = _auth(TestClient(app))
    barrier = threading.Barrier(n, timeout=15)
    codes: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        client = TestClient(app)
        barrier.wait()
        resp = client.post(path, headers=headers, json=payload)
        with lock:
            codes.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "并发请求未在限时内返回"
    return sorted(codes)


def _formal_rows(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal' ORDER BY id""",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def _mark_rows(pid: int) -> list[dict]:
    with connect() as conn:
        conn.execute(_MARK_DDL)
        rows = conn.execute(
            "SELECT * FROM reconcile_marks WHERE period_id=?", (pid,)
        ).fetchall()
    return [dict(r) for r in rows]


def test_concurrent_reconcile_single_winner():
    """争用失败测：双请求同抢对账覆盖卡位，必须一胜一负，双成即败。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    _chain_to_formal(c, h, pid)
    formal_before = _formal_rows(pid)

    codes = _fire_concurrent("/api/settlements/reconcile", {"period_id": pid, "note": "并发对账"})
    assert codes == [200, 409], f"对账覆盖卡位只允许一个赢家，实际双成/双败: {codes}"

    marks = _mark_rows(pid)
    assert len(marks) == 1, "对账标记必须全局唯一"
    assert marks[0]["lock_key"] == f"{LOCK_KEY}:period:{pid}"
    assert _formal_rows(pid) == formal_before, "争用不得撼动对账结果行"

    ok = c.get("/api/audit/logs", headers=h, params={"action": "对账确认"}).json()["items"]
    assert len([a for a in ok if a["target"] == f"period:{pid}"]) == 1
    busy = c.get("/api/audit/logs", headers=h, params={"action": "争用失败"}).json()["items"]
    assert any(f"{LOCK_KEY}:period:{pid}" in (a["target"] or "") for a in busy), (
        "败方争用必须留痕到操作审计"
    )


def test_concurrent_second_formal_runs_both_blocked():
    """已对账后并发双请求压二次正式演算：必须双双被闸，双成即事故。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)
    _plant_reconcile_mark(pid, snap_id)
    formal_before = _formal_rows(pid)
    with connect() as conn:
        runs_before = conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=?", (pid,)
        ).fetchone()["c"]

    codes = _fire_concurrent("/api/clearings/run", {"period_id": pid, "run_mode": "formal"})
    assert codes == [409, 409], f"已对账时段二次演算双成，覆盖闸失效: {codes}"

    with connect() as conn:
        runs_after = conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=?", (pid,)
        ).fetchone()["c"]
    assert runs_after == runs_before, "被闸演算不得留下流水"
    assert _formal_rows(pid) == formal_before, "正式结果必须零覆盖"


def test_sequential_double_reconcile_second_rejected():
    """顺序双对账：第一笔落卡位，第二笔 409，卡位记录保持唯一。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_open_period(c)
    snap_id = _chain_to_formal(c, h, pid)

    first = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid})
    assert first.status_code == 200
    assert first.json()["snapshot_id"] == snap_id
    second = c.post("/api/settlements/reconcile", headers=h, json={"period_id": pid})
    assert second.status_code == 409, "对账覆盖卡位已被占用，重复对账必须失败"

    marks = _mark_rows(pid)
    assert len(marks) == 1
    assert marks[0]["snapshot_id"] == snap_id
    assert marks[0]["reconciled_by"] == "dispatcher"
