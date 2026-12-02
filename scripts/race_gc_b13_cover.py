"""gridclear-bugfix-13 对账覆盖卡位并发压测脚本（race_gc_b13_cover）。

场景一「并发双请求压二次演算」：已对账时段，双请求同发二次正式演算，
  期望 409/409 双双被闸，正式结果行零覆盖（双成即事故）。
场景二「对账并发压结果行」：未对账时段，双请求同抢对账覆盖卡位，
  期望 200/409 一胜一负，对账标记全局唯一，正式结果行不动。

用法：python3 scripts/race_gc_b13_cover.py（需已安装 requirements）
退出码：0 全部符合预期；1 出现双成/覆盖等事故。
"""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import db  # noqa: E402
from app import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

LOCK_KEY = "对账覆盖卡位"


def _auth(c: TestClient) -> dict:
    tok = c.post("/api/login", json={"username": "dispatcher", "password": "grid123"}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _chain_to_formal(c: TestClient, h: dict, pid: int) -> int:
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post("/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"})
    assert run.status_code == 200
    snap_id = run.json()["snapshot_id"]
    assert c.post(f"/api/snapshots/{snap_id}/seal", headers=h).status_code == 200
    assert c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid}).status_code == 200
    return snap_id


def _fire_pair(path: str, payload: dict) -> list[int]:
    """并发双请求：每线程独立 TestClient，同一栅栏起跑。"""
    headers = _auth(TestClient(app))
    barrier = threading.Barrier(2, timeout=15)
    codes: list[int] = []
    guard = threading.Lock()

    def worker() -> None:
        client = TestClient(app)
        barrier.wait()
        resp = client.post(path, headers=headers, json=payload)
        with guard:
            codes.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return sorted(codes)


def _formal_rows(pid: int) -> list[tuple]:
    with db.connect() as conn:
        return conn.execute(
            """SELECT id, unit_code, energy_mwh, amount_yuan FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal' ORDER BY id""",
            (pid,),
        ).fetchall()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="race_gc_b13_cover_"))
    db.DB_PATH = tmp / "race.db"
    db.init_db()
    c = TestClient(app)
    h = _auth(c)
    failures: list[str] = []

    # 场景二先做（未对账抢卡位），场景一后对（已对账压二次演算）。
    pid = _first_period(c, h)
    snap_id = _chain_to_formal(c, h, pid)
    formal_before = _formal_rows(pid)

    print(f"[race] 时段 period:{pid} 已建正式结果行 {len(formal_before)} 条，快照 snapshot:{snap_id}")

    codes = _fire_pair("/api/settlements/reconcile", {"period_id": pid, "note": "并发对账压测"})
    print(f"[race] 场景二 对账并发抢卡位 -> {codes}（期望 [200, 409]）")
    if codes != [200, 409]:
        failures.append(f"对账覆盖卡位双成/双败: {codes}")
    with db.connect() as conn:
        marks = conn.execute(
            "SELECT lock_key FROM reconcile_marks WHERE period_id=?", (pid,)
        ).fetchall()
    if len(marks) != 1 or marks[0]["lock_key"] != f"{LOCK_KEY}:period:{pid}":
        failures.append(f"对账标记不唯一或卡位键缺失: {[dict(m) for m in marks]}")
    if _formal_rows(pid) != formal_before:
        failures.append("对账并发压测撼动了正式结果行")

    codes = _fire_pair("/api/clearings/run", {"period_id": pid, "run_mode": "formal"})
    print(f"[race] 场景一 并发双请求压二次演算 -> {codes}（期望 [409, 409]）")
    if codes != [409, 409]:
        failures.append(f"已对账二次演算双成: {codes}")
    with db.connect() as conn:
        runs = conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=?", (pid,)
        ).fetchone()["c"]
    if runs != 1:
        failures.append(f"被闸演算留下流水: runs={runs}")
    if _formal_rows(pid) != formal_before:
        failures.append("二次演算覆盖了正式结果行")

    if failures:
        print("[race] FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("[race] PASS 对账覆盖卡位单赢，已对账结果零覆盖")
    return 0


if __name__ == "__main__":
    sys.exit(main())
