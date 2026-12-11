"""两位值班管理员同时签字：行锁把并发收敛为同一个确定去向。"""
import threading

import psycopg
import pytest
from psycopg.rows import dict_row

from core.config import DATABASE_URL
from core.db import transaction
from domain import helper_dispatch_store
from domain.contracts import DispatchIn
from tests.conftest import (
    OVEN_A, OVEN_B, WORK_DAY, add_calibration, base_seed,
    five_tray_scenario_values, make_ready_handoff, recreate_database,
)


@pytest.fixture()
def pending_batch():
    recreate_database()
    with transaction() as conn:
        base_seed(conn)
        a_values, b_values = five_tray_scenario_values()
        add_calibration(conn, OVEN_A, a_values, "CAL-A")
        add_calibration(conn, OVEN_B, b_values, "CAL-B")
        form_a = make_ready_handoff(conn, OVEN_A, "BAKE-A")
        form_b = make_ready_handoff(conn, OVEN_B, "BAKE-B")
        batch = helper_dispatch_store.create_batch(
            conn,
            DispatchIn(work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_b,
                       first_estimate_min=42, second_estimate_min=42),
            1,
        )
    return batch["id"]


def test_concurrent_signatures_produce_one_identical_destination(pending_batch):
    batch_id = pending_batch
    barrier = threading.Barrier(2)
    outcomes = []
    errors = []

    def sign(admin_id):
        try:
            with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
                conn.execute("SET lock_timeout = '5s'")
                barrier.wait()
                outcomes.append(
                    helper_dispatch_store.sign_batch(conn, batch_id, f"管理员{admin_id}签字", admin_id),
                )
        except Exception as exc:  # pragma: no cover - 失败时留证
            errors.append(exc)

    threads = [threading.Thread(target=sign, args=(2,)), threading.Thread(target=sign, args=(3,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert len(outcomes) == 2
    assert all(row["state"] == "decided" for row in outcomes)
    # 两张签单写的是同一个去向、同一个缘由、同一次决定时间。
    assert {row["chosen_oven"] for row in outcomes} == {OVEN_A}
    assert {row["reason_code"] for row in outcomes} == {"more_late_sessions"}
    assert {row["decided_at"] for row in outcomes} == {outcomes[0]["decided_at"]}
    assert {row["id"] for row in outcomes} == {batch_id}

    with transaction() as conn:
        stored = conn.execute(
            "SELECT state, chosen_oven, count(*) OVER () AS n FROM helper_dispatch_batches WHERE id=%s",
            (batch_id,),
        ).fetchone()
        assert stored["state"] == "decided"
        assert stored["chosen_oven"] == OVEN_A
        forms = conn.execute(
            "SELECT DISTINCT helper_assigned_oven FROM shift_handoffs WHERE dispatch_batch=%s",
            (batch_id,),
        ).fetchall()
        assert [row["helper_assigned_oven"] for row in forms] == [OVEN_A]
