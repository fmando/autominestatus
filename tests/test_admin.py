import importlib
import os
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Großgeschrieben wie die echte wallet.cfg auf dem Server
GOOD = "CB21CF37D49EEEB5D7BEDEC5A8EB0BD4D995E44F34A0"
GOOD2 = "CB87C4AFBE96125137FB90BBC5E8457572F743064192"
TESTNET = "ab148af5f9cdad10beddb05fbec4a3bef02577130e56"
ADMIN = "cb793dc5fd" + "0" * 34  # nur als Whitelist-Eintrag, wird nicht als Wallet geprüft


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    def _make(corepass=False, admins=ADMIN):
        for k in list(os.environ):
            if k.startswith("COREPASS_") or k in ("LEGACY_TOKEN_ADMIN", "WALLET_PREFIXES"):
                monkeypatch.delenv(k)
        monkeypatch.setenv("MINER_STATUS_DIR", str(tmp_path))
        if corepass:
            monkeypatch.setenv("COREPASS_CLIENT_ID", "client1")
            monkeypatch.setenv("COREPASS_REDIRECT_URI", "https://status.m8u.de/auth/corepass/callback")
            monkeypatch.setenv("COREPASS_AUDIENCE", "https://status.m8u.de")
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


# --- Adressprüfung ---------------------------------------------------------

def test_ican_validation(make_app):
    make_app()
    import corepass_admin as ca
    assert ca.is_valid_ican(GOOD) and ca.is_valid_ican(GOOD2)
    assert ca.is_valid_ican(GOOD.upper())                     # Groß/Klein egal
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


# --- CorePass-Modus --------------------------------------------------------

def test_corepass_mode_blocks_token_admin_but_not_miner_read(make_app):
    app_mod, c, tmp = make_app(corepass=True)
    assert c.get("/wallet?token=miner-token").data.decode() == GOOD     # Miner unverändert
    assert c.post("/wallet?token=miner-token", data={"wallet": GOOD2}).status_code == 401
    assert c.post("/admin/wallet?token=miner-token", data={"wallet": GOOD2, "mode": "permanent"}).status_code == 401
    page = c.get("/admin?token=miner-token")                            # kein Token-Admin mehr
    assert b"Mit CorePass anmelden" in page.data
    assert (tmp / "wallet.cfg").read_text() == GOOD


def test_legacy_flag_reenables_token_admin(make_app, monkeypatch):
    app_mod, c, tmp = make_app(corepass=True)
    monkeypatch.setenv("LEGACY_TOKEN_ADMIN", "1")
    assert c.post("/wallet?token=miner-token", data={"wallet": GOOD2}).status_code == 200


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


def test_callback_success_denied_and_state_checks(make_app, monkeypatch):
    app_mod, _, tmp = make_app(corepass=True)
    import corepass_admin as ca
    from urllib.parse import parse_qs, urlparse
    monkeypatch.setattr(ca, "discovery", lambda: {
        "issuer": "https://auth.corepass.net", "authorization_endpoint": "https://auth.corepass.net/oauth2/auth",
        "token_endpoint": "x", "jwks_uri": "y"})
    monkeypatch.setattr(ca, "exchange_code", lambda code, verifier: {"id_token": "jwt"})

    def start(client):
        r = client.get("/login")
        assert r.status_code == 302 and "code_challenge_method=S256" in r.location
        assert "audience=" in r.location and "client_id=client1" in r.location
        return parse_qs(urlparse(r.location).query)["state"][0]

    def is_admin(client):
        return b"Angemeldet als" in client.get("/admin").data

    def can_write(client):
        return client.post("/admin/wallet", data={"wallet": GOOD2, "mode": "permanent", "csrf": ""}).status_code != 401

    # Erfolg (Groß-/Kleinschreibung der CoreID egal)
    ok = app_mod.app.test_client()
    monkeypatch.setattr(ca, "verify_id_token", lambda t: {"sub": "coreid:" + ADMIN.upper()})
    assert ok.get(f"/auth/corepass/callback?code=abc&state={start(ok)}").status_code == 302
    assert is_admin(ok)

    # falscher state
    bad_state = app_mod.app.test_client()
    start(bad_state)
    bad_state.get("/auth/corepass/callback?code=abc&state=falsch")
    assert not is_admin(bad_state) and not can_write(bad_state)

    # Callback ohne vorher gestarteten Login
    no_start = app_mod.app.test_client()
    no_start.get("/auth/corepass/callback?code=abc&state=egal")
    assert not is_admin(no_start)

    # CoreID nicht auf der Whitelist
    denied = app_mod.app.test_client()
    monkeypatch.setattr(ca, "verify_id_token", lambda t: {"sub": "coreid:cb00" + "2" * 40})
    denied.get(f"/auth/corepass/callback?code=abc&state={start(denied)}")
    assert not is_admin(denied) and not can_write(denied)
    with sqlite3.connect(tmp / "status.db") as db:
        assert db.execute("SELECT COUNT(*) FROM wallet_log WHERE action='login_denied'").fetchone()[0] == 1

    # Token-Prüfung schlägt fehl → kein Login
    def boom(t): raise ValueError("Signatur ungültig")
    monkeypatch.setattr(ca, "verify_id_token", boom)
    failed = app_mod.app.test_client()
    failed.get(f"/auth/corepass/callback?code=abc&state={start(failed)}")
    assert not is_admin(failed) and not can_write(failed)

    # state ist nur einmal verwendbar (Wiederholung des Callbacks)
    monkeypatch.setattr(ca, "verify_id_token", lambda t: {"sub": "coreid:" + ADMIN})
    replay = app_mod.app.test_client()
    st = start(replay)
    replay.get(f"/auth/corepass/callback?code=abc&state={st}")
    assert is_admin(replay)
    with replay.session_transaction() as s:
        s.pop("core_id"); s.pop("exp")
    replay.get(f"/auth/corepass/callback?code=abc&state={st}")
    assert not is_admin(replay)


# --- JWT-Prüfung -----------------------------------------------------------

def test_verify_id_token_checks_signature_issuer_audience(make_app, monkeypatch):
    make_app(corepass=True)
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    import corepass_admin as ca
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(ca, "discovery", lambda: {"issuer": "https://auth.corepass.net", "jwks_uri": "https://j"})

    class FakeClient:
        def __init__(self, *a, **k): pass
        def get_signing_key_from_jwt(self, t):
            class K: pass
            k = K(); k.key = key.public_key(); return k
    monkeypatch.setattr(jwt, "PyJWKClient", FakeClient)
    ca._jwks_clients.clear()
    now = int(time.time())
    base = {"iss": "https://auth.corepass.net", "aud": "client1", "sub": "coreid:" + ADMIN, "exp": now + 60}
    good = jwt.encode(base, key, algorithm="RS256")
    assert ca.verify_id_token(good)["sub"] == "coreid:" + ADMIN
    for bad in (jwt.encode(base, other, algorithm="RS256"),                       # falsche Signatur
                jwt.encode({**base, "iss": "https://evil"}, key, algorithm="RS256"),
                jwt.encode({**base, "aud": "client2"}, key, algorithm="RS256"),
                jwt.encode({**base, "exp": now - 3600}, key, algorithm="RS256"),
                jwt.encode(base, "secret" * 8, algorithm="HS256")):                # Algorithmus-Verwechslung
        with pytest.raises(Exception):
            ca.verify_id_token(bad)
