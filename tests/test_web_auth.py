"""Tests for dashboard authentication, origin checks and audit logging."""

import json
import sys
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import web          # noqa: E402
import web_auth     # noqa: E402

PW     = "correct horse battery"
ORIGIN = {"Origin": "http://localhost"}
EVIL   = {"Origin": "http://evil.example"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg = tmp_path / "config.ini"
    cfg.write_text("[web]\nport = 5000\n[control]\npin = 915\n")
    web_auth.write_password_hash(cfg, generate_password_hash(PW))
    monkeypatch.setattr(web, "CONFIG_PATH", cfg)
    # init_auth bound the real config path; point the hash lookup at the temp file instead
    monkeypatch.setattr(web_auth, "get_password_hash", lambda _p: _read_hash(cfg))
    monkeypatch.setattr(web.audit, "path", str(tmp_path / "audit.jsonl"))
    web_auth._fails.clear()
    web.app.config["TESTING"] = True
    return web.app.test_client()


def _read_hash(cfg):
    import configparser
    c = configparser.ConfigParser(interpolation=None)
    c.read(cfg)
    return c.get("web", "password_hash", fallback="")


def login(client, pw=PW):
    return client.post("/login", data={"password": pw, "next": "/"}, headers=ORIGIN)


# ── unauthenticated access ─────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/api/alerts", "/api/stats", "/api/config", "/api/location_keys"])
def test_api_get_requires_login(client, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/api/control/rwt", "/api/control/originate",
                                  "/api/control/reboot", "/api/config"])
def test_api_post_requires_login(client, path):
    assert client.post(path, json={}, headers=ORIGIN).status_code == 401


def test_index_redirects_to_login(client):
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")


def test_socketio_rejects_unauthenticated(client):
    sio = web.socketio.test_client(web.app, flask_test_client=client)
    assert not sio.is_connected()


# ── login ──────────────────────────────────────────────────────────────────

def test_wrong_password(client):
    assert login(client, "nope").status_code == 401
    assert client.get("/api/alerts").status_code == 401


def test_correct_password(client):
    r = login(client)
    assert r.status_code == 302
    assert client.get("/api/alerts").status_code == 200


def test_dashboard_renders_after_login(client):
    login(client)
    r = client.get("/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'href="/logout"' in html and "/static/dashboard.js?v=" in html
    js = client.get("/static/dashboard.js")
    assert js.status_code == 200 and "confirmOriginate(" in js.get_data(as_text=True)
    assert client.get("/static/dashboard.css").status_code == 200


def test_static_assets_require_login(client):
    r = client.get("/static/dashboard.js")
    assert r.status_code in (302, 401)


def test_socketio_accepts_after_login(client):
    login(client)
    sio = web.socketio.test_client(web.app, flask_test_client=client)
    assert sio.is_connected()
    sio.disconnect()


def test_lockout_after_repeated_failures(client):
    for _ in range(web_auth.MAX_FAILS):
        login(client, "wrong")
    # Even the right password is refused while locked out
    assert login(client).status_code == 429


def test_open_redirect_blocked(client):
    r = client.post("/login", data={"password": PW, "next": "//evil.example/x"}, headers=ORIGIN)
    assert r.headers["Location"] == "/"


def test_logout(client):
    login(client)
    client.get("/logout")
    assert client.get("/api/alerts").status_code == 401


# ── cross-origin protection ────────────────────────────────────────────────

def test_cross_origin_post_blocked(client):
    login(client)
    assert client.post("/api/control/rwt", json={}, headers=EVIL).status_code == 403


def test_post_without_origin_blocked(client):
    login(client)
    assert client.post("/api/control/rwt", json={}).status_code == 403


def test_cross_origin_login_blocked(client):
    r = client.post("/login", data={"password": PW}, headers=EVIL)
    assert r.status_code == 403


# ── secrets + originate confirmation + audit ───────────────────────────────

def test_config_get_hides_password_hash(client):
    login(client)
    data = client.get("/api/config").get_json()
    assert "password_hash" not in data.get("web", {})


def test_config_post_cannot_overwrite_hash(client):
    login(client)
    before = _read_hash(web.CONFIG_PATH)
    client.post("/api/config", json={"web": {"password_hash": "pwned"}}, headers=ORIGIN)
    assert _read_hash(web.CONFIG_PATH) == before


class FakeTFT:
    def __init__(self, org="EAS", callsign="KE2HPG"):
        self.config = {"org": org, "callsign": callsign}
        self.sent = []
    def send_rwt(self, attention_tone=True): self.sent.append("RWT")
    def originate(self, event, locations, duration, audio="p"): self.sent.append(event)


def test_originate_requires_typed_confirmation(client, monkeypatch):
    login(client)
    monkeypatch.setattr(web, "tft_ok", lambda: True)
    monkeypatch.setattr(web, "tft", FakeTFT())
    called = []
    monkeypatch.setattr(web, "_tft_call", lambda fn: called.append(fn) or web.jsonify({"ok": True}))
    body = {"event": "TOR", "locations": "1", "duration": "01", "audio": "n"}
    r = client.post("/api/control/originate", json=body, headers=ORIGIN)
    assert r.status_code == 400 and not called
    r = client.post("/api/control/originate", json={**body, "confirm": "RWT"}, headers=ORIGIN)
    assert r.status_code == 400 and not called
    r = client.post("/api/control/originate", json={**body, "confirm": "tor"}, headers=ORIGIN)
    assert r.status_code == 200 and len(called) == 1


def test_originate_refuses_live_audio(client, monkeypatch):
    """*PIN40# EOMs right after the attention tone, so 'live' would air no audio."""
    login(client)
    monkeypatch.setattr(web, "tft_ok", lambda: True)
    monkeypatch.setattr(web, "tft", FakeTFT())
    called = []
    monkeypatch.setattr(web, "_tft_call", lambda fn: called.append(fn) or web.jsonify({"ok": True}))
    body = {"event": "DMO", "locations": "1", "duration": "01", "audio": "l", "confirm": "DMO"}
    r = client.post("/api/control/originate", json=body, headers=ORIGIN)
    assert r.status_code == 400 and "browser mic" in r.get_json()["error"] and not called


def test_control_actions_are_audited(client, monkeypatch):
    login(client)
    monkeypatch.setattr(web, "tft_ok", lambda: False)
    client.post("/api/control/rwt", json={"tone": True}, headers=ORIGIN)
    entries = [json.loads(l) for l in Path(web.audit.path).read_text().splitlines()]
    actions = [e["action"] for e in entries]
    assert "login_ok" in actions
    assert any(e["action"] == "/api/control/rwt" and e["detail"] == {"tone": True} for e in entries)


# ── ERN §1.4 enforcement through the routes ────────────────────────────────

@pytest.fixture
def station(client, monkeypatch, tmp_path):
    login(client)
    fake = FakeTFT()
    monkeypatch.setattr(web, "tft", fake)
    monkeypatch.setattr(web, "tft_ok", lambda: True)
    monkeypatch.setattr(web, "JSONL", str(tmp_path / "events.jsonl"))
    def tft_call(fn):
        fn()
        return web.jsonify({"ok": True})
    monkeypatch.setattr(web, "_tft_call", tft_call)
    return fake


def audit_actions():
    return [json.loads(l)["action"] for l in Path(web.audit.path).read_text().splitlines()]


def test_third_rwt_in_a_week_blocked_across_both_routes(client, station):
    fake = station
    assert client.post("/api/control/rwt", json={"tone": True}, headers=ORIGIN).status_code == 200
    body = {"event": "RWT", "locations": "1", "duration": "00", "audio": "n", "confirm": "RWT"}
    assert client.post("/api/control/originate", json=body, headers=ORIGIN).status_code == 200
    r = client.post("/api/control/rwt", json={"tone": True}, headers=ORIGIN)
    assert r.status_code == 403 and "§1.4(1)(a)" in r.get_json()["error"]
    r = client.post("/api/control/originate", json=body, headers=ORIGIN)
    assert r.status_code == 403
    assert fake.sent == ["RWT", "RWT"]                        # blocked ones never reached the TFT
    acts = audit_actions()
    assert acts.count("originate_sent") == 2 and acts.count("originate_blocked") == 2


def test_failed_send_is_not_counted(client, station, monkeypatch):
    monkeypatch.setattr(web, "_tft_call", lambda fn: (web.jsonify({"ok": False}), 500))
    for _ in range(3):
        client.post("/api/control/rwt", json={}, headers=ORIGIN)
    assert "originate_sent" not in audit_actions()


def test_live_alert_from_non_eas_org_needs_basis(client, station, monkeypatch):
    fake = station
    fake.config["org"] = "CIV"
    body = {"event": "CEM", "locations": "1", "duration": "01", "audio": "n", "confirm": "CEM"}
    r = client.post("/api/control/originate", json=body, headers=ORIGIN)
    assert r.status_code == 403 and r.get_json()["needs_basis"] is True and fake.sent == []
    r = client.post("/api/control/originate", headers=ORIGIN,
                    json={**body, "ern_basis": "official_agency", "ern_note": "Tompkins County EM"})
    j = r.get_json()
    assert r.status_code == 200 and "§1.4(3)(c)" in j["basis"] and fake.sent == ["CEM"]


def test_config_post_case_variant_cannot_overwrite_hash(client):
    login(client)
    before = _read_hash(web.CONFIG_PATH)
    r = client.post("/api/config", json={"web": {"Password_Hash": "pwned"}}, headers=ORIGIN)
    assert r.status_code == 200 and _read_hash(web.CONFIG_PATH) == before


def test_config_post_keeps_comments_and_rejects_bad_names(client):
    login(client)
    cfg = web.CONFIG_PATH
    cfg.write_text("# my notes\n" + cfg.read_text() + "\n# audio notes\n[audio]\nenabled = false\n")
    r = client.post("/api/config", json={"audio": {"enabled": "true"}}, headers=ORIGIN)
    assert r.status_code == 200
    text = cfg.read_text()
    assert "# my notes" in text and "# audio notes" in text and "enabled = true" in text
    r = client.post("/api/config", json={"audio]": {"x": "1"}}, headers=ORIGIN)
    assert r.status_code == 400


# ── Settings page ──────────────────────────────────────────────────────────

def test_banner_until_station_configured(client):
    login(client)
    html = client.get("/").get_data(as_text=True)
    assert 'id="setup-banner"' in html and "callsign" in html
    r = client.post("/api/config", headers=ORIGIN, json={
        "station": {"callsign": "ke2hpg", "fips": "036109", "org": "eas"},
        "location_keys": {"1": "Tompkins | 036109"}})
    assert r.status_code == 200
    assert client.get("/api/setup_status").get_json()["needs_setup"] is False
    assert 'id="setup-banner"' not in client.get("/").get_data(as_text=True)
    cfg = web.CONFIG_PATH.read_text()
    assert "callsign = KE2HPG" in cfg and "org = EAS" in cfg      # normalised


def test_config_post_rejects_bad_fields_without_writing(client):
    login(client)
    before = web.CONFIG_PATH.read_text()
    r = client.post("/api/config", headers=ORIGIN,
                    json={"station": {"callsign": "WAY-TOO-LONG"}, "control": {"pin": "abc"}})
    j = r.get_json()
    assert r.status_code == 400 and set(j["errors"]) == {"station.callsign", "control.pin"}
    assert web.CONFIG_PATH.read_text() == before


def test_old_fixed_offset_keys_removed_on_save(client):
    login(client)
    cfg = web.CONFIG_PATH
    cfg.write_text(cfg.read_text() + "\n[station]\ntz_offset = -5\ndst = yes\n")
    client.post("/api/config", headers=ORIGIN,
                json={"station": {"callsign": "KE2HPG", "tz_offset": "", "dst": ""}})
    text = cfg.read_text()
    assert "tz_offset" not in text and "dst" not in text


def test_fips_name_lookup(client):
    login(client)
    j = client.get("/api/fips/name?code=036109").get_json()
    assert "Tompkins" in j["name"]                     # the table must actually load
    hits = client.get("/api/fips/search?q=tompk").get_json()
    assert ["036109", "Tompkins County, NY"] in hits
    assert client.get("/api/fips/name?code=abc").get_json()["name"] == ""


def test_services_restart_is_audited_and_safe_outside_systemd(client, monkeypatch):
    login(client)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    r = client.post("/api/services/restart", headers=ORIGIN)
    j = r.get_json()
    assert r.status_code == 200 and j["web"].startswith("not running")
    assert "/api/services/restart" in audit_actions()
    assert client.post("/api/services/restart", headers=EVIL).status_code == 403


def test_tls_context_defers_handshake(tmp_path):
    """One idle connection must not block the accept loop (froze the dashboard)."""
    import socket, ssl as _ssl, subprocess, threading
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(crt), "-subj", "/CN=localhost"],
                   check=True, capture_output=True)
    assert web.tls_context({"tls_cert": str(tmp_path / "missing"), "tls_key": str(key)}) is None
    ctx = web.tls_context({"tls_cert": str(crt), "tls_key": str(key)})
    srv = ctx.wrap_socket(socket.create_server(("127.0.0.1", 0)), server_side=True)
    srv.settimeout(5)
    port = srv.getsockname()[1]
    idle = socket.create_connection(("127.0.0.1", port))      # never sends a ClientHello
    conn, _ = srv.accept()                                    # must not block on the handshake
    conn.close(); idle.close()

    def client():
        c = _ssl.create_default_context(); c.check_hostname = False; c.verify_mode = _ssl.CERT_NONE
        with c.wrap_socket(socket.create_connection(("127.0.0.1", port)), server_hostname="x") as s:
            s.sendall(b"hi")
    th = threading.Thread(target=client); th.start()
    conn, _ = srv.accept()
    conn.settimeout(5)
    assert conn.recv(2) == b"hi"                              # handshake happens on first read
    conn.close(); th.join(5); srv.close()


def test_live_patch_has_auto_off(client, monkeypatch):
    """The patch stays on air until stopped, so the server enforces a limit."""
    import TFT_Control as C
    login(client)
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915"})
    sent = []
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(web, "tft", t)
    monkeypatch.setattr(web, "tft_ok", lambda: True)
    monkeypatch.setitem(web.CONFIG, "patch_max_minutes", 0.01)          # 0.6 s
    assert client.post("/api/control/patch", headers=ORIGIN).status_code == 200
    st = client.get("/api/control/status").get_json()
    assert st["patch_active"] and 0 <= st["patch_remaining"] <= 1
    import time; time.sleep(1.2)
    assert sent == ["*91520#", "#"]                                    # turned itself off
    assert client.get("/api/control/status").get_json()["patch_active"] is False


def test_stop_cancels_patch_limit(client, monkeypatch):
    import TFT_Control as C
    login(client)
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915"})
    sent = []
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(web, "tft", t)
    monkeypatch.setattr(web, "tft_ok", lambda: True)
    monkeypatch.setitem(web.CONFIG, "patch_max_minutes", 0.01)
    client.post("/api/control/patch", headers=ORIGIN)
    client.post("/api/control/stop", headers=ORIGIN)
    import time; time.sleep(1.0)
    assert sent == ["*91520#", "#"]                                    # no second stop from the timer
