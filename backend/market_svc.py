"""交易日历、主体、机组与申报曲线查询。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_trader_or_dispatcher, require_user
from db import connect, now_iso, reconcile_mark_for_period, write_audit

router = APIRouter(tags=["market"])


class BidSegmentIn(BaseModel):
    period_id: int
    unit_code: str
    segment_no: int
    price_yuan_mwh: float
    quantity_mwh: float


@router.get("/api/market/days")
def market_days(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_days ORDER BY trade_date DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/periods")
def delivery_periods(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/participants")
def participants(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM participants ORDER BY participant_key"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/units")
def generating_units(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gu.*, p.participant_name AS owner_name
               FROM generating_units gu
               LEFT JOIN participants p ON p.participant_key=gu.owner_key
               ORDER BY gu.unit_code"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/bids/{period_id}")
def bids_for_period(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT bs.*, gu.unit_name, gu.fuel_type
               FROM bid_segments bs
               JOIN generating_units gu ON gu.unit_code=bs.unit_code
               WHERE bs.period_id=?
               ORDER BY bs.unit_code, bs.segment_no""",
            (period_id,),
        ).fetchall()
    return {"period_id": period_id, "items": [dict(r) for r in rows]}


@router.post("/api/market/bids")
def submit_bid(body: BidSegmentIn, authorization: AuthHeader):
    user = require_trader_or_dispatcher(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (body.period_id,)
        ).fetchone()
        if gate and gate["state"] == "closed":
            raise HTTPException(409, "申报闸已关，不可再报")
        conn.execute(
            """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
               quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(period_id,unit_code,segment_no) DO UPDATE SET
                 price_yuan_mwh=excluded.price_yuan_mwh,
                 quantity_mwh=excluded.quantity_mwh,
                 submitted_by=excluded.submitted_by,
                 submitted_at=excluded.submitted_at""",
            (
                body.period_id,
                body.unit_code,
                body.segment_no,
                body.price_yuan_mwh,
                body.quantity_mwh,
                "submitted",
                user,
                now_iso(),
            ),
        )
        write_audit(conn, user, "提交报价段", body.unit_code, body.model_dump())
        conn.commit()
    return {"saved": True}


@router.get("/api/market/dashboard/{period_id}")
def period_dashboard(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        per = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE dp.id=?""",
            (period_id,),
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")
        snap = conn.execute(
            """SELECT * FROM clearing_snapshots WHERE period_id=?
               ORDER BY id DESC LIMIT 1""",
            (period_id,),
        ).fetchone()
        # BUGFIX-13 看板显位：对账完成意味着结果已对外确认，看板钉住对账版快照；
        # 对账后的二次演算只是新草稿，单独计数展示，不得冒充首次正式结果。
        mark = reconcile_mark_for_period(conn, period_id)
        if mark:
            pinned = conn.execute(
                "SELECT * FROM clearing_snapshots WHERE id=?",
                (mark["snapshot_id"],),
            ).fetchone()
            if pinned:
                snap = pinned
        latest_run = conn.execute(
            """SELECT id, run_mode FROM clearing_runs WHERE period_id=?
               ORDER BY id DESC LIMIT 1""",
            (period_id,),
        ).fetchone()
        post_reconcile_drafts = 0
        if mark:
            post_reconcile_drafts = conn.execute(
                "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND id>?",
                (period_id, mark["last_run_id"]),
            ).fetchone()["c"]
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
        ).fetchone()
        lock = conn.execute(
            "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
        ).fetchone()
        formal_sum = conn.execute(
            """SELECT COALESCE(SUM(energy_mwh),0) s FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (period_id,),
        ).fetchone()["s"]
    return {
        "period": dict(per),
        "gate_state": gate["state"] if gate else "open",
        "congestion_locked": bool(lock and lock["locked"]),
        "latest_snapshot": dict(snap) if snap else None,
        "formal_settlement_mwh": formal_sum,
        "reconciled": bool(mark),
        "reconcile_snapshot_id": mark["snapshot_id"] if mark else None,
        "reconciled_by": mark["reconciled_by"] if mark else None,
        "reconciled_at": mark["reconciled_at"] if mark else None,
        "post_reconcile_draft_runs": post_reconcile_drafts,
        "latest_run_is_post_reconcile_draft": bool(
            mark and latest_run and latest_run["id"] > mark["last_run_id"]
        ),
    }