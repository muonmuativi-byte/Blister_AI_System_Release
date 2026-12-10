"""Latest telemetry, separate from cumulative production analytics.

The legacy table has no RUN, source, or connection heartbeat fields. Never
invent these values or equate database freshness with a PLC connection.
"""
import math
from contextlib import closing

from backend.database import get_connection
from core.alarms import check_alarm

STALE_AFTER_SECONDS = 5.0


def build_machine_status(row, stale_after=STALE_AFTER_SECONDS):
    result = {
        "status": "NO_DATA", "stale_after_seconds": stale_after,
        "sample": None, "age_seconds": None,
        "source": "UNKNOWN", "running": None, "servo_ready": None,
        "alarm_assessment": {"status": "UNKNOWN", "alarms": None},
        "limitations": [
            "Freshness refers to the last database sample, not a confirmed PLC connection.",
            "Legacy data has no source, RUN, or servo-ready fields.",
            "Speed thresholds are simulation thresholds; alarm assessment is not a persisted alarm lifecycle.",
        ],
    }
    if row is None:
        return result
    # Columns are explicit; never depend on SELECT * order.
    sample_id, timestamp, position, speed, counter, alarm, age = row
    result["sample"] = {"id": sample_id, "timestamp": timestamp,
                        "position_x": position, "speed": speed,
                        "counter": counter, "alarm": alarm}
    if timestamp is None or age is None or not math.isfinite(float(age)) or float(age) < 0:
        result["status"] = "INVALID_TIMESTAMP"
        return result
    result["age_seconds"] = round(float(age), 3)
    if float(age) > stale_after:
        result["status"] = "STALE"
        return result
    if type(speed) not in (int, float) or not math.isfinite(speed) or alarm not in (0, 1):
        result["status"] = "INVALID_DATA"
        return result
    result["status"] = "FRESH"
    result["alarm_assessment"] = {
        "status": "ASSESSED", "alarms": check_alarm({"speed": speed, "alarm": alarm}),
    }
    return result


def get_machine_status():
    with closing(get_connection()) as conn:
        with conn.cursor() as cursor:
            cursor.execute('''
                SELECT id,
                       timestamp AT TIME ZONE current_setting('TimeZone'),
                       position_x, speed, counter, alarm,
                       EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP -
                           (timestamp AT TIME ZONE current_setting('TimeZone'))))
                FROM machine_data
                ORDER BY id DESC
                LIMIT 1
            ''')
            return build_machine_status(cursor.fetchone())
