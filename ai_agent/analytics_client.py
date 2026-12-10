import math
from ai_agent.config import ANALYTICS_API, DATA_TIMEOUT
from ai_agent.http_client import AIServiceError, request_json

def get_system_data():
    data = request_json("GET", ANALYTICS_API, timeout=DATA_TIMEOUT)
    try:
        machine, vision = data["machine_status"], data["vision_status"]
        counts = [machine["samples"], machine["alarm_count"], vision["total_checked"], vision["OK"], vision["NG"]]
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError("Invalid counts")
        if vision["OK"] + vision["NG"] != vision["total_checked"]:
            raise ValueError("Inconsistent counts")
        speed = machine["average_speed"]
        if speed is not None and (type(speed) not in (int, float) or not math.isfinite(speed)):
            raise ValueError("Invalid speed")
        if not isinstance(vision["defects"], dict):
            raise ValueError("Invalid defects")
        if any(type(n) is not int or not 0 <= n <= vision["NG"] for n in vision["defects"].values()):
            raise ValueError("Invalid defect count")
    except (KeyError, TypeError, ValueError) as exc:
        raise AIServiceError("INVALID_ANALYTICS", "Số liệu thống kê thiếu hoặc không nhất quán; chưa thể phân tích.", 502) from exc
    return data
