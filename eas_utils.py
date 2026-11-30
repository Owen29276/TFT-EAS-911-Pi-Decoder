#!/usr/bin/env python3
"""
Shared EAS/SAME utilities.
Used by TFT_logger.py, TFT_Control.py, ha_mqtt.py and web.py — no side effects on import.
"""

from datetime import datetime, timedelta, timezone
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from EAS2Text import EAS2Text
    EAS2TEXT_AVAILABLE = True
except ImportError:
    EAS2TEXT_AVAILABLE = False


# ── SAME header parsing / classification ───────────────────────────────────

_SAME_RE = re.compile(
    r"^ZCZC-(?P<org>[A-Z]{3})-(?P<event>[A-Z0-9]{3})-(?P<locs>[0-9-]+?)"
    r"\+(?P<dur>\d{4})-(?P<time>\d{7})-(?P<sender>[^-]{1,8})-"
)

# Event codes that don't follow the W=warning / A=watch / S=statement suffix rule
_WARNING_CODES = {"TOR", "SVR", "EAN", "CAE", "CEM", "LAE", "TOE", "EVI", "BLU"}
_TEST_CODES    = {"RWT", "RMT", "NPT", "DMO"}
_ADMIN_CODES   = {"ADR", "NMN", "NIC", "EAT"}

CATEGORIES = ["warning", "watch", "statement", "test", "admin", "other"]


def parse_same_header(header: str) -> dict | None:
    """Split a SAME header into its fields. Returns None if it doesn't parse."""
    m = _SAME_RE.match(" ".join(header.split()) if header else "")
    if not m:
        return None
    return {
        "org":       m["org"],
        "event":     m["event"],
        "locations": [l for l in m["locs"].split("-") if len(l) == 6],
        "duration":  m["dur"],
        "time":      m["time"],
        "sender":    m["sender"].strip(),
    }


# The LLLLLLLL sender field — the only part a relaying station changes (47 CFR 11.31)
_SENDER_RE = re.compile(r"(\+\d{4}-\d{7}-)([^-]{1,8})(-?\s*)$")


def header_sender(header: str) -> str:
    """'ZCZC-WXR-TOR-036109+0030-3281415-KBGM/NWS-' → 'KBGM/NWS' ('' if it doesn't parse)."""
    m = _SENDER_RE.search(" ".join((header or "").split()))
    return m.group(2).strip() if m else ""


def strip_sender(header: str) -> str:
    """The header with the sender blanked, so relayed copies of one alert compare equal."""
    return _SENDER_RE.sub(lambda m: m.group(1) + m.group(3), " ".join((header or "").split()))


# ── issue time and local time ──────────────────────────────────────────────

_SAME_TIME_RE = re.compile(r'\+(\d{4})-(\d{3})(\d{2})(\d{2})-')

def parse_issue_time(canonical: str, received: datetime | None = None) -> datetime | None:
    """
    Parse the JJJHHMM issue time from a SAME header.

    SAME headers carry no year, so the year comes from the receive time. An alert
    issued late Dec 31 but decoded after midnight Jan 1 would otherwise land a year
    in the future — anything more than 2 days ahead is treated as last year.
    """
    m = _SAME_TIME_RE.search(canonical)
    if not m:
        return None
    jjj, hh, mm = int(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (1 <= jjj <= 366 and hh < 24 and mm < 60):
        return None
    ref = received or datetime.now(timezone.utc)
    offset = timedelta(days=jjj - 1, hours=hh, minutes=mm)
    issue = datetime(ref.year, 1, 1, tzinfo=timezone.utc) + offset
    if issue - ref > timedelta(days=2):
        issue = datetime(ref.year - 1, 1, 1, tzinfo=timezone.utc) + offset
    return issue


def system_timezone_name() -> str:
    """IANA name of the machine's time zone (e.g. 'America/New_York'), or '' if unknown."""
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    try:
        with open("/etc/timezone", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _zone(tz_name: str = ""):
    """ZoneInfo for tz_name, or None (= the system's local zone) if blank/unknown."""
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return None


def utc_offset_hours(header: str, tz_name: str = "", now: datetime | None = None) -> int:
    """
    Whole-hour UTC offset in effect at the alert's own issue time — so a July alert
    decodes in EDT (-4) and a December one in EST (-5) with no setting to change.
    tz_name overrides the system zone. (EAS2Text only takes whole hours.)
    """
    now = now or datetime.now(timezone.utc)
    at = parse_issue_time(header, now) or now
    zone = _zone(tz_name)
    local = at.astimezone(zone) if zone else at.astimezone()
    off = local.utcoffset() or timedelta(0)
    return round(off.total_seconds() / 3600)


def classify_event(code: str) -> str:
    """Bucket a SAME event code into warning / watch / statement / test / admin / other."""
    code = (code or "").upper()
    if code in _TEST_CODES:
        return "test"
    if code in _ADMIN_CODES:
        return "admin"
    if code in _WARNING_CODES or code.endswith("W"):
        return "warning"
    if code.endswith("A"):
        return "watch"
    if code.endswith("S"):
        return "statement"
    return "other"


def location_matches(alert_code: str, local_code: str) -> bool:
    """
    True if a SAME location code in an alert covers one of our local codes (PSSCCC).

    000000 = whole US, SS000 = whole state, P=0 = whole county (else 1/9 subdivision).
    """
    if alert_code == "000000":
        return True
    if len(alert_code) != 6 or len(local_code) != 6:
        return False
    if alert_code[1:3] != local_code[1:3]:
        return False
    if alert_code[3:] == "000":
        return True
    if alert_code[3:] != local_code[3:]:
        return False
    return alert_code[0] == "0" or local_code[0] == "0" or alert_code[0] == local_code[0]


def affects_area(alert_codes: list[str], local_codes: list[str]) -> bool:
    """True if any alert location covers any local code. No local codes = everything is local."""
    if not local_codes:
        return True
    return any(location_matches(a, l) for a in alert_codes for l in local_codes)


# Maps TFT duration codes to SAME header HHMM strings
TFT_DUR_TO_SAME = {
    "01": "0015", "02": "0030", "03": "0045",
    "04": "0100", "06": "0130", "08": "0200",
}

# Human-readable labels for duration codes
DUR_LABELS = {
    "01": "15 minutes", "02": "30 minutes", "03": "45 minutes",
    "04": "1 hour",     "06": "1.5 hours",  "08": "2 hours",
}


def build_same_header(event: str, fips_list: list, duration_code: str,
                      org: str = "EAS", callsign: str = "STATION") -> str:
    """
    Construct a SAME-format header string from origination parameters.

    Args:
        event:         EAS event code e.g. 'TOR', 'RWT'
        fips_list:     List of 6-digit FIPS strings e.g. ['036109', '036001']
        duration_code: TFT duration code e.g. '01'=15min '04'=1hr
        org:           SAME originator code: EAS, WXR, CIV, or PEP
        callsign:      Station callsign, max 8 chars
    """
    fips_part  = "-".join(fips_list)
    dur        = TFT_DUR_TO_SAME.get(duration_code, "0100")
    now        = datetime.now(timezone.utc)
    timestamp  = f"{now.timetuple().tm_yday:03d}{now.hour:02d}{now.minute:02d}"
    callsign_p = f"{callsign:<8}"[:8]
    return f"ZCZC-{org}-{event}-{fips_part}+{dur}-{timestamp}-{callsign_p}-"


def fips_table() -> dict:
    """
    Return the complete FIPS→name dict from EAS2Text's internal data.
    Keys are 5-digit strings (e.g. '36109'), values are 'County, ST'.
    Returns empty dict if EAS2Text is unavailable.
    """
    global _FIPS_TABLE
    if _FIPS_TABLE is None:
        _FIPS_TABLE = _load_fips_table()
    return _FIPS_TABLE


_FIPS_TABLE: dict | None = None


def _load_fips_table() -> dict:
    # EAS2Text-Remastered ships the table as same-us.json (older releases exposed it
    # as EAS2Text.__data__, which no longer exists — county search silently found nothing)
    if not EAS2TEXT_AVAILABLE:
        return {}
    import json
    try:
        from importlib import resources
        data = json.loads(resources.files("EAS2Text").joinpath("same-us.json").read_text(encoding="utf-8"))
        return data.get("SAME", {})
    except Exception:
        pass
    try:
        from EAS2Text import EAS2Text as _EAS2Text
        return json.loads(_EAS2Text.__data__).get("SAME", {})   # type: ignore[attr-defined]
    except Exception:
        return {}


def parse_location_keys(locations: str) -> list[str]:
    """
    Parse a location key string into individual key number strings.

    Accepts comma-separated format ('1,3,10') from the web UI checkboxes,
    or bare-digit format ('13') from manual entry (each digit = one key, 1-9).
    """
    if ',' in locations:
        return [k.strip() for k in locations.split(',') if k.strip()]
    return [c for c in locations if c.isdigit() and c != '0']


def search_fips(query: str, limit: int = 10) -> list:
    """
    Search the EAS2Text FIPS table by partial county or state name.

    Args:
        query: Partial name to search for, e.g. 'tompkins' or 'cook, il'
        limit: Maximum number of results to return.

    Returns:
        List of (fips_6digit, name) tuples, e.g. [('036109', 'Tompkins, NY'), ...]
        The 6-digit FIPS has a leading '0' (whole-county prefix) prepended.
    """
    q = query.lower().strip()
    return [
        (f"0{k}", v)
        for k, v in fips_table().items()
        if q in v.lower()
    ][:limit]


def decode_header(same_string: str, tz_name: str = "") -> str:
    """
    Decode a SAME header to TFT-style human-readable announcement text, with times
    in local time (DST-correct for the alert's issue time).

    Args:
        same_string: Full SAME header e.g. 'ZCZC-WXR-TOR-036109+0030-...'
        tz_name:     IANA zone override, e.g. 'America/New_York'. '' = system zone.

    Returns:
        Human-readable alert text as the TFT unit would display/speak it.

    Raises:
        RuntimeError: if EAS2Text is not installed.
    """
    if not EAS2TEXT_AVAILABLE:
        raise RuntimeError("EAS2Text not installed — run: pip install EAS2Text-Remastered")
    from EAS2Text import EAS2Text as _EAS2Text
    return _EAS2Text(sameData=same_string, mode="TFT",
                     timeZone=utc_offset_hours(same_string, tz_name)).EASText
