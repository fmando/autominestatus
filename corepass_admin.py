#!/usr/bin/env python3
"""
Wallet-Verwaltung für das Miner-Status-Dashboard mit CorePass-Login.

- Login über CorePass Connector (OAuth 2.0 / OpenID Connect, Authorization
  Code + PKCE). Die CoreID steht im JWT-Claim "sub" ("coreid:<adresse>").
- Zugang nur für CoreIDs aus der Whitelist (admin.cfg oder COREPASS_ADMINS).
- Wallet-Adresse setzen: dauerhaft (ersetzt die Standardadresse) oder
  temporär mit Ablaufzeit (danach gilt wieder die Standardadresse).
- Die Miner holen die Adresse weiter über GET /wallet?token=... (unverändert).

Konfiguration per Umgebungsvariablen (siehe SETUP.md):
  COREPASS_CLIENT_ID, COREPASS_CLIENT_SECRET, COREPASS_REDIRECT_URI,
  COREPASS_AUDIENCE, COREPASS_SCOPE, COREPASS_EXTRA_AUTH_PARAMS,
  COREPASS_ADMINS, COREPASS_GATEWAY, LEGACY_TOKEN_ADMIN, WALLET_PREFIXES
"""

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from flask import (Blueprint, current_app, jsonify, redirect,
                   render_template_string, request, session)

bp = Blueprint("walletadmin", __name__)

SESSION_TTL = 8 * 3600          # Admin-Session: 8 Stunden
LOGIN_TTL = 10 * 60             # Zeit für den Login-Vorgang bei CorePass
MAX_OVERRIDE_HOURS = 24 * 90    # längste temporäre Adresse: 90 Tage
DURATION_PRESETS = [(1, "1 Stunde"), (6, "6 Stunden"), (12, "12 Stunden"),
                    (24, "1 Tag"), (72, "3 Tage"), (168, "7 Tage"),
                    (720, "30 Tage")]


# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

def _env(name, default=""):
    return os.environ.get(name, default).strip()


def gateway():
    return _env("COREPASS_GATEWAY", "https://auth.corepass.net").rstrip("/")


def corepass_configured():
    return bool(_env("COREPASS_CLIENT_ID") and _env("COREPASS_REDIRECT_URI")
                and _env("COREPASS_AUDIENCE"))


def legacy_token_allowed():
    """Token-Admin (alt) bleibt aktiv, solange CorePass nicht eingerichtet ist
    oder LEGACY_TOKEN_ADMIN=1 gesetzt wird."""
    return (not corepass_configured()) or _env("LEGACY_TOKEN_ADMIN") == "1"


def allowed_admins():
    """Whitelist: {coreid_klein: anzeigename}. Quellen: admin.cfg + COREPASS_ADMINS."""
    admins = {}
    for item in _env("COREPASS_ADMINS").split(","):
        item = item.strip().lower()
        if item:
            admins[item] = item[:6] + "…" + item[-6:]
    try:
        with open(current_app.config["MS_ADMIN_FILE"]) as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                admins[parts[0].lower()] = parts[1].strip() if len(parts) > 1 else parts[0][:6] + "…" + parts[0][-6:]
    except OSError:
        pass
    return admins


# ---------------------------------------------------------------------------
# Adresse prüfen (ICAN: Präfix + 2 Prüfziffern + 40 Hex, Modulo 97 wie IBAN)
# ---------------------------------------------------------------------------

_ICAN_RE = re.compile(r"^(cb|ce|ab)\d{2}[0-9a-f]{40}$")


def normalize_ican(value):
    return re.sub(r"\s+", "", (value or "")).lower()


def canonical_ican(value):
    """Gespeicherte Form: ohne Leerzeichen, in Großbuchstaben wie die bisherige
    wallet.cfg. Die Adresse steckt im Pool-Login der Miner; eine andere
    Schreibweise könnte der Pool als anderes Konto werten."""
    return normalize_ican(value).upper()


def is_valid_ican(value):
    addr = normalize_ican(value)
    prefixes = tuple(p.strip() for p in _env("WALLET_PREFIXES", "cb,ce").split(",") if p.strip())
    if not _ICAN_RE.match(addr) or addr[:2] not in prefixes:
        return False
    digits = "".join(str(int(c, 36)) for c in addr[4:] + addr[:4])
    return int(digits) % 97 == 1


# ---------------------------------------------------------------------------
# Speicher: Standardadresse (wallet.cfg) + temporärer Override (SQLite)
# ---------------------------------------------------------------------------

_TABLES_READY = set()


@contextlib.contextmanager
def _db():
    path = current_app.config["MS_DB"]
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        if path not in _TABLES_READY:
            _create_tables(conn)
            _TABLES_READY.add(path)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _create_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS wallet_override (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        address TEXT NOT NULL, expires_at INTEGER NOT NULL,
        set_by TEXT, set_at INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS wallet_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
        actor TEXT, action TEXT NOT NULL, address TEXT,
        expires_at INTEGER, ip TEXT)""")


def audit(action, actor="", address=None, expires_at=None):
    with _db() as db:
        db.execute("INSERT INTO wallet_log (ts, actor, action, address, expires_at, ip) VALUES (?,?,?,?,?,?)",
                   (int(time.time()), actor, action, address, expires_at, request.remote_addr))


def load_default_wallet():
    try:
        with open(current_app.config["MS_WALLET_FILE"]) as f:
            return f.read().strip()
    except OSError:
        return ""


def save_default_wallet(address):
    path = current_app.config["MS_WALLET_FILE"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(address.strip())
    os.replace(tmp, path)


def get_override():
    """Gibt den gültigen Override zurück oder None. Abgelaufene werden entfernt."""
    now = int(time.time())
    with _db() as db:
        row = db.execute("SELECT * FROM wallet_override WHERE id = 1").fetchone()
        if row and row["expires_at"] <= now:
            db.execute("DELETE FROM wallet_override WHERE id = 1")
            db.execute("INSERT INTO wallet_log (ts, actor, action, address, expires_at, ip) VALUES (?,?,?,?,?,NULL)",
                       (now, "system", "override_expired", row["address"], row["expires_at"]))
            return None
        return dict(row) if row else None


def effective_wallet():
    """Das, was die Miner bekommen: gültiger Override, sonst Standardadresse."""
    ov = get_override()
    return ov["address"] if ov else load_default_wallet()


def set_wallet(address, actor, hours=None):
    """hours=None → dauerhaft (ersetzt Standardadresse), sonst temporär.
    Gibt (ok, meldung) zurück."""
    if not is_valid_ican(address):
        return False, "Ungültige Adresse (Format oder Prüfsumme stimmt nicht)."
    address = canonical_ican(address)
    now = int(time.time())
    if hours is None:
        save_default_wallet(address)
        with _db() as db:
            db.execute("DELETE FROM wallet_override WHERE id = 1")
        audit("set_permanent", actor, address)
        return True, "Adresse dauerhaft übernommen."
    if not (1 <= hours <= MAX_OVERRIDE_HOURS):
        return False, f"Dauer muss zwischen 1 und {MAX_OVERRIDE_HOURS} Stunden liegen."
    expires = now + int(hours * 3600)
    with _db() as db:
        db.execute("""INSERT INTO wallet_override (id, address, expires_at, set_by, set_at)
                      VALUES (1,?,?,?,?)
                      ON CONFLICT(id) DO UPDATE SET address=excluded.address,
                      expires_at=excluded.expires_at, set_by=excluded.set_by, set_at=excluded.set_at""",
                   (address, expires, actor, now))
    audit("set_temporary", actor, address, expires)
    return True, f"Temporäre Adresse gesetzt, gültig bis {fmt_ts(expires)}."


def clear_override(actor):
    with _db() as db:
        row = db.execute("SELECT address FROM wallet_override WHERE id = 1").fetchone()
        db.execute("DELETE FROM wallet_override WHERE id = 1")
    audit("override_cleared", actor, row["address"] if row else None)


def recent_log(limit=15):
    with _db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM wallet_log ORDER BY id DESC LIMIT ?", (limit,))]


try:  # Anzeige in deutscher Zeit, auch wenn der Container auf UTC läuft
    from zoneinfo import ZoneInfo
    _DISPLAY_TZ = ZoneInfo(os.environ.get("DISPLAY_TZ", "Europe/Berlin"))
except Exception:
    _DISPLAY_TZ = None


def fmt_ts(ts):
    if _DISPLAY_TZ is None:
        return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")
    return datetime.fromtimestamp(ts, _DISPLAY_TZ).strftime("%d.%m.%Y %H:%M %Z")


def short(addr):
    return f"{addr[:6]}…{addr[-6:]}" if addr and len(addr) > 14 else (addr or "–")


# ---------------------------------------------------------------------------
# CorePass Connector: OAuth 2.0 / OIDC (Authorization Code + PKCE)
# ---------------------------------------------------------------------------

_disc = {"t": 0, "doc": None}
_jwks_clients = {}


def _http_json(url, data=None, headers=None):
    if not url.startswith("https://") and not url.startswith("http://localhost"):
        raise ValueError("nur https erlaubt")
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def discovery():
    """OIDC-Discovery, 1 Stunde gecacht; Fallback auf die dokumentierten Pfade."""
    if _disc["doc"] and time.time() - _disc["t"] < 3600:
        return _disc["doc"]
    gw = gateway()
    try:
        doc = _http_json(gw + "/.well-known/openid-configuration")
    except Exception:
        doc = {}
    doc.setdefault("issuer", gw)
    doc.setdefault("authorization_endpoint", gw + "/oauth2/auth")
    doc.setdefault("token_endpoint", gw + "/oauth2/token")
    doc.setdefault("jwks_uri", gw + "/.well-known/jwks.json")
    _disc.update(t=time.time(), doc=doc)
    return doc


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def verify_id_token(id_token):
    """Prüft Signatur (JWKS), Issuer, Audience und Ablauf. Gibt die Claims zurück."""
    import jwt  # PyJWT[crypto]
    doc = discovery()
    client = _jwks_clients.setdefault(doc["jwks_uri"], jwt.PyJWKClient(doc["jwks_uri"], cache_keys=True))
    key = client.get_signing_key_from_jwt(id_token).key
    return jwt.decode(
        id_token, key,
        algorithms=["RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"],
        audience=_env("COREPASS_CLIENT_ID"), issuer=doc["issuer"],
        options={"require": ["exp", "sub"]}, leeway=30)


def coreid_from_sub(sub):
    sub = (sub or "").strip().lower()
    return sub[len("coreid:"):] if sub.startswith("coreid:") else sub


def build_auth_redirect():
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    session["oidc"] = {"state": state, "verifier": verifier, "ts": int(time.time())}
    params = {
        "client_id": _env("COREPASS_CLIENT_ID"),
        "redirect_uri": _env("COREPASS_REDIRECT_URI"),
        "response_type": "code",
        "scope": _env("COREPASS_SCOPE", "openid offline offline_access"),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "audience": _env("COREPASS_AUDIENCE"),
    }
    query = urllib.parse.urlencode(params)
    extra = _env("COREPASS_EXTRA_AUTH_PARAMS")   # z.B. "prompt=consent&access_type=offline"
    if extra:
        query += "&" + extra.lstrip("&")
    return discovery()["authorization_endpoint"] + "?" + query


def exchange_code(code, verifier):
    body = {"grant_type": "authorization_code", "code": code,
            "redirect_uri": _env("COREPASS_REDIRECT_URI"), "code_verifier": verifier}
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    secret = _env("COREPASS_CLIENT_SECRET")
    if secret:
        basic = base64.b64encode(f"{urllib.parse.quote(_env('COREPASS_CLIENT_ID'), safe='')}:{urllib.parse.quote(secret, safe='')}".encode()).decode()
        headers["Authorization"] = "Basic " + basic
    else:
        body["client_id"] = _env("COREPASS_CLIENT_ID")
    return _http_json(discovery()["token_endpoint"], urllib.parse.urlencode(body).encode(), headers)


# ---------------------------------------------------------------------------
# Sitzung / Zugriff
# ---------------------------------------------------------------------------

def current_actor():
    """(actor, methode) oder (None, None). methode: 'corepass' | 'token'."""
    cid = session.get("core_id")
    if cid and session.get("exp", 0) > time.time() and cid in allowed_admins():
        return cid, "corepass"
    if legacy_token_allowed() and current_app.config["MS_CHECK_TOKEN"](request):
        return "token-admin", "token"
    return None, None


def csrf_ok():
    sent = request.form.get("csrf", "")
    want = session.get("csrf", "")
    return bool(want) and hmac.compare_digest(sent, want)


def flash(msg, ok=True):
    session["flash"] = {"msg": msg, "ok": ok}


# ---------------------------------------------------------------------------
# Routen
# ---------------------------------------------------------------------------

@bp.route("/login")
def login():
    if not corepass_configured():
        return "CorePass-Login ist nicht eingerichtet.", 503
    return redirect(build_auth_redirect())


@bp.route("/auth/corepass/callback")
def callback():
    saved = session.pop("oidc", None)
    code, state = request.args.get("code", ""), request.args.get("state", "")
    if request.args.get("error"):
        audit("login_error", "", request.args.get("error")[:80])
        flash("Login abgebrochen oder abgelehnt.", False)
        return redirect("/admin")
    if (not saved or not code or not hmac.compare_digest(state, saved["state"])
            or time.time() - saved["ts"] > LOGIN_TTL):
        flash("Login-Vorgang ungültig oder abgelaufen. Bitte neu starten.", False)
        return redirect("/admin")
    try:
        tokens = exchange_code(code, saved["verifier"])
        claims = verify_id_token(tokens["id_token"])
    except Exception as exc:  # Netzwerk, Signatur, Issuer, Audience, Ablauf …
        current_app.logger.warning("CorePass-Login fehlgeschlagen: %s", exc)
        audit("login_failed", "", type(exc).__name__)
        flash("Login fehlgeschlagen (Token nicht verifizierbar).", False)
        return redirect("/admin")
    core_id = coreid_from_sub(claims["sub"])
    admins = allowed_admins()
    if core_id not in admins:
        audit("login_denied", core_id)
        flash("Diese CoreID ist nicht für die Verwaltung freigegeben.", False)
        return redirect("/admin")
    session.clear()
    session.permanent = True
    session.update(core_id=core_id, name=admins[core_id],
                   exp=int(time.time()) + SESSION_TTL, csrf=secrets.token_urlsafe(24))
    audit("login", core_id)
    return redirect("/admin")


@bp.route("/logout", methods=["POST"])
def logout():
    if csrf_ok():
        session.clear()
    return redirect("/admin")


@bp.route("/admin")
def admin():
    actor, method = current_actor()
    flash_msg = session.pop("flash", None)
    if not actor:
        if not corepass_configured() and not flash_msg:
            return "Unauthorized", 401
        return render_template_string(PAGE, css=current_app.config["MS_CSS"], mode="login",
                                      flash=flash_msg, configured=corepass_configured())
    if method == "corepass" and not session.get("csrf"):
        session["csrf"] = secrets.token_urlsafe(24)
    ov = get_override()
    return render_template_string(
        PAGE, css=current_app.config["MS_CSS"], mode="admin", flash=flash_msg,
        method=method, name=session.get("name") if method == "corepass" else "Token-Zugang",
        csrf=session.get("csrf", ""), token=request.args.get("token", "") if method == "token" else "",
        default=load_default_wallet(), override=ov, effective=ov["address"] if ov else load_default_wallet(),
        remaining=_remaining(ov), expires=fmt_ts(ov["expires_at"]) if ov else "",
        presets=DURATION_PRESETS, log=recent_log(), fmt_ts=fmt_ts, short=short)


def _remaining(ov):
    if not ov:
        return ""
    secs = max(0, ov["expires_at"] - int(time.time()))
    h, m = divmod(secs // 60, 60)
    d, h = divmod(h, 24)
    return (f"{d} d " if d else "") + f"{h} h {m} min"


def _admin_post_guard():
    actor, method = current_actor()
    if not actor:
        return None, ("Unauthorized", 401)
    if method == "corepass" and not csrf_ok():
        return None, ("CSRF-Prüfung fehlgeschlagen", 403)
    return actor, None


def _back(method):
    token = request.args.get("token", "")
    return redirect("/admin" + (f"?token={urllib.parse.quote(token)}" if method == "token" and token else ""))


@bp.route("/admin/wallet", methods=["POST"])
def admin_set_wallet():
    actor, err = _admin_post_guard()
    if err:
        return err
    method = "token" if actor == "token-admin" else "corepass"
    wallet = request.form.get("wallet", "")
    permanent = request.form.get("mode") == "permanent"
    hours = None
    if not permanent:
        try:
            hours = float(request.form.get("hours", ""))
        except ValueError:
            flash("Bitte eine gültige Dauer wählen.", False)
            return _back(method)
    ok, msg = set_wallet(wallet, actor, hours)
    flash(msg, ok)
    return _back(method)


@bp.route("/admin/clear", methods=["POST"])
def admin_clear():
    actor, err = _admin_post_guard()
    if err:
        return err
    clear_override(actor)
    flash("Temporäre Adresse beendet, die Standardadresse gilt wieder.")
    return _back("token" if actor == "token-admin" else "corepass")


PAGE = """
<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Admin – Wallet</title>
  <style>{{ css | safe }}
    .card{background:#1e2030;border-radius:10px;padding:1.5rem;max-width:640px;margin-bottom:1.2rem}
    .lbl{font-size:.78rem;color:#666;text-transform:uppercase;letter-spacing:.05em;margin-bottom:.4rem}
    .addr{font-family:monospace;font-size:.9rem;color:#4a9eff;word-break:break-all}
    input[type=text],select,input[type=number]{width:100%;background:#0f1117;border:1px solid #2a2d3e;border-radius:6px;padding:.6rem .8rem;color:#e0e0e0;font-size:.9rem}
    input[type=text]{font-family:monospace}
    .btn{background:#4a9eff;color:#fff;border:none;border-radius:6px;padding:.6rem 1.5rem;cursor:pointer;font-size:.9rem;font-weight:600;text-decoration:none;display:inline-block}
    .btn.sec{background:#2a2d3e}
    .msg{padding:.8rem 1.2rem;border-radius:8px;margin-bottom:1.5rem;max-width:640px}
    .ok{background:#1a3a2a;color:#4caf82}.bad{background:#3a1a1a;color:#e57373}
    table.log{font-size:.8rem;color:#999;border-collapse:collapse;width:100%}
    table.log td{padding:.25rem .4rem;border-top:1px solid #2a2d3e}
    .row{margin-bottom:1rem}.opt label{margin-right:1rem;font-size:.9rem;color:#ccc}
  </style>
</head>
<body>
  <a class="back" href="/">← Zurück zur Übersicht</a>
  <h1>⚙ Wallet verwalten</h1>
  {% if flash %}<div class="msg {{ 'ok' if flash.ok else 'bad' }}">{{ flash.msg }}</div>{% endif %}

  {% if mode == 'login' %}
    <div class="card">
      <p style="color:#ccc">Die Verwaltung ist nur mit CorePass zugänglich.</p>
      {% if configured %}<a class="btn" href="/login">Mit CorePass anmelden</a>
      {% else %}<p class="bad msg">CorePass-Login ist noch nicht eingerichtet.</p>{% endif %}
    </div>
  {% else %}
    <p class="subtitle">Angemeldet als {{ name }}. Die Miner holen die Adresse bei jedem Zyklus (alle 5–15 Minuten) neu ab; Änderungen und Abläufe wirken also mit dieser Verzögerung.</p>

    <div class="card">
      <div class="lbl">Aktuell an die Miner ausgeliefert</div>
      <div class="addr">{{ effective or '(nicht gesetzt)' }}</div>
      {% if override %}
        <p style="color:#e0b050;font-size:.85rem;margin:.8rem 0 0">Temporär bis {{ expires }} (noch {{ remaining }}). Danach gilt wieder die Standardadresse.</p>
        <div class="lbl" style="margin-top:1rem">Standardadresse</div>
        <div class="addr">{{ default or '(nicht gesetzt)' }}</div>
        <form method="POST" action="/admin/clear{{ '?token=' ~ token if token else '' }}" style="margin-top:1rem">
          <input type="hidden" name="csrf" value="{{ csrf }}">
          <button class="btn sec" type="submit">Temporäre Adresse jetzt beenden</button>
        </form>
      {% endif %}
    </div>

    <div class="card">
      <form method="POST" action="/admin/wallet{{ '?token=' ~ token if token else '' }}" id="wf"
            onsubmit="return confirm('Diese Adresse an alle Miner ausliefern?\\n\\n' + this.wallet.value.trim())">
        <input type="hidden" name="csrf" value="{{ csrf }}">
        <div class="row"><div class="lbl">Neue Wallet-Adresse</div>
          <input type="text" name="wallet" required autocomplete="off" spellcheck="false" placeholder="cb…"></div>
        <div class="row opt">
          <label><input type="radio" name="mode" value="temporary" checked onchange="document.getElementById('dur').style.display=''"> temporär</label>
          <label><input type="radio" name="mode" value="permanent" onchange="document.getElementById('dur').style.display='none'"> dauerhaft übernehmen</label>
        </div>
        <div class="row" id="dur"><div class="lbl">Gültig für</div>
          <select name="hours">{% for h, label in presets %}<option value="{{ h }}"{{ ' selected' if h == 24 }}>{{ label }}</option>{% endfor %}</select></div>
        <button class="btn" type="submit">Speichern</button>
      </form>
    </div>

    {% if log %}
    <div class="card"><div class="lbl">Letzte Änderungen</div>
      <table class="log">{% for e in log %}
        <tr><td>{{ fmt_ts(e.ts) }}</td><td>{{ e.action }}</td><td>{{ short(e.address) }}</td><td>{{ short(e.actor) if e.actor else '' }}</td></tr>
      {% endfor %}</table></div>
    {% endif %}

    {% if method == 'corepass' %}
    <form method="POST" action="/logout"><input type="hidden" name="csrf" value="{{ csrf }}">
      <button class="btn sec" type="submit">Abmelden</button></form>
    {% endif %}
  {% endif %}
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Einbindung
# ---------------------------------------------------------------------------

def _load_secret(path):
    try:
        with open(path) as f:
            value = f.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    return value


def init_app(app, *, db_path, wallet_file, admin_file, secret_file, css, check_token):
    app.config.update(
        MS_DB=db_path, MS_WALLET_FILE=wallet_file, MS_ADMIN_FILE=admin_file,
        MS_CSS=css, MS_CHECK_TOKEN=check_token,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_env("COREPASS_REDIRECT_URI").startswith("https://"),
        PERMANENT_SESSION_LIFETIME=SESSION_TTL,
    )
    app.secret_key = _load_secret(secret_file)
    app.register_blueprint(bp)
