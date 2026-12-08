import importlib
import json
import os
import sqlite3
import sys
import time
from urllib.parse import quote

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Großgeschrieben wie die echte wallet.cfg auf dem Server
GOOD = "CB21CF37D49EEEB5D7BEDEC5A8EB0BD4D995E44F34A0"
GOOD2 = "CB87C4AFBE96125137FB90BBC5E8457572F743064192"
TESTNET = "ab148af5f9cdad10beddb05fbec4a3bef02577130e56"
ADMIN = "cb793dc5fd" + "0" * 34  # nur als Whitelist-Eintrag, wird nicht als Wallet geprüft
SIG = "ab" * 171                  # Platzhalter, Format wird erst an einem echten Login bestimmt


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    def _make(corepass=False, admins=ADMIN):
        for k in list(os.environ):
            if k.startswith("COREPASS_") or k in ("LEGACY_TOKEN_ADMIN", "WALLET_PREFIXES"):
                monkeypatch.delenv(k)
        monkeypatch.setenv("MINER_STATUS_DIR", str(tmp_path))
        if corepass:
            monkeypatch.setenv("COREPASS_LOGIN_MODE", "capture")
            monkeypatch.setenv("COREPASS_ADMINS", admins)
        (tmp_path / "token.cfg").write_text("miner-token")
        (tmp_path / "wallet.cfg").write_text(GOOD)
        sys.modules.pop("app", None)
        sys.modules.pop("corepass_admin", None)
        app_mod = importlib.import_module("app")
        app_mod.init_db()
        app_mod.app.config["TESTING"] = True
        return app_mod, app_mod.app.test_client(), tmp_path
    return _make


def login_session(client, core_id=ADMIN):
    with client.session_transaction() as s:
        s.update(core_id=core_id, name="Test", exp=int(time.time()) + 600, csrf="CSRF")


def start_login(client):
    """Login-Seite laden wie ein Browser; gibt die Challenge-ID zurück."""
    page = client.get("/admin")
    assert page.status_code == 200 and b"<svg" in page.data
    with client.session_transaction() as s:
        cid = s["login_challenge"]
    assert f"corepass:login/?sess={cid}&amp;conn=".encode() in page.data
    return cid


def captures(tmp):
    with sqlite3.connect(tmp / "status.db") as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'login_capture'").fetchone():
            return []                                                    # nie etwas aufgezeichnet
        return [dict(r) for r in db.execute("SELECT * FROM login_capture ORDER BY id")]


def log_count(tmp, action):
    with sqlite3.connect(tmp / "status.db") as db:
        return db.execute("SELECT COUNT(*) FROM wallet_log WHERE action = ?", (action,)).fetchone()[0]


# --- Adressprüfung ---------------------------------------------------------

def test_ican_validation(make_app):
    make_app()
    import corepass_admin as ca
    assert ca.is_valid_ican(GOOD) and ca.is_valid_ican(GOOD2)
    assert ca.is_valid_ican(GOOD.lower())                     # Groß/Klein egal
    assert ca.is_valid_ican(" " + GOOD[:10] + " " + GOOD[10:] + "\n")
    assert not ca.is_valid_ican(GOOD[:-1] + "1")              # Prüfsumme falsch
    assert not ca.is_valid_ican(GOOD[:-1])                    # zu kurz
    assert not ca.is_valid_ican(TESTNET)                      # Testnet nur per WALLET_PREFIXES
    assert not ca.is_valid_ican("")
    assert not ca.is_valid_ican("0x" + "a" * 40)


# --- Miner-Abruf & Override ------------------------------------------------

def test_miner_gets_default_then_override_then_default_again(make_app):
    app_mod, c, tmp = make_app()
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD
    assert c.get("/wallet").status_code == 401
    r = c.post("/admin/wallet?token=miner-token", data={"wallet": GOOD2, "mode": "temporary", "hours": "2"})
    assert r.status_code == 302
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD2
    assert (tmp / "wallet.cfg").read_text() == GOOD            # Standard bleibt unangetastet
    with sqlite3.connect(tmp / "status.db") as db:             # Ablauf simulieren
        db.execute("UPDATE wallet_override SET expires_at = ?", (int(time.time()) - 1,))
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD
    with sqlite3.connect(tmp / "status.db") as db:
        assert db.execute("SELECT COUNT(*) FROM wallet_override").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM wallet_log WHERE action='override_expired'").fetchone()[0] == 1


def test_permanent_replaces_default_and_clears_override(make_app):
    app_mod, c, tmp = make_app()
    c.post("/admin/wallet?token=miner-token", data={"wallet": GOOD2, "mode": "temporary", "hours": "5"})
    c.post("/admin/wallet?token=miner-token", data={"wallet": GOOD2, "mode": "permanent"})
    assert (tmp / "wallet.cfg").read_text() == GOOD2
    with sqlite3.connect(tmp / "status.db") as db:
        assert db.execute("SELECT COUNT(*) FROM wallet_override").fetchone()[0] == 0


def test_invalid_input_is_rejected(make_app):
    app_mod, c, tmp = make_app()
    for data in ({"wallet": "cb00bad", "mode": "permanent"},
                 {"wallet": GOOD[:-1] + "1", "mode": "permanent"},
                 {"wallet": GOOD2, "mode": "temporary", "hours": "0"},
                 {"wallet": GOOD2, "mode": "temporary", "hours": "99999"},
                 {"wallet": GOOD2, "mode": "temporary", "hours": "abc"}):
        c.post("/admin/wallet?token=miner-token", data=data)
        assert c.get("/wallet?token=miner-token").data.decode() == GOOD
    assert c.post("/wallet?token=miner-token", data={"wallet": "xyz"}).status_code == 400


def test_stored_address_is_uppercase_without_spaces(make_app):
    app_mod, c, tmp = make_app()
    spaced = " ".join(GOOD2.lower()[i:i + 4] for i in range(0, 44, 4))   # wie in CorePass angezeigt
    c.post("/admin/wallet?token=miner-token", data={"wallet": spaced, "mode": "temporary", "hours": "1"})
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD2
    c.post("/admin/wallet?token=miner-token", data={"wallet": GOOD2.lower(), "mode": "permanent"})
    assert (tmp / "wallet.cfg").read_text() == GOOD2


def test_expiry_shown_in_german_time(make_app):
    make_app()
    import corepass_admin as ca
    assert ca.fmt_ts(1796767200) == "08.12.2026 23:00 CET"          # 22:00 UTC


def test_legacy_api_still_works_without_corepass(make_app):
    app_mod, c, tmp = make_app()
    r = c.post("/wallet?token=miner-token", data={"wallet": GOOD2})
    assert r.status_code == 200 and (tmp / "wallet.cfg").read_text() == GOOD2


# --- CorePass aus (Standard) -----------------------------------------------

def test_corepass_off_by_default(make_app):
    app_mod, c, tmp = make_app()
    assert c.get("/admin").status_code == 401
    assert c.post("/auth/corepass/callback", json={"session": "x", "coreID": ADMIN}).status_code == 404
    assert c.get("/auth/corepass/app-link?session=x&coreID=" + ADMIN).status_code == 404
    assert c.get("/auth/corepass/status").get_json() == {"status": "none"}
    assert captures(tmp) == []


# --- Stufe 1: Aufzeichnung -------------------------------------------------

def test_login_page_shows_qr_and_reuses_challenge(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    page = c.get("/admin").data
    assert cid.encode() in page                                          # neu laden: gleicher Vorgang
    assert quote("https://status.m8u.de/auth/corepass/callback", safe="").encode() in page
    assert b"type=callback" in page and b"type=app-link" in page
    assert b"Testphase" in page
    assert c.get("/auth/corepass/status").get_json() == {"status": "pending"}


def test_callback_is_recorded_but_never_logs_in(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    phone = app_mod.app.test_client()                                    # die CorePass-App
    r = phone.post("/auth/corepass/callback", json={"signature": SIG, "session": cid, "coreID": ADMIN.upper()},
                   headers={"X-Test": "1", "Cookie": "geheim=1"})
    assert r.status_code == 200
    assert c.get("/auth/corepass/status").get_json() == {"status": "captured"}
    assert b"Angemeldet als" not in c.get("/admin").data                 # kein Zugang
    assert c.post("/admin/wallet", data={"wallet": GOOD2, "mode": "permanent"}).status_code == 401
    (cap,) = captures(tmp)
    assert cap["kind"] == "callback" and cap["challenge_found"] == 1 and cap["whitelisted"] == 1
    assert cap["core_id"] == ADMIN and cap["signature"] == SIG and cap["session_value"] == cid
    assert json.loads(cap["body"])["signature"] == SIG                   # Rohdaten vollständig
    headers = json.loads(cap["headers"])
    assert headers.get("X-Test") == "1" and "Cookie" not in headers      # Cookies nicht gespeichert
    assert log_count(tmp, "login_captured") == 1
    # zweite Antwort auf denselben Vorgang wird aufgezeichnet, passt aber nicht mehr
    assert phone.post("/auth/corepass/callback", json={"session": cid, "coreID": ADMIN}).status_code == 404
    assert len(captures(tmp)) == 2 and log_count(tmp, "login_captured") == 1


def test_form_encoded_and_unknown_session(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    phone = app_mod.app.test_client()
    assert phone.post("/auth/corepass/callback", data={"session": "unbekannt", "coreID": GOOD}).status_code == 404
    assert phone.post("/auth/corepass/callback", data={"session": cid, "coreID": GOOD, "signature": "x"}).status_code == 200
    first, second = captures(tmp)
    assert first["challenge_found"] == 0 and second["challenge_found"] == 1
    assert second["whitelisted"] == 0 and second["core_id"] == GOOD.lower()
    assert "application/x-www-form-urlencoded" in second["content_type"]
    assert log_count(tmp, "login_captured") == 1                        # Unpassendes nicht ins Protokoll


def test_result_only_visible_to_the_browser_that_started(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    other = app_mod.app.test_client()
    assert other.get("/auth/corepass/status").get_json() == {"status": "none"}
    app_mod.app.test_client().post("/auth/corepass/callback", json={"session": cid, "coreID": ADMIN})
    assert other.get("/auth/corepass/status").get_json() == {"status": "none"}
    assert c.get("/auth/corepass/status").get_json() == {"status": "captured"}


def test_app_link_is_recorded(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    browser = app_mod.app.test_client()
    r = browser.get(f"/auth/corepass/app-link?signature={SIG}&session={cid}&coreID={ADMIN}")
    assert r.status_code == 302 and r.location.endswith("/admin")
    (cap,) = captures(tmp)
    assert cap["kind"] == "app-link" and cap["method"] == "GET" and cap["challenge_found"] == 1
    assert cap["signature"] == SIG and f"session={cid}" in cap["query"]
    assert c.get("/auth/corepass/status").get_json() == {"status": "captured"}


def test_expired_challenge_is_not_matched(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    cid = start_login(c)
    with sqlite3.connect(tmp / "status.db") as db:
        db.execute("UPDATE login_challenge SET created = ?", (int(time.time()) - 6 * 60,))
    assert c.get("/auth/corepass/status").get_json() == {"status": "expired"}
    assert app_mod.app.test_client().post("/auth/corepass/callback",
                                          json={"session": cid, "coreID": ADMIN}).status_code == 404
    assert start_login(c) != cid                                         # neuer QR-Code


def test_capture_limits(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    import corepass_admin as ca
    phone = app_mod.app.test_client()
    big = {"session": "x", "coreID": ADMIN, "pad": "a" * (ca.MAX_CALLBACK_BYTES + 10)}
    assert phone.post("/auth/corepass/callback", json=big).status_code == 413
    for i in range(ca.MAX_CAPTURES + 5):
        phone.post("/auth/corepass/callback", json={"session": f"spam{i}", "coreID": ADMIN})
    caps = captures(tmp)
    assert len(caps) == ca.MAX_CAPTURES and caps[-1]["session_value"] == f"spam{ca.MAX_CAPTURES + 4}"
    assert log_count(tmp, "login_captured") == 0


def test_open_challenges_are_capped(make_app, monkeypatch):
    app_mod, c, tmp = make_app(corepass=True)
    import corepass_admin as ca
    monkeypatch.setattr(ca, "MAX_OPEN_CHALLENGES", 3)
    for _ in range(3):
        start_login(app_mod.app.test_client())
    page = app_mod.app.test_client().get("/admin")
    assert b"Zu viele offene Login-Vorg" in page.data and b"<svg" not in page.data


def test_token_admin_stays_active_in_capture_mode(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD                 # Miner unverändert
    assert b"Token-Zugang" in c.get("/admin?token=miner-token").data
    assert c.post("/wallet?token=miner-token", data={"wallet": GOOD2}).status_code == 200
    assert (tmp / "wallet.cfg").read_text() == GOOD2


# --- Sitzung (für die spätere Freischaltung) --------------------------------

def test_session_admin_needs_csrf_and_whitelist(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    login_session(c)
    assert b"Angemeldet als" in c.get("/admin").data
    bad = c.post("/admin/wallet", data={"wallet": GOOD2, "mode": "permanent", "csrf": "nope"})
    assert bad.status_code == 403
    ok = c.post("/admin/wallet", data={"wallet": GOOD2, "mode": "temporary", "hours": "1", "csrf": "CSRF"})
    assert ok.status_code == 302
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD2
    c.post("/admin/clear", data={"csrf": "CSRF"})
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD
    # Whitelist-Eintrag entfernt → Session wertlos
    login_session(c, core_id="cb00" + "1" * 40)
    assert c.post("/admin/wallet", data={"wallet": GOOD2, "mode": "permanent", "csrf": "CSRF"}).status_code == 401


def test_expired_session_is_rejected(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    with c.session_transaction() as s:
        s.update(core_id=ADMIN, exp=int(time.time()) - 1, csrf="CSRF")
    assert c.post("/admin/wallet", data={"wallet": GOOD2, "mode": "permanent", "csrf": "CSRF"}).status_code == 401
