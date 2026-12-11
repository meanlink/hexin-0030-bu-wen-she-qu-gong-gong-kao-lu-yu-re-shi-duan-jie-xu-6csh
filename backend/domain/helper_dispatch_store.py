import json

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import handoff_store, helper_dispatch
from domain.contracts import DispatchIn


def _handoff_for_dispatch(conn, handoff_id: int, work_day) -> dict:
    row = handoff_store.handoff(conn, handoff_id)
    if row["dispatch_batch"] is not None:
        raise DomainError(409, f"Handoff {handoff_id} already belongs to a dispatch batch")
    if row["work_day"] != work_day:
        raise DomainError(409, "Both handover forms must belong to the dispatch work day")
    if row["state"] != "ready":
        raise DomainError(409, f"Handoff {handoff_id} is not a feasible handover form")
    return row


def _lock_both_ovens(conn, first: dict, second: dict):
    # 固定加锁顺序，两位管理员同时签字也不会死锁，且批次判定串行化。
    for oven_code in sorted({first["oven_code"], second["oven_code"]}):
        conn.execute("SELECT code FROM ovens WHERE code=%s FOR UPDATE", (oven_code,))


def create_batch(conn, body: DispatchIn, user_id: int) -> dict:
    first = _handoff_for_dispatch(conn, body.first_handoff, body.work_day)
    second = _handoff_for_dispatch(conn, body.second_handoff, body.work_day)
    if first["oven_code"] == second["oven_code"]:
        raise DomainError(409, "A dispatch batch must pair handover forms from two ovens")
    _lock_both_ovens(conn, first, second)

    entries = (
        (first, body.first_estimate_min),
        (second, body.second_estimate_min),
    )
    summaries, tiers = [], {}
    for handoff, estimate_min in entries:
        trays = helper_dispatch.tier_of(handoff_store.detail(conn, handoff["id"])["load_trays"])
        summary = helper_dispatch.oven_lateness(conn, handoff["oven_code"], trays)
        helper_dispatch.check_estimate(summary, estimate_min)
        summaries.append(summary)
        tiers[handoff["oven_code"]] = trays

    chosen_oven, reason_code = helper_dispatch.choose(summaries[0], summaries[1])
    detail = {
        "tier_trays": tiers,
        "tolerance_min": helper_dispatch.ESTIMATE_TOLERANCE_MIN,
        "oven_stats": summaries,
        "rule": "late means later than this oven's measured average for the same tray tier; "
                "compare late session count first, then average lag of late sessions",
    }
    row = conn.execute(
        "INSERT INTO helper_dispatch_batches(batch_ref,work_day,first_handoff,second_handoff,"
        "created_by) VALUES (%s,%s,%s,%s,%s) RETURNING *",
        (f"DSP-PENDING-{body.work_day:%Y%m%d}", body.work_day, first["id"], second["id"], user_id),
    ).fetchone()
    batch_ref = f"DSP-{body.work_day:%Y%m%d}-{row['id']:04d}"
    conn.execute(
        "UPDATE helper_dispatch_batches SET batch_ref=%s WHERE id=%s", (batch_ref, row["id"]),
    )
    for handoff, estimate_min in entries:
        conn.execute(
            "UPDATE shift_handoffs SET estimate_min=%s,dispatch_batch=%s WHERE id=%s",
            (estimate_min, row["id"], handoff["id"]),
        )
    return {**row, "batch_ref": batch_ref, "reason_detail": detail,
            "chosen_oven_preview": chosen_oven, "reason_code_preview": reason_code}


def sign_batch(conn, batch_id: int, note: str, signer: int) -> dict:
    # 批次行锁把两位管理员的并发签字收敛成同一个确定结果。
    batch = conn.execute(
        "SELECT * FROM helper_dispatch_batches WHERE id=%s FOR UPDATE", (batch_id,),
    ).fetchone()
    if batch is None:
        raise DomainError(404, "Helper dispatch batch not found")
    if batch["state"] == "decided":
        # 签字回音丢失后的重试：不重新决策、不更换帮手去向，原样返回。
        return detail(conn, batch_id)

    handoff_ids = (batch["first_handoff"], batch["second_handoff"])
    handoffs = [handoff_store.handoff(conn, item_id) for item_id in handoff_ids]
    _lock_both_ovens(conn, handoffs[0], handoffs[1])
    summaries = []
    for handoff in handoffs:
        trays = helper_dispatch.tier_of(handoff_store.detail(conn, handoff["id"])["load_trays"])
        summaries.append(helper_dispatch.oven_lateness(conn, handoff["oven_code"], trays))
    chosen_oven, reason_code = helper_dispatch.choose(summaries[0], summaries[1])

    conn.execute(
        "UPDATE helper_dispatch_batches SET state='decided',chosen_oven=%s,reason_code=%s,"
        "reason_detail=%s,decided_by=%s,decided_at=now(),sign_note=%s WHERE id=%s",
        (chosen_oven, reason_code, Jsonb(summaries), signer, note, batch_id),
    )
    for handoff in handoffs:
        conn.execute(
            "UPDATE shift_handoffs SET helper_assigned_oven=%s WHERE id=%s",
            (chosen_oven, handoff["id"]),
        )
    return detail(conn, batch_id)


def detail(conn, batch_id: int) -> dict:
    batch = conn.execute(
        "SELECT * FROM helper_dispatch_batches WHERE id=%s", (batch_id,),
    ).fetchone()
    if batch is None:
        raise DomainError(404, "Helper dispatch batch not found")
    forms = conn.execute(
        """SELECT h.id,h.oven_code,h.work_day,h.state,h.estimate_min,h.dispatch_batch,
                  h.helper_assigned_oven,b.load_trays
           FROM shift_handoffs h JOIN bake_bookings b ON b.id=h.destination_bake
           WHERE h.dispatch_batch=%s ORDER BY h.id""",
        (batch_id,),
    ).fetchall()
    reason = batch["reason_detail"]
    if isinstance(reason, str):
        reason = json.loads(reason)
    return {**batch, "reason_detail": reason, "handoff_forms": forms}


def find_by_handoff(conn, handoff_id: int) -> dict:
    handoff = handoff_store.handoff(conn, handoff_id)
    if handoff["dispatch_batch"] is None:
        raise DomainError(404, "This handover form carries no helper dispatch")
    return detail(conn, handoff["dispatch_batch"])


def list_batches(conn, work_day, state):
    query = "SELECT * FROM helper_dispatch_batches WHERE work_day=%s"
    params: list = [work_day]
    if state:
        query += " AND state=%s"
        params.append(state)
    query += " ORDER BY id DESC LIMIT 100"
    return conn.execute(query, params).fetchall()
