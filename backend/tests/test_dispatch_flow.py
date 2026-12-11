"""端到端：两台炉的交班申请、派单批次、签字与回查。"""
import pytest

from core.db import transaction
from core.errors import DomainError
from domain import helper_dispatch_store
from domain.contracts import DispatchIn
from tests.conftest import (
    OVEN_A, OVEN_B, WORK_DAY, add_calibration, base_seed,
    five_tray_scenario_values, make_ready_handoff, recreate_database,
)


@pytest.fixture()
def ready_forms():
    recreate_database()
    with transaction() as conn:
        base_seed(conn)
        a_values, b_values = five_tray_scenario_values()
        add_calibration(conn, OVEN_A, a_values, "CAL-A")
        add_calibration(conn, OVEN_B, b_values, "CAL-B")
        form_a = make_ready_handoff(conn, OVEN_A, "BAKE-A")
        form_b = make_ready_handoff(conn, OVEN_B, "BAKE-B")
    return form_a, form_b


def _dispatch_body(form_a, form_b, estimate_a=42, estimate_b=42):
    return DispatchIn(
        work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_b,
        first_estimate_min=estimate_a, second_estimate_min=estimate_b,
    )


def test_full_dispatch_writes_destination_and_reason_on_both_forms(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        batch = helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        assert batch["state"] == "pending"
        assert batch["chosen_oven_preview"] == OVEN_A
        signed = helper_dispatch_store.sign_batch(conn, batch["id"], "双炉同烤，甲炉晚到温场次更多", 2)

    assert signed["state"] == "decided"
    assert signed["chosen_oven"] == OVEN_A
    assert signed["reason_code"] == "more_late_sessions"
    # 决策依据完整落库，可从批次单复核两炉各自的统计。
    stats = {row["oven_code"]: row for row in signed["reason_detail"]}
    assert stats[OVEN_A]["late_sessions"] == 16
    assert stats[OVEN_B]["late_sessions"] == 1
    assert len(signed["handoff_forms"]) == 2
    assert {row["helper_assigned_oven"] for row in signed["handoff_forms"]} == {OVEN_A}

    # 两张交班单各自都能查到同一个去向和缘由。
    with transaction() as conn:
        for form_id in (form_a, form_b):
            via_form = helper_dispatch_store.find_by_handoff(conn, form_id)
            assert via_form["id"] == signed["id"]
            assert via_form["chosen_oven"] == OVEN_A


def test_form_37_minute_estimate_is_rejected_while_42_is_accepted(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        with pytest.raises(DomainError) as exc:
            helper_dispatch_store.create_batch(
                conn, _dispatch_body(form_a, form_b, estimate_a=37, estimate_b=37), 1,
            )
        assert "deviates" in exc.value.detail
        # 被整体回滚，两张单都没有挂批次。
        loose = conn.execute(
            "SELECT count(*) AS n FROM shift_handoffs WHERE dispatch_batch IS NOT NULL"
        ).fetchone()
        assert loose["n"] == 0

        # 估时 42（与同档实测平均一致）可以正常建单。
        batch = helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        assert batch["state"] == "pending"


def test_handoff_detail_carries_destination_fields(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        batch = helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        helper_dispatch_store.sign_batch(conn, batch["id"], "同意", 2)
        from domain import handoff_store
        row = handoff_store.detail(conn, form_b)
    assert row["estimate_min"] == 42
    assert row["helper_oven"] == OVEN_A
    assert row["dispatch_ref"].startswith("DSP-")
    assert row["helper_reason_code"] == "more_late_sessions"
    assert row["load_trays"] == 5


def test_same_form_id_rejected_by_contract(ready_forms):
    from pydantic import ValidationError
    form_a, _ = ready_forms
    with pytest.raises(ValidationError):
        DispatchIn(work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_a,
                   first_estimate_min=42, second_estimate_min=42)


def test_two_forms_from_one_oven_rejected(ready_forms, monkeypatch):
    form_a, form_b = ready_forms
    # 同炉两单在正常配对规则下无法同时成立，这里直接构造行数据覆盖服务层防线。
    from domain import helper_dispatch_store as store

    def fake_handoff(conn, item_id):
        base = {"id": item_id, "oven_code": OVEN_A, "work_day": WORK_DAY, "state": "ready",
                "dispatch_batch": None, "source_bake": 1, "destination_bake": item_id + 10,
                "reading_id": 1}
        return base

    monkeypatch.setattr(store.handoff_store, "handoff", fake_handoff)
    with transaction() as conn:
        with pytest.raises(DomainError) as exc:
            store.create_batch(
                conn,
                DispatchIn(work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_b,
                           first_estimate_min=42, second_estimate_min=42),
                1,
            )
        assert "two ovens" in exc.value.detail


def test_form_cannot_join_two_batches(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        with pytest.raises(DomainError):
            helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)


def test_retry_of_lost_sign_response_keeps_same_destination(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        batch = helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        first = helper_dispatch_store.sign_batch(conn, batch["id"], "首次签字", 2)
        # 回音丢失后凭原单号重试：不重新决策，返回同一次结果。
        retry = helper_dispatch_store.sign_batch(conn, batch["id"], "重试签字", 2)
    assert retry["id"] == first["id"]
    assert retry["chosen_oven"] == OVEN_A
    assert retry["sign_note"] == "首次签字"
    assert retry["decided_by"] == 2


def test_one_pending_batch_per_day(ready_forms):
    form_a, form_b = ready_forms
    with transaction() as conn:
        helper_dispatch_store.create_batch(conn, _dispatch_body(form_a, form_b), 1)
        listed = helper_dispatch_store.list_batches(conn, WORK_DAY, None)
        assert len(listed) == 1
        pending = helper_dispatch_store.list_batches(conn, WORK_DAY, "pending")
        assert len(pending) == 1
