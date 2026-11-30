#!/usr/bin/env python3
"""
Settings-page support for web.py: validation, "is the station set up?", and
restarting the services after a save.

Kept separate from web.py so it can be unit-tested without Flask or hardware.
"""

import os
import re
import signal
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eas_utils import system_timezone_name

ORG_CODES = {"EAS", "WXR", "CIV", "PEP"}
MAX_FIPS_PER_KEY = 31            # TFT limit per location key
MAX_LOCATION_KEYS = 14

_FIPS_RE  = re.compile(r"^\d{6}$")
_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _int_in(value: str, lo: int, hi: int) -> bool:
    try:
        return lo <= int(str(value).strip()) <= hi
    except ValueError:
        return False


def validate_settings(data: dict) -> dict[str, str]:
    """
    Check the fields the Settings page sends. Returns {"section.key": message};
    empty means OK. Blank values are allowed (they mean "use the default").
    """
    errs: dict[str, str] = {}

    def val(section: str, key: str) -> str:
        sec = data.get(section)
        return str(sec.get(key, "")).strip() if isinstance(sec, dict) and key in sec else ""

    def has(section: str, key: str) -> bool:
        sec = data.get(section)
        return isinstance(sec, dict) and key in sec and str(sec[key]).strip() != ""

    if has("station", "callsign"):
        cs = val("station", "callsign")
        if len(cs) > 8:
            errs["station.callsign"] = "8 characters max (SAME limit)"
        elif "-" in cs or not all(33 <= ord(c) < 127 for c in cs):
            errs["station.callsign"] = "Letters, digits and / only — no dashes or spaces"
    if has("station", "fips") and not _FIPS_RE.match(val("station", "fips")):
        errs["station.fips"] = "6 digits, e.g. 036109 — pick a county from the search"
    if has("station", "org") and val("station", "org").upper() not in ORG_CODES:
        errs["station.org"] = "Must be EAS, WXR, CIV or PEP"
    if has("station", "timezone"):
        try:
            ZoneInfo(val("station", "timezone"))
        except (ZoneInfoNotFoundError, ValueError):
            errs["station.timezone"] = "Unknown time zone — e.g. America/New_York, or leave blank"

    if has("control", "pin") and not re.fullmatch(r"\d{1,8}", val("control", "pin")):
        errs["control.pin"] = "Digits only (the PIN from TFT menu 19)"
    for sec in ("control", "serial"):
        if has(sec, "port") and not val(sec, "port").startswith("/dev/"):
            errs[f"{sec}.port"] = "A device path, e.g. /dev/tft911-cmd"
        if has(sec, "baud") and not _int_in(val(sec, "baud"), 300, 115200):
            errs[f"{sec}.baud"] = "A baud rate between 300 and 115200"

    if has("notifications", "ntfy_topic") and not _TOPIC_RE.match(val("notifications", "ntfy_topic")):
        errs["notifications.ntfy_topic"] = "Topic name only (letters, digits, _ and -), not a URL"
    if has("web", "port") and not _int_in(val("web", "port"), 1, 65535):
        errs["web.port"] = "1–65535"
    if has("web", "host") and " " in val("web", "host"):
        errs["web.host"] = "An IP address such as 0.0.0.0"
    if has("alerts", "dedupe_window") and not _int_in(val("alerts", "dedupe_window"), 10, 86400):
        errs["alerts.dedupe_window"] = "10–86400 seconds"

    keys = data.get("location_keys")
    if isinstance(keys, dict):
        for k, v in keys.items():
            field = f"location_keys.{k}"
            if not _int_in(k, 1, MAX_LOCATION_KEYS):
                errs[field] = f"Key must be 1–{MAX_LOCATION_KEYS}"
                continue
            name, _, fips = str(v).partition("|")
            codes = [f.strip() for f in fips.split(",") if f.strip()]
            if not name.strip():
                errs[field] = "Give the key a name"
            elif len(name.strip()) > 40:
                errs[field] = "Name: 40 characters max"
            elif not codes:
                errs[field] = "Add at least one county"
            elif len(codes) > MAX_FIPS_PER_KEY:
                errs[field] = f"{MAX_FIPS_PER_KEY} counties max per key (TFT limit)"
            elif any(not _FIPS_RE.match(c) for c in codes):
                errs[field] = "County codes must be 6 digits"
    return errs


def setup_status(cp) -> dict:
    """What still needs doing before the station can originate. cp: a ConfigParser."""
    missing = []
    cs = cp.get("station", "callsign", fallback="").strip()
    if not cs or cs.upper() == "STATION":
        missing.append("callsign")
    if not cp.get("station", "fips", fallback="").strip():
        missing.append("home county")
    if not cp.get("control", "pin", fallback="").strip():
        missing.append("COM3 PIN")
    if not (cp.has_section("location_keys") and cp.options("location_keys")):
        missing.append("location keys")
    return {
        "needs_setup": bool(missing),
        "missing": missing,
        "timezone": cp.get("station", "timezone", fallback="").strip(),
        "system_timezone": system_timezone_name(),
    }


# ── restart after save ─────────────────────────────────────────────────────
# Both services run as the same user as the dashboard, so no sudo is needed:
# stop the process and systemd (Restart=always) starts it again.

def _main_pid(unit: str, run=subprocess.run) -> int:
    try:
        out = run(["systemctl", "show", "-p", "MainPID", "--value", unit],
                  capture_output=True, text=True, timeout=5).stdout.strip()
        return int(out or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _is_ours(pid: int, script: str, proc_root: str = "/proc") -> bool:
    """Only signal a process that runs `script` as our own user."""
    try:
        if os.stat(f"{proc_root}/{pid}").st_uid != os.getuid():
            return False
        with open(f"{proc_root}/{pid}/cmdline", "rb") as f:
            return script.encode() in f.read()
    except OSError:
        return False


def restart_services(run=subprocess.run, kill=os.kill, schedule=None,
                     proc_root: str = "/proc", env=os.environ) -> dict:
    """
    Restart the logger now and the dashboard (ourselves) a moment later, after the
    HTTP response has gone out. Returns what happened to each, for the UI.
    """
    result = {}
    pid = _main_pid("tft911-eas.service", run)
    if pid and _is_ours(pid, "TFT_logger.py", proc_root):
        kill(pid, signal.SIGTERM)
        result["logger"] = "restarting"
    else:
        result["logger"] = "not running as a service — restart it yourself"

    if env.get("INVOCATION_ID"):            # set by systemd for the units it starts
        me = os.getpid()
        if schedule:
            schedule(1.0, lambda: kill(me, signal.SIGTERM))
        result["web"] = "restarting"
    else:
        result["web"] = "not running as a service — restart it yourself"
    return result
