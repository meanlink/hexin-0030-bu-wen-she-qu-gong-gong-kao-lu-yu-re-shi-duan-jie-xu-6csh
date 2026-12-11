import os
from datetime import date
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

BACKEND = Path(__file__).resolve().parents[1]
SOCKET = "/tmp/pgrun"
PORT = 17890
MAINT_DSN = f"postgresql://hexin@/postgres?host={SOCKET}&port={PORT}"
TEST_DB = "hexin_helper_test"

os.environ.setdefault("DATABASE_URL", f"postgresql://hexin@/{TEST_DB}?host={SOCKET}&port={PORT}")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "hexin-helper-test")
os.environ.setdefault("JWT_SECRET", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("SEED_DEMO", "false")

import sys
sys.path.insert(0, str(BACKEND))

from core.passwords import encode_password  # noqa: E402

WORK_DAY = date(2026, 12, 13)
OVEN_A = "OV-WEEKEND-A"
OVEN_B = "OV-WEEKEND-B"


def recreate_database():
    with psycopg.connect(MAINT_DSN, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB}")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    from core.bootstrap import migrate
    migrate()


def base_seed(conn):
    conn.execute(
        "INSERT INTO users(username,password,role) VALUES "
        "('admin',%s,'admin'),('operator',%s,'operator'),('viewer',%s,'viewer')",
        (encode_password("admin-pw"), encode_password("operator-pw"), encode_password("viewer-pw")),
    )
    for code, label in ((OVEN_A, "周末甲炉"), (OVEN_B, "周末乙炉")):
        conn.execute(
            "INSERT INTO ovens(code,label,cleanup_floor_min,insulated) VALUES (%s,%s,12,true)",
            (code, label),
        )
        conn.execute(
            "INSERT INTO oven_shifts(oven_code,shift_code,work_day,start_min,end_min,steward) VALUES "
            "(%s,%s,%s,480,600,'早班接班人'),(%s,%s,%s,600,840,'晚班接班人')",
            (code, f"{code}-AM", WORK_DAY, code, f"{code}-PM", WORK_DAY),
        )


def add_calibration(conn, oven_code, tier_values, run_prefix):
    """tier_values: {trays: [preheat_min, ...]} 每档 32 条，跨 24 个校准日。"""
    run = 0
    from datetime import timedelta
    for trays, values in tier_values.items():
        assert len(values) == 32
        for i, preheat in enumerate(values):
            run += 1
            observed = WORK_DAY - timedelta(days=24 - i // 4)
            conn.execute(
                "INSERT INTO calibration_cycles(run_code,oven_code,observed_day,ambient_c,residual_c,"
                "target_c,load_trays,waiting_min,preheat_min) VALUES (%s,%s,%s,18,137,200,%s,60,%s)",
                (f"{run_prefix}-{run:03d}", oven_code, observed, trays, preheat),
            )


def five_tray_scenario_values():
    """甲炉：16 场晚 3 分钟；乙炉：仅 1 场晚约 14 分钟。两炉同档实测均值都约 42。"""
    a_values = {2: [30 + (i % 5) for i in range(32)],
                5: [45] * 16 + [39] * 16,
                8: [52 + (i % 4) for i in range(32)]}
    b_values = {2: [31 + (i % 4) for i in range(32)],
                5: [41] * 31 + [55],
                8: [53 + (i % 3) for i in range(32)]}
    return a_values, b_values


def make_ready_handoff(conn, oven_code, run_prefix, source_window=(490, 540),
                       reading_min=555, destination_window=(660, 720)):
    """走完整业务链路：预约 -> 完工 -> 读数 -> 交班申请 -> worker 计算 -> ready。"""
    from domain import handoff_intake
    from domain.contracts import BookingIn, HandoffIn, ReadingIn
    from domain import measurements
    from domain.tasks import run as run_task

    shifts = conn.execute(
        "SELECT id, shift_code FROM oven_shifts WHERE oven_code=%s AND work_day=%s ORDER BY start_min",
        (oven_code, WORK_DAY),
    ).fetchall()
    am_id, pm_id = shifts[0]["id"], shifts[1]["id"]
    source_start, source_end = source_window
    destination_start, destination_end = destination_window
    source = conn.execute(
        "INSERT INTO bake_bookings(reference,oven_code,shift_id,work_day,start_min,end_min,target_c,"
        "load_trays,cleanup_min,recipe,created_by) VALUES (%s,%s,%s,%s,%s,%s,200,5,14,'全麦',1) "
        "RETURNING *",
        (f"{run_prefix}-SRC", oven_code, am_id, WORK_DAY, source_start, source_end),
    ).fetchone()
    destination = conn.execute(
        "INSERT INTO bake_bookings(reference,oven_code,shift_id,work_day,start_min,end_min,target_c,"
        "load_trays,cleanup_min,recipe,created_by) VALUES (%s,%s,%s,%s,%s,%s,200,5,14,'欧包',1) "
        "RETURNING *",
        (f"{run_prefix}-DST", oven_code, pm_id, WORK_DAY, destination_start, destination_end),
    ).fetchone()
    conn.execute("UPDATE bake_bookings SET state='completed' WHERE id=%s", (source["id"],))
    reading = measurements.record_reading(
        conn, source["id"], ReadingIn(observed_min=reading_min, residual_c=137, ambient_c=18), 1,
    )
    submitted = handoff_intake.submit(
        conn,
        HandoffIn(source_bake=source["id"], destination_bake=destination["id"],
                  reading_id=reading["id"]),
        1,
    )
    result = run_task(conn, "fit_preheat_handover", {"id": submitted["id"]})
    assert result["state"] == "ready", result
    return submitted["id"]
