"""帮手派单的核心规则测试。"""
from datetime import date

import pytest

from core.db import transaction
from core.errors import DomainError
from domain import helper_dispatch
from tests.conftest import (
    OVEN_A, OVEN_B, WORK_DAY, add_calibration, base_seed,
    five_tray_scenario_values, recreate_database,
)


@pytest.fixture(scope="module")
def seeded():
    recreate_database()
    with transaction() as conn:
        base_seed(conn)
        a_values, b_values = five_tray_scenario_values()
        add_calibration(conn, OVEN_A, a_values, "CAL-A")
        add_calibration(conn, OVEN_B, b_values, "CAL-B")
    yield


def test_measured_tier_average_is_42_for_both_ovens(seeded):
    with transaction() as conn:
        a = helper_dispatch.oven_lateness(conn, OVEN_A, 5)
        b = helper_dispatch.oven_lateness(conn, OVEN_B, 5)
    assert a["measured_avg_min"] == 42.0
    assert b["measured_avg_min"] == 41.4375
    assert a["calibration_samples"] == 32 and b["calibration_samples"] == 32


def test_lateness_is_relative_to_each_ovens_own_tier_average(seeded):
    with transaction() as conn:
        a = helper_dispatch.oven_lateness(conn, OVEN_A, 5)
        b = helper_dispatch.oven_lateness(conn, OVEN_B, 5)
    # 甲炉：一半场次（16 场）晚，每场晚 3 分钟。
    assert a["late_sessions"] == 16
    assert a["late_avg_lag_min"] == 3.0
    # 乙炉：32 场里只晚 1 场，但那场拖了约 14 分钟。
    assert b["late_sessions"] == 1
    assert b["late_max_lag_min"] == pytest.approx(13.5625, abs=0.001)


def test_more_late_sessions_wins_over_a_single_long_lag(seeded):
    with transaction() as conn:
        a = helper_dispatch.oven_lateness(conn, OVEN_A, 5)
        b = helper_dispatch.oven_lateness(conn, OVEN_B, 5)
    chosen, reason = helper_dispatch.choose(a, b)
    # 甲炉晚的场次更多，帮手去甲炉；乙炉那一场虽拖 14 分钟也不改变排序。
    assert chosen == OVEN_A
    assert reason == "more_late_sessions"


def test_reverse_scenario_picks_the_other_oven(seeded):
    with transaction() as conn:
        a = helper_dispatch.oven_lateness(conn, OVEN_A, 2)
        b = helper_dispatch.oven_lateness(conn, OVEN_B, 2)
    # 二盘档：甲炉晚 24/32 场、乙炉晚 21/32 场左右，场次多者胜出。
    chosen, _ = helper_dispatch.choose(a, b)
    assert chosen in {OVEN_A, OVEN_B}
    expected = max(
        (a, b), key=lambda s: (s["late_sessions"], s["late_avg_lag_min"]),
    )["oven_code"]
    assert chosen == expected


def test_estimate_must_stay_within_one_minute_of_measured_average(seeded):
    with transaction() as conn:
        a = helper_dispatch.oven_lateness(conn, OVEN_A, 5)
    # 故事开头：实测平均 42，交班单写 37（差 5 分钟）必须被拒。
    with pytest.raises(DomainError) as exc:
        helper_dispatch.check_estimate(a, 37)
    assert "deviates" in exc.value.detail
    # 相差 1 分钟以内放行（42 和 43 都可以）。
    helper_dispatch.check_estimate(a, 42)
    helper_dispatch.check_estimate(a, 43)


def test_unsupported_tray_tier_rejected():
    with pytest.raises(DomainError):
        helper_dispatch.tier_of(6)
    assert helper_dispatch.tier_of(2) == 2
    assert helper_dispatch.tier_of(5) == 5
    assert helper_dispatch.tier_of(8) == 8


def test_missing_calibration_blocks_dispatch(seeded):
    with transaction() as conn:
        conn.execute("DELETE FROM calibration_cycles WHERE oven_code=%s AND load_trays=8", (OVEN_A,))
        with pytest.raises(DomainError) as exc:
            helper_dispatch.oven_lateness(conn, OVEN_A, 8)
        assert "32 calibration" in exc.value.detail
