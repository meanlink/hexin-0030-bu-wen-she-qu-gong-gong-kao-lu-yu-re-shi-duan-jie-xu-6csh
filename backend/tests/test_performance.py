"""96 条/炉校准数据下，从申请送齐到两张单可查，每次操作不超过 800 毫秒。"""
import time

import pytest

from core.db import transaction
from domain import handoff_store, helper_dispatch_store
from domain.contracts import DispatchIn
from tests.conftest import (
    OVEN_A, OVEN_B, WORK_DAY, add_calibration, base_seed,
    five_tray_scenario_values, make_ready_handoff, recreate_database,
)

BUDGET_MS = 800


@pytest.fixture()
def built():
    recreate_database()
    with transaction() as conn:
        base_seed(conn)
        a_values, b_values = five_tray_scenario_values()
        add_calibration(conn, OVEN_A, a_values, "CAL-A")
        add_calibration(conn, OVEN_B, b_values, "CAL-B")
        form_a = make_ready_handoff(conn, OVEN_A, "BAKE-A")
        form_b = make_ready_handoff(conn, OVEN_B, "BAKE-B")
    return form_a, form_b


def _timed(fn):
    start = time.perf_counter()
    result = fn()
    elapsed_ms = (time.perf_counter() - start) * 1000
    return result, elapsed_ms


def test_create_batch_under_budget(built):
    form_a, form_b = built
    with transaction() as conn:
        batch, elapsed = _timed(lambda: helper_dispatch_store.create_batch(
            conn,
            DispatchIn(work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_b,
                       first_estimate_min=42, second_estimate_min=42),
            1,
        ))
    assert elapsed < BUDGET_MS, elapsed


def test_sign_and_queries_under_budget(built):
    form_a, form_b = built
    with transaction() as conn:
        batch = helper_dispatch_store.create_batch(
            conn,
            DispatchIn(work_day=WORK_DAY, first_handoff=form_a, second_handoff=form_b,
                       first_estimate_min=42, second_estimate_min=42),
            1,
        )
        signed, sign_ms = _timed(
            lambda: helper_dispatch_store.sign_batch(conn, batch["id"], "性能签字", 2),
        )
        assert sign_ms < BUDGET_MS, sign_ms

        _, batch_ms = _timed(lambda: helper_dispatch_store.detail(conn, signed["id"]))
        assert batch_ms < BUDGET_MS, batch_ms

        for form_id in (form_a, form_b):
            _, form_ms = _timed(lambda fid=form_id: helper_dispatch_store.find_by_handoff(conn, fid))
            assert form_ms < BUDGET_MS, form_ms
            _, handoff_ms = _timed(lambda fid=form_id: handoff_store.detail(conn, fid))
            assert handoff_ms < BUDGET_MS, handoff_ms

        _, list_ms = _timed(lambda: helper_dispatch_store.list_batches(conn, WORK_DAY, None))
        assert list_ms < BUDGET_MS, list_ms
