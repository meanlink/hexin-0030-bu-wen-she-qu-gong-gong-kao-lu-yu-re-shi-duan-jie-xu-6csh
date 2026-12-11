"""帮手派单：两炉同烤的周末，唯一的帮手只能提前跟一台炉。

晚到温一律以本炉同档（托盘数）校准试验的实测平均预热时间为基准，
派单依据两炉各自校准记录里的晚到场次排序，决策结果写回两张交班单，
任意一张单都能查到帮手去向与缘由。
"""
from core.errors import DomainError

# 班长交班单只分两盘 / 五盘 / 八盘三档。
TIER_TRAYS = (2, 5, 8)
# 每炉每档的校准样本量，与 96 次校准（32 * 3 档）对应。
TIER_SAMPLE_MIN = 32
# 交班单估时与本炉同档实测平均允许的最大分钟差。
ESTIMATE_TOLERANCE_MIN = 1


def tier_of(load_trays: int) -> int:
    if load_trays not in TIER_TRAYS:
        raise DomainError(
            409, f"Dispatch handovers must use a supported tray tier {TIER_TRAYS}",
        )
    return load_trays


def tier_calibration(conn, oven_code: str, load_trays: int) -> dict:
    """本炉同档校准试验的实测口径。"""
    stats = conn.execute(
        """SELECT count(*) AS samples,
                  round(avg(preheat_min), 4) AS avg_preheat_min,
                  max(preheat_min) AS max_preheat_min
           FROM calibration_cycles
           WHERE oven_code=%s AND load_trays=%s""",
        (oven_code, load_trays),
    ).fetchone()
    if stats["samples"] < TIER_SAMPLE_MIN:
        raise DomainError(
            409,
            f"Oven {oven_code} needs at least {TIER_SAMPLE_MIN} calibration cycles "
            f"at {load_trays} trays before dispatch",
        )
    return stats


def oven_lateness(conn, oven_code: str, load_trays: int) -> dict:
    """晚到温 = 比本炉同档实测平均更晚的校准场次。"""
    stats = tier_calibration(conn, oven_code, load_trays)
    average = float(stats["avg_preheat_min"])
    late_rows = conn.execute(
        """WITH tier AS (
               SELECT run_code, preheat_min,
                      round(avg(preheat_min) OVER (), 4) AS tier_avg
               FROM calibration_cycles
               WHERE oven_code=%s AND load_trays=%s
           )
           SELECT run_code, preheat_min, round(preheat_min - tier_avg, 4) AS lag_min
           FROM tier WHERE preheat_min > tier_avg
           ORDER BY preheat_min DESC, run_code""",
        (oven_code, load_trays),
    ).fetchall()
    lags = [max(0.0, float(row["lag_min"])) for row in late_rows]
    late_count = len(lags)
    avg_lag = round(sum(lags) / late_count, 4) if lags else 0.0
    max_lag = round(max(lags), 4) if lags else 0.0
    return {
        "oven_code": oven_code,
        "load_trays": load_trays,
        "calibration_samples": stats["samples"],
        "measured_avg_min": average,
        "measured_max_min": stats["max_preheat_min"],
        "late_sessions": late_count,
        "late_avg_lag_min": avg_lag,
        "late_max_lag_min": max_lag,
        "late_run_codes": [row["run_code"] for row in late_rows],
    }


def decision_key(summary: dict) -> tuple:
    """排序键：先比晚到场次多寡，再比晚的那几场平均拖得多久。

    平均值相同的极端情形再用最大晚点和炉号兜底，保证结果确定。
    """
    return (
        summary["late_sessions"],
        summary["late_avg_lag_min"],
        summary["late_max_lag_min"],
        # 炉号取反：字典序靠前者在完全持平时优先，仅作确定性兜底。
        tuple(-ord(ch) for ch in summary["oven_code"]),
    )


def choose(oven_a: dict, oven_b: dict) -> tuple[str, str]:
    key_a, key_b = decision_key(oven_a), decision_key(oven_b)
    if key_a > key_b:
        return oven_a["oven_code"], "more_late_sessions"
    if key_b > key_a:
        return oven_b["oven_code"], "more_late_sessions"
    return oven_a["oven_code"], "tie_broken_by_oven_code"


def check_estimate(summary: dict, estimate_min: int):
    """每张交班单的估时都要对得上本炉同档的实测平均（相差不超过 1 分钟）。"""
    if abs(estimate_min - summary["measured_avg_min"]) > ESTIMATE_TOLERANCE_MIN:
        raise DomainError(
            409,
            f"Estimate {estimate_min} min for oven {summary['oven_code']} deviates more than "
            f"{ESTIMATE_TOLERANCE_MIN} min from its measured tier average "
            f"{summary['measured_avg_min']} min",
        )
