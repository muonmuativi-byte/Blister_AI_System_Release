"""Shared simulation thresholds, not validated hardware limits."""


def check_alarm(machine_data):
    alarms = []
    speed = machine_data.get("speed")
    if speed is not None:
        if speed > 1400:
            alarms.append({"alarm_code": "HIGH_SPEED", "description": "Machine speed exceeds simulation limit", "severity": "WARNING"})
        # A stopped machine is not a low-speed fault. Missing RUN is unknown.
        if machine_data.get("running") is True and speed < 300:
            alarms.append({"alarm_code": "LOW_SPEED", "description": "Running machine speed below simulation limit", "severity": "WARNING"})
    if machine_data.get("alarm") == 1:
        alarms.append({"alarm_code": "PLC_ALARM", "description": "PLC reported alarm", "severity": "CRITICAL"})
    return alarms
