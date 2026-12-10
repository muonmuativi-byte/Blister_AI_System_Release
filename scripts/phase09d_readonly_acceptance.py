"""Phase 09D bounded MC 3E Binary UDP READ acceptance.

Default is DRY_RUN. LIVE performs exactly one 0401/0000 request for each fixed
Phase30 allowlisted range. This module has no PLC write or motion path.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from gateway.plc.mc_udp import MCBlockReadConfig, MCReadError, MitsubishiMCUDPReader


ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = ("192.168.0.10", 5040)
READ_ALLOWLIST = (
    ("auto_state", 200, 1),
    ("motion_handshake_state", 270, 1),
    ("mailbox_ack", 1100, 16),
    ("epoch_lease", 1480, 4),
    ("bridge_sequence_counter", 3080, 3),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run(output: Path, *, live: bool = False, confirmed: bool = False,
        timeout_seconds: float = 1.0) -> dict:
    """Preview or execute the five allowlisted reads, once each, without retry."""
    if live != confirmed:
        raise ValueError("LIVE requires --live-read and --confirm-phase09d-read-only together")
    if not 0.1 <= timeout_seconds <= 5.0:
        raise ValueError("timeout_seconds must be 0.1..5.0")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    started = _utc_now()
    rows = []
    for label, address, count in READ_ALLOWLIST:
        config = MCBlockReadConfig(
            ENDPOINT[0], ENDPOINT[1], f"D{address}", "uint16",
            timeout_seconds=timeout_seconds, count=count,
            readback_evidence="Phase30 REVIEW_READ_FIRST + Ladder/Cross Reference reviewed",
            active_open_setting_evidence="Phase30 Ethernet setting: MC 3E Binary UDP 192.168.0.10:5040",
            user_approval="Phase09D user-authorized READ-only allowlist" if confirmed else "",
        )
        reader = MitsubishiMCUDPReader(config)
        row = {
            "label": label,
            "device": config.device,
            "word_count": count,
            "request_timestamp_utc": None,
            "response_timestamp_utc": None,
            "rtt_ms": None,
            "status": "DRY_RUN",
            "end_code": None,
            "words": None,
            "request_hex": reader.preview().hex(" "),
            "raw_response_hex": None,
            "sender": None,
        }
        if live:
            row["request_timestamp_utc"] = _utc_now()
            began = time.perf_counter_ns()
            try:
                row.update(reader.read_once())
            except MCReadError as exc:
                row.update(
                    status="READ_FAILED",
                    error=str(exc),
                    error_kind=exc.kind,
                    end_code=(f"0x{exc.end_code:04X}" if exc.end_code is not None else None),
                    raw_response_hex=(exc.raw.hex(" ") if exc.raw is not None else None),
                    sender=({"ip": exc.sender[0], "port": exc.sender[1]}
                            if exc.sender is not None else None),
                )
            ended = time.perf_counter_ns()
            row["rtt_ms"] = (ended - began) / 1_000_000
            row["response_timestamp_utc"] = _utc_now()
        rows.append(row)
        with (output / "reads.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    valid = sum(row["status"] == "VALID_READ_RESPONSE" for row in rows)
    status = "DRY_RUN" if not live else ("PASS" if valid == len(READ_ALLOWLIST) else "FAIL")
    result = {
        "phase": "09D",
        "status": status,
        "started_utc": started,
        "completed_utc": _utc_now(),
        "endpoint": {"ip": ENDPOINT[0], "udp_port": ENDPOINT[1]},
        "transport": "MC Protocol 3E Binary UDP",
        "command": "0401/0000 READ",
        "allowlist": [f"D{address}..D{address + count - 1}" for _, address, count in READ_ALLOWLIST],
        "attempted_requests": len(rows) if live else 0,
        "valid_responses": valid,
        "timeout_seconds_each": timeout_seconds,
        "write_performed": False,
        "motion_command_created": False,
        "rows": rows,
        "interpretation": (
            "PASS means bounded MC READ transport only; it does not prove Phase30 is downloaded, "
            "Mailbox acceptance, AUTO staging, READY, or motion completion."
        ),
    }
    (output / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-read", action="store_true")
    parser.add_argument("--confirm-phase09d-read-only", action="store_true")
    parser.add_argument("--timeout-seconds", type=float, default=1.0)
    args = parser.parse_args(argv)
    if args.live_read != args.confirm_phase09d_read_only:
        parser.error("LIVE requires both read-only confirmation flags")
    output = (ROOT / ".runtime" / "phase09d_readonly_acceptance" /
              datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ"))
    result = run(output, live=args.live_read,
                 confirmed=args.confirm_phase09d_read_only,
                 timeout_seconds=args.timeout_seconds)
    print(json.dumps({"output": str(output), "status": result["status"],
                      "valid_responses": result["valid_responses"],
                      "write_performed": False}))
    return 0 if result["status"] in ("DRY_RUN", "PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
