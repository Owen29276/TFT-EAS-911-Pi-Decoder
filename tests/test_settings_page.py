"""Tests for local-time decoding, Settings validation, setup status and Apply now."""

import configparser
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eas_utils as U        # noqa: E402
import settings_page as SP   # noqa: E402

WINTER = "ZCZC-WXR-TOR-036109+0030-3342053-KBGM/NWS-"   # Nov 30 20:53Z = 3:53 PM EST
SUMMER = "ZCZC-WXR-TOR-036109+0030-1801653-KBGM/NWS-"   # Jun 29 16:53Z = 12:53 PM EDT
NOW = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)


# ── local time ─────────────────────────────────────────────────────────────

def test_offset_follows_dst_at_issue_time():
    assert U.utc_offset_hours(WINTER, "America/New_York", NOW) == -5
    # A summer alert decoded in November still gets EDT
    assert U.utc_offset_hours(SUMMER, "America/New_York", NOW) == -4
    assert U.utc_offset_hours(WINTER, "America/Los_Angeles", NOW) == -8
    assert U.utc_offset_hours(WINTER, "UTC", NOW) == 0


def test_bad_zone_falls_back_to_system():
    assert U.utc_offset_hours(WINTER, "Not/AZone", NOW) == U.utc_offset_hours(WINTER, "", NOW)


def test_system_timezone_name_is_a_real_zone():
    name = U.system_timezone_name()
    if name:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)


@pytest.mark.skipif(not U.EAS2TEXT_AVAILABLE, reason="EAS2Text not installed")
def test_decode_header_uses_local_time_with_dst():
    w = U.decode_header(WINTER, "America/New_York")
    assert "03:53 PM" in w and "08:53 PM" not in w           # not UTC any more
    # Summer header: EDT. Can only be exact if "now" is in the same year as the header.
    s = U.decode_header(SUMMER, "America/New_York")
    assert "12:53 PM" in s


@pytest.mark.skipif(not U.EAS2TEXT_AVAILABLE, reason="EAS2Text not installed")
def test_logger_record_text_is_local_time(tmp_path, monkeypatch):
    import TFT_logger as L
    monkeypatch.setattr(L, "JSONL_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(L, "TEXT_FILE", str(tmp_path / "events.log"))
    monkeypatch.setattr(L, "NTFY_URL", "")
    monkeypatch.setitem(L.CONFIG, "timezone", "America/New_York")
    rec = L.handle_burst(WINTER * 3 + "NNNN", {})
    assert rec and "03:53 PM" in rec["eas_text"].upper()


# ── validation ─────────────────────────────────────────────────────────────

GOOD = {
    "station": {"callsign": "KE2HPG", "fips": "036109", "org": "EAS", "timezone": ""},
    "control": {"pin": "915", "port": "/dev/tft911-cmd", "baud": "9600"},
    "serial": {"port": "/dev/tft911-data", "baud": "1200"},
    "notifications": {"ntfy_topic": "owen_eas"},
    "web": {"host": "0.0.0.0", "port": "5000"},
    "alerts": {"dedupe_window": "120"},
    "location_keys": {"1": "Tompkins | 036109", "2": "Finger Lakes | 036109,036011"},
}


def test_good_settings_pass_and_blanks_are_allowed():
    assert SP.validate_settings(GOOD) == {}
    assert SP.validate_settings({"station": {"callsign": "", "fips": ""}, "control": {"pin": ""}}) == {}


@pytest.mark.parametrize("section,key,value,field", [
    ("station", "callsign", "TOOLONGCALL", "station.callsign"),
    ("station", "callsign", "KE2-HPG", "station.callsign"),
    ("station", "fips", "36109", "station.fips"),
    ("station", "org", "XYZ", "station.org"),
    ("station", "timezone", "Eastern", "station.timezone"),
    ("control", "pin", "91a", "control.pin"),
    ("control", "port", "COM3", "control.port"),
    ("serial", "baud", "fast", "serial.baud"),
    ("notifications", "ntfy_topic", "https://ntfy.sh/x", "notifications.ntfy_topic"),
    ("web", "port", "70000", "web.port"),
    ("alerts", "dedupe_window", "1", "alerts.dedupe_window"),
])
def test_bad_field_reported(section, key, value, field):
    data = {s: dict(v) if isinstance(v, dict) else v for s, v in GOOD.items()}
    data[section] = {**data[section], key: value}
    assert field in SP.validate_settings(data)


@pytest.mark.parametrize("value,needle", [
    ("| 036109", "name"), ("Tompkins", "county"), ("X | 36109", "6 digits"),
    ("X | " + ",".join(["036109"] * 32), "31"),
])
def test_bad_location_key(value, needle):
    errs = SP.validate_settings({"location_keys": {"3": value}})
    assert needle in errs["location_keys.3"]
    assert "location_keys.15" in SP.validate_settings({"location_keys": {"15": "X | 036109"}})


def test_setup_status():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string("[control]\nport = /dev/x\n")
    st = SP.setup_status(cp)
    assert st["needs_setup"] and st["missing"] == ["callsign", "home county", "COM3 PIN", "location keys"]
    cp.read_string("[station]\ncallsign = KE2HPG\nfips = 036109\n[control]\npin = 915\n"
                   "[location_keys]\n1 = Tompkins | 036109\n")
    assert SP.setup_status(cp)["needs_setup"] is False


# ── Apply now (restart without sudo) ───────────────────────────────────────

class Run:
    def __init__(self, pid): self.pid = pid
    def __call__(self, cmd, **kw):
        class R: stdout = f"{self.pid}\n"
        return R()


def fake_proc(tmp_path, pid, cmdline):
    d = tmp_path / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(cmdline)
    return str(tmp_path)


def test_restart_signals_logger_and_schedules_self(tmp_path):
    root = fake_proc(tmp_path, 4242, b"/venv/bin/python3\0TFT_logger.py\0--serial\0")
    killed, scheduled = [], []
    r = SP.restart_services(run=Run(4242), kill=lambda p, s: killed.append((p, s)),
                            schedule=lambda d, fn: scheduled.append(fn),
                            proc_root=root, env={"INVOCATION_ID": "x"})
    assert r == {"logger": "restarting", "web": "restarting"}
    assert killed == [(4242, signal.SIGTERM)]
    scheduled[0]()
    assert killed[-1] == (os.getpid(), signal.SIGTERM)


def test_restart_never_signals_a_foreign_process(tmp_path):
    root = fake_proc(tmp_path, 4243, b"/usr/bin/sshd\0")
    killed = []
    r = SP.restart_services(run=Run(4243), kill=lambda p, s: killed.append(p),
                            proc_root=root, env={})
    assert killed == [] and r["logger"].startswith("not running") and r["web"].startswith("not running")


def test_restart_when_systemctl_missing():
    def boom(*a, **k): raise FileNotFoundError
    r = SP.restart_services(run=boom, kill=lambda *a: pytest.fail("killed"), env={})
    assert r["logger"].startswith("not running")


def test_speech_text_reads_naturally():
    from eas_utils import speech_text
    raw = ("THE NATIONAL WEATHER SERVICE HAS ISSUED A TORNADO WARNING FOR THE FOLLOWING "
           "COUNTIES/AREAS: CAYUGA COUNTY NY, CORTLAND COUNTY NY, AND TOMPKINS COUNTY NY AT "
           "05:15 PM ON NOV 30, 2026 EFFECTIVE UNTIL 06:00 PM. MESSAGE FROM KBGM/NWS.")
    assert speech_text(raw) == (
        "The National Weather Service has issued a tornado warning for Cayuga County, "
        "Cortland County, and Tompkins County, New York. Issued at 5:15 PM on November 30th. "
        "Effective until 6 PM. Message from K B G M, National Weather Service.")


def test_speech_text_mixed_states_midnight_and_callsign():
    from eas_utils import speech_text
    raw = ("A PRACTICE/DEMO WARNING HAS BEEN ISSUED FOR THE FOLLOWING COUNTIES/AREAS: "
           "TOMPKINS COUNTY NY, AND BRADFORD COUNTY PA AT 11:05 PM ON NOV 29, 2026 EFFECTIVE "
           "UNTIL 12:35 AM ON NOV 30, 2026. MESSAGE FROM KITH_EAS.")
    assert speech_text(raw) == (
        "A practice demo warning has been issued for Tompkins County, New York and Bradford "
        "County, Pennsylvania. Issued at 11:05 PM on November 29th. Effective until 12:35 AM "
        "on November 30th. Message from K I T H.")


def test_speech_text_passes_unknown_text_through():
    from eas_utils import speech_text
    assert speech_text("SOMETHING ODD HAPPENED") == "Something odd happened."
