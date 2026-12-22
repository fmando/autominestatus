#!/usr/bin/env python3
"""
Wallet-Verwaltung für das Miner-Status-Dashboard mit CorePass-Login.

Login über das CorePass-Protokoll (docs.corepass.net, „CorePass Protocol“,
Abschnitt „Login Request“). Die Seite zeigt einen QR-Code bzw. Deeplink

    corepass:login/?sess=<challenge>&conn=<callback-url>&type=callback

und die CorePass-App schickt danach {signature, session, coreID} per POST an
/auth/corepass/callback. Eine Registrierung bei CorePass ist dafür nicht nötig.

Format der Antwort (an echten Logins bestimmt, CorePass 1.72.82 iOS, 08.12.2026):
  signature = "0x" + 171 Byte: Ed448-Signatur (114) || öffentlicher Schlüssel (57)
  signiert wird SHA3-256(bytes.fromhex(session)), Ed448 nach RFC 8032
  coreID    = Core-Adresse dieses Schlüssels (letzte 20 Byte von SHA3-256)

COREPASS_LOGIN_MODE
  off      kein CorePass-Login (Standard)
  capture  Antworten der App nur aufzeichnen (Tabelle login_capture), nie Zugang
  verify   Signatur und CoreID prüfen; Zugang für CoreIDs der Whitelist.
           Der Token-Zugang ist dann aus (außer LEGACY_TOKEN_ADMIN=1).
Antworten werden in jedem Modus aufgezeichnet (die letzten 50).

Weiter:
- Zugang nur für CoreIDs aus der Whitelist (admin.cfg oder COREPASS_ADMINS).
- Wallet-Adresse setzen: dauerhaft (ersetzt die Standardadresse) oder
  temporär mit Ablaufzeit (danach gilt wieder die Standardadresse).
- Die Miner holen die Adresse weiter über GET /wallet?token=... (unverändert).

Variablen: COREPASS_LOGIN_MODE, COREPASS_PUBLIC_URL, COREPASS_ADMINS,
LEGACY_TOKEN_ADMIN, WALLET_PREFIXES, DISPLAY_TZ (siehe SETUP.md).
"""

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
from datetime import datetime

from flask import (Blueprint, current_app, jsonify, redirect,
                   render_template_string, request, session)

bp = Blueprint("walletadmin", __name__)

SESSION_TTL = 8 * 3600          # Admin-Session: 8 Stunden
CHALLENGE_TTL = 5 * 60          # Gültigkeit eines QR-Codes
MAX_OPEN_CHALLENGES = 200       # Obergrenze offener Login-Vorgänge (Schutz vor Spam)
MAX_CALLBACK_BYTES = 16 * 1024  # größte angenommene Antwort der App
MAX_CAPTURES = 50               # aufbewahrte Aufzeichnungen
MAX_OVERRIDE_HOURS = 24 * 90    # längste temporäre Adresse: 90 Tage
DURATION_PRESETS = [(1, "1 Stunde"), (6, "6 Stunden"), (12, "12 Stunden"),
                    (24, "1 Tag"), (72, "3 Tage"), (168, "7 Tage"),
                    (720, "30 Tage")]
LOGIN_MODES = ("off", "capture", "verify")


# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

def _env(name, default=""):
    return os.environ.get(name, default).strip()


def login_mode():
    mode = _env("COREPASS_LOGIN_MODE", "off").lower()
    return mode if mode in LOGIN_MODES else "off"


def corepass_enabled():
    return login_mode() != "off"


def login_grants_access():
    """Ob ein CorePass-Login Zugang gewährt: nur im Modus verify."""
    return login_mode() == "verify"


def legacy_token_allowed():
    """Token-Admin (alt) bleibt aktiv, solange der CorePass-Login keinen Zugang
    gewährt, oder wenn LEGACY_TOKEN_ADMIN=1 gesetzt ist."""
    return (not login_grants_access()) or _env("LEGACY_TOKEN_ADMIN") == "1"


def public_url():
    return _env("COREPASS_PUBLIC_URL", "https://status.m8u.de").rstrip("/")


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


def address_from_pubkey(pubkey, prefix="cb"):
    """Core-Adresse eines Ed448-Schlüssels (57 Byte): letzte 20 Byte von
    SHA3-256(Schlüssel), davor Netzpräfix und ICAN-Prüfziffern."""
    bban = hashlib.sha3_256(pubkey).digest()[-20:].hex()
    digits = "".join(str(int(c, 36)) for c in bban + prefix + "00")
    return f"{prefix}{98 - int(digits) % 97:02d}{bban}"


_SIG_RE = re.compile(r"[0-9a-f]{342}")          # 171 Byte
_SESSION_RE = re.compile(r"[0-9a-f]{32}")       # unsere Challenge-IDs (token_hex(16))


def verify_login_signature(session_value, core_id, signature):
    """Prüft eine Antwort der CorePass-App (Format siehe Modulkopf):
    Schlüssel gehört zur CoreID und hat SHA3-256(bytes.fromhex(session))
    signiert. Gibt (ok, grund) zurück."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PublicKey
    core_id = normalize_ican(core_id)
    sig_hex = (signature or "").strip().lower()
    if sig_hex.startswith("0x"):
        sig_hex = sig_hex[2:]
    if not _SIG_RE.fullmatch(sig_hex):
        return False, "signature_format"
    if not _SESSION_RE.fullmatch(session_value or ""):
        return False, "session_format"
    blob = bytes.fromhex(sig_hex)
    sig, pubkey = blob[:114], blob[114:]
    if not _ICAN_RE.match(core_id) or address_from_pubkey(pubkey, core_id[:2]) != core_id:
        return False, "key_not_coreid"
    try:
        Ed448PublicKey.from_public_bytes(pubkey).verify(
            sig, hashlib.sha3_256(bytes.fromhex(session_value)).digest())
    except (InvalidSignature, ValueError):
        return False, "bad_signature"
    return True, ""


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
    conn.execute("""CREATE TABLE IF NOT EXISTS login_challenge (
        id TEXT PRIMARY KEY, created INTEGER NOT NULL,
        status TEXT NOT NULL, core_id TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS login_capture (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT NOT NULL,
        method TEXT, content_type TEXT, query TEXT, body TEXT, headers TEXT,
        session_value TEXT, challenge_found INTEGER, core_id TEXT,
        whitelisted INTEGER, signature TEXT)""")
    for table in ("wallet_override", "wallet_log"):      # ab v2.4.0: Name zur Adresse
        if "label" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN label TEXT")


MAX_LABEL = 60


def clean_label(value):
    """Name zur Adresse: einzeilig, ohne Steuerzeichen, höchstens 60 Zeichen."""
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", value or "")).strip()[:MAX_LABEL]


def audit(action, actor="", address=None, expires_at=None, label=None):
    with _db() as db:
        db.execute("INSERT INTO wallet_log (ts, actor, action, address, expires_at, ip, label) VALUES (?,?,?,?,?,?,?)",
                   (int(time.time()), actor, action, address, expires_at, request.remote_addr, label or None))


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
            db.execute("INSERT INTO wallet_log (ts, actor, action, address, expires_at, ip, label) VALUES (?,?,?,?,?,NULL,?)",
                       (now, "system", "override_expired", row["address"], row["expires_at"], row["label"]))
            return None
        return dict(row) if row else None


def effective_wallet():
    """Das, was die Miner bekommen: gültiger Override, sonst Standardadresse."""
    ov = get_override()
    return ov["address"] if ov else load_default_wallet()


def set_wallet(address, actor, hours=None, label=""):
    """hours=None → dauerhaft (ersetzt Standardadresse), sonst temporär.
    label: optionaler Name zur Adresse. Gibt (ok, meldung) zurück."""
    if not is_valid_ican(address):
        return False, "Ungültige Adresse (Format oder Prüfsumme stimmt nicht)."
    address = canonical_ican(address)
    label = clean_label(label)
    now = int(time.time())
    if hours is None:
        save_default_wallet(address)
        with _db() as db:
            db.execute("DELETE FROM wallet_override WHERE id = 1")
        audit("set_permanent", actor, address, label=label)
        return True, "Adresse dauerhaft übernommen."
    if not (1 <= hours <= MAX_OVERRIDE_HOURS):
        return False, f"Dauer muss zwischen 1 und {MAX_OVERRIDE_HOURS} Stunden liegen."
    expires = now + int(hours * 3600)
    with _db() as db:
        db.execute("""INSERT INTO wallet_override (id, address, expires_at, set_by, set_at, label)
                      VALUES (1,?,?,?,?,?)
                      ON CONFLICT(id) DO UPDATE SET address=excluded.address,
                      expires_at=excluded.expires_at, set_by=excluded.set_by, set_at=excluded.set_at,
                      label=excluded.label""",
                   (address, expires, actor, now, label or None))
    audit("set_temporary", actor, address, expires, label=label)
    return True, f"Temporäre Adresse gesetzt, gültig bis {fmt_ts(expires)}."


def clear_override(actor):
    with _db() as db:
        row = db.execute("SELECT address, label FROM wallet_override WHERE id = 1").fetchone()
        db.execute("DELETE FROM wallet_override WHERE id = 1")
    audit("override_cleared", actor, row["address"] if row else None, label=row["label"] if row else None)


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


def fmt_duration(entry):
    """Eingestellte Dauer eines Protokolleintrags: bei 'set_temporary' die Zeit
    zwischen Setzen und Ablauf, bei 'set_permanent' „dauerhaft“."""
    if entry.get("action") == "set_permanent":
        return "dauerhaft"
    if entry.get("action") != "set_temporary" or not entry.get("expires_at"):
        return ""
    hours = round((entry["expires_at"] - entry["ts"]) / 3600, 2)
    preset = dict(DURATION_PRESETS).get(int(hours)) if hours == int(hours) else None
    return preset or f"{hours:g} Stunden"


def short(addr):
    return f"{addr[:6]}…{addr[-6:]}" if addr and len(addr) > 14 else (addr or "–")


# ---------------------------------------------------------------------------
# CorePass-Login (corepass:login)
# ---------------------------------------------------------------------------

def _quote(value):
    return urllib.parse.quote(value, safe="")


def login_uris(challenge_id):
    """Deeplinks für einen Login-Vorgang. type=callback: die App schickt einen
    POST an conn. type=app-link: die App öffnet conn mit den Werten als Query."""
    base, sess = public_url(), _quote(challenge_id)
    return {
        "callback": f"corepass:login/?sess={sess}&conn={_quote(base + '/auth/corepass/callback')}&type=callback",
        "app_link": f"corepass:login/?sess={sess}&conn={_quote(base + '/auth/corepass/app-link')}&type=app-link",
    }


def qr_svg(data):
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, border=2)
    return img.to_string(encoding="unicode")


def open_challenge():
    """Login-Vorgang dieses Browsers holen oder anlegen. Er ist an die
    Flask-Sitzung gebunden: Nur der Browser, der den QR-Code zeigt, bekommt
    das Ergebnis. Gibt (id, angelegt) zurück, (None, None) bei Überlast."""
    now = int(time.time())
    cid = session.get("login_challenge")
    with _db() as db:
        db.execute("DELETE FROM login_challenge WHERE created < ?", (now - 2 * CHALLENGE_TTL,))
        if cid:
            row = db.execute("SELECT * FROM login_challenge WHERE id = ?", (cid,)).fetchone()
            if row and row["status"] == "pending" and row["created"] > now - CHALLENGE_TTL + 60:
                return cid, row["created"]
        if db.execute("SELECT COUNT(*) FROM login_challenge").fetchone()[0] >= MAX_OPEN_CHALLENGES:
            return None, None
        cid = secrets.token_hex(16)
        db.execute("INSERT INTO login_challenge (id, created, status) VALUES (?,?,'pending')", (cid, now))
    session["login_challenge"] = cid
    return cid, now


def _parse_body(raw, content_type):
    ct = (content_type or "").split(";")[0].strip().lower()
    text = raw.decode("utf-8", "replace")
    if "json" in ct or text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    if ct == "application/x-www-form-urlencoded" or ("=" in text and not text.lstrip().startswith("{")):
        return {k: v[0] for k, v in urllib.parse.parse_qs(text, keep_blank_values=True).items()}
    return {}


def _pick(data, *names):
    for name in names:
        value = data.get(name)
        if value not in (None, ""):
            return value if isinstance(value, str) else json.dumps(value)
    return ""


_SKIP_HEADERS = {"cookie", "authorization"}


def record_login_response(kind):
    """Antwort der CorePass-App vollständig aufzeichnen (Header ohne Cookies,
    Rohdaten, erkannte Felder). Gibt (passt_zu_offenem_vorgang, session,
    coreid, signatur) zurück."""
    request.max_content_length = MAX_CALLBACK_BYTES      # Flask >= 3.1
    raw = request.get_data(cache=True)
    data = _parse_body(raw, request.content_type)
    for key in request.args:
        data.setdefault(key, request.args.get(key))
    sess_val = _pick(data, "session", "sess", "sessionId")
    core = normalize_ican(_pick(data, "coreID", "coreId", "coreid"))
    signature = _pick(data, "signature")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _SKIP_HEADERS}
    now = int(time.time())
    with _db() as db:
        row = db.execute("SELECT * FROM login_challenge WHERE id = ?", (sess_val,)).fetchone() if sess_val else None
        found = bool(row) and row["status"] == "pending" and row["created"] > now - CHALLENGE_TTL
        db.execute("""INSERT INTO login_capture (ts, kind, method, content_type, query, body, headers,
                          session_value, challenge_found, core_id, whitelisted, signature)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (now, kind, request.method, request.content_type, request.query_string.decode("latin-1"),
                    raw.decode("utf-8", "replace"), json.dumps(headers), sess_val, int(found), core,
                    int(bool(core) and core in allowed_admins()), signature))
        db.execute("DELETE FROM login_capture WHERE id NOT IN "
                   "(SELECT id FROM login_capture ORDER BY id DESC LIMIT ?)", (MAX_CAPTURES,))
    return found, sess_val, core, signature


def handle_login_response(kind):
    """Antwort aufzeichnen und den Login-Vorgang entscheiden. Gibt den neuen
    Status zurück (captured | authenticated | invalid | denied) oder None,
    wenn die Antwort zu keinem offenen Vorgang passt."""
    found, sess_val, core, signature = record_login_response(kind)
    if not found:
        return None
    if login_mode() == "capture":
        status, action = "captured", "login_captured"
    else:
        ok, reason = verify_login_signature(sess_val, core, signature)
        if not ok:
            current_app.logger.warning("CorePass-Login abgelehnt (%s) für %s", reason, core)
            status, action = "invalid", "login_failed"
        elif core not in allowed_admins():
            status, action = "denied", "login_denied"
        else:
            status, action = "authenticated", None    # protokolliert beim Einlösen
    with _db() as db:
        cur = db.execute("UPDATE login_challenge SET status = ?, core_id = ? WHERE id = ? AND status = 'pending'",
                         (status, core, sess_val))
    if cur.rowcount != 1:       # gleichzeitige zweite Antwort
        return None
    if action:  # nur passende Antworten ins Änderungsprotokoll, sonst ließe es sich zuspammen
        audit(action, core)
    return status


def consume_authenticated_login():
    """Ist der Login-Vorgang dieses Browsers bestätigt, wird er genau einmal
    eingelöst und eine Admin-Sitzung angelegt. Gibt True zurück, wenn ja."""
    cid = session.get("login_challenge")
    if not cid or not login_grants_access():
        return False
    with _db() as db:
        row = db.execute("SELECT core_id FROM login_challenge WHERE id = ? AND status = 'authenticated'",
                         (cid,)).fetchone()
        if not row:
            return False
        cur = db.execute("UPDATE login_challenge SET status = 'consumed' WHERE id = ? AND status = 'authenticated'",
                         (cid,))
        if cur.rowcount != 1:
            return False
    core, admins = row["core_id"], allowed_admins()
    if core not in admins:
        return False
    session.clear()
    session.permanent = True
    session.update(core_id=core, name=admins[core], exp=int(time.time()) + SESSION_TTL,
                   csrf=secrets.token_urlsafe(24))
    audit("login", core)
    return True


# ---------------------------------------------------------------------------
# Sitzung / Zugriff
# ---------------------------------------------------------------------------

def current_actor():
    """(actor, methode) oder (None, None). methode: 'corepass' | 'token'."""
    cid = session.get("core_id")
    if cid and login_grants_access() and session.get("exp", 0) > time.time() and cid in allowed_admins():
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

@bp.route("/auth/corepass/callback", methods=["POST"])
def corepass_callback():
    if not corepass_enabled():
        return jsonify(error="CorePass-Login ist nicht eingerichtet."), 404
    status = handle_login_response("callback")
    if status is None:
        return jsonify(error="Unbekannter oder abgelaufener Login-Vorgang."), 404
    if status in ("captured", "authenticated"):
        return jsonify(status="ok"), 200
    return jsonify(error="Login abgelehnt."), 403


_STATUS_TEXT = {
    "captured": ("Antwort von CorePass aufgezeichnet. In der Testphase wird der Login nicht freigeschaltet.", True),
    "authenticated": ("Login bestätigt.", True),
    "invalid": ("Login abgelehnt: Signatur ungültig.", False),
    "denied": ("Diese CoreID ist nicht für die Verwaltung freigegeben.", False),
}


@bp.route("/auth/corepass/app-link")
def corepass_app_link():
    if not corepass_enabled():
        return "CorePass-Login ist nicht eingerichtet.", 404
    status = handle_login_response("app-link")
    flash(*_STATUS_TEXT.get(status, ("Unbekannter oder abgelaufener Login-Vorgang.", False)))
    return redirect("/admin")


@bp.route("/auth/corepass/status")
def corepass_status():
    if consume_authenticated_login():
        return jsonify(status="authenticated")
    cid = session.get("login_challenge")
    if not corepass_enabled() or not cid:
        return jsonify(status="none")
    with _db() as db:
        row = db.execute("SELECT status, created FROM login_challenge WHERE id = ?", (cid,)).fetchone()
    if not row or (row["status"] == "pending" and row["created"] <= time.time() - CHALLENGE_TTL):
        return jsonify(status="expired")
    return jsonify(status=row["status"])


@bp.route("/logout", methods=["POST"])
def logout():
    if csrf_ok():
        session.clear()
    return redirect("/admin")


@bp.route("/admin")
def admin():
    actor, method = current_actor()
    if not actor and consume_authenticated_login():
        actor, method = current_actor()
    flash_msg = session.pop("flash", None)
    if not actor:
        if not corepass_enabled():
            if not flash_msg:
                return "Unauthorized", 401
            return render_template_string(PAGE, css=current_app.config["MS_CSS"], mode="login",
                                          flash=flash_msg, configured=False)
        cid, created = open_challenge()
        if not cid:
            return render_template_string(PAGE, css=current_app.config["MS_CSS"], mode="login", flash=flash_msg,
                                          configured=True, error="Zu viele offene Login-Vorgänge, bitte später erneut versuchen.")
        uris = login_uris(cid)
        return render_template_string(
            PAGE, css=current_app.config["MS_CSS"], mode="login", flash=flash_msg, configured=True,
            capture=login_mode() == "capture", qr=qr_svg(uris["callback"]), uri=uris["callback"],
            app_link=uris["app_link"], ttl=max(0, created + CHALLENGE_TTL - int(time.time())))
    if method == "corepass" and not session.get("csrf"):
        session["csrf"] = secrets.token_urlsafe(24)
    ov = get_override()
    return render_template_string(
        PAGE, css=current_app.config["MS_CSS"], mode="admin", flash=flash_msg,
        method=method, name=session.get("name") if method == "corepass" else "Token-Zugang",
        csrf=session.get("csrf", ""), token=request.args.get("token", "") if method == "token" else "",
        default=load_default_wallet(), override=ov, effective=ov["address"] if ov else load_default_wallet(),
        remaining=_remaining(ov), expires=fmt_ts(ov["expires_at"]) if ov else "",
        presets=DURATION_PRESETS, log=recent_log(), fmt_ts=fmt_ts, short=short, fmt_duration=fmt_duration,
        max_label=MAX_LABEL)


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
    ok, msg = set_wallet(wallet, actor, hours, request.form.get("label", ""))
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
    input[type=text].plain{font-family:inherit}
    .card.wide{max-width:980px}
    .lname{font-size:.8rem;color:#e0b050;margin-top:.2rem}
    table.log th{text-align:left;font-weight:600;color:#666;padding:.25rem .4rem}
    table.log .full{font-family:monospace;color:#4a9eff;word-break:break-all}
    table.log .nw{white-space:nowrap}
    .btn{background:#4a9eff;color:#fff;border:none;border-radius:6px;padding:.6rem 1.5rem;cursor:pointer;font-size:.9rem;font-weight:600;text-decoration:none;display:inline-block}
    .btn.sec{background:#2a2d3e}
    .msg{padding:.8rem 1.2rem;border-radius:8px;margin-bottom:1.5rem;max-width:640px}
    .ok{background:#1a3a2a;color:#4caf82}.bad{background:#3a1a1a;color:#e57373}.warn{background:#3a321a;color:#e0b050}
    .qr{background:#fff;border-radius:8px;padding:10px;width:260px;max-width:100%;margin:.5rem 0 1rem}
    .qr svg{display:block;width:100%;height:auto}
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
      {% if not configured %}
        <p class="bad msg">CorePass-Login ist noch nicht eingerichtet.</p>
      {% elif error %}
        <p class="bad msg">{{ error }}</p>
      {% else %}
        {% if capture %}<div class="msg warn">Testphase: Die Antwort deiner CorePass-App wird nur aufgezeichnet. Ein Login ist noch nicht möglich.</div>{% endif %}
        <p style="color:#ccc">Mit der CorePass-App scannen:</p>
        <div class="qr">{{ qr | safe }}</div>
        <p><a class="btn" href="{{ uri }}">In CorePass öffnen</a></p>
        <p style="font-size:.8rem;color:#888">Auf diesem Gerät: Button tippen, in CorePass bestätigen, dann hierher zurückwechseln.</p>
        {% if capture %}<p style="font-size:.8rem"><a href="{{ app_link }}" style="color:#888">Variante App-Link (nur zum Testen)</a></p>{% endif %}
        <p id="lstat" class="subtitle">Warte auf CorePass … (QR-Code gültig {{ ttl // 60 }} min)</p>
        <script>
          (function () {
            var el = document.getElementById('lstat'), end = Date.now() + {{ ttl }} * 1000;
            function tick() {
              fetch('/auth/corepass/status', {credentials: 'same-origin', cache: 'no-store'})
                .then(function (r) { return r.json(); })
                .then(function (d) {
                  if (d.status === 'authenticated') { location.reload(); return; }
                  if (d.status === 'captured') {
                    el.textContent = 'Antwort von CorePass ist angekommen und wurde aufgezeichnet. In der Testphase wird der Login nicht freigeschaltet.';
                    el.className = 'msg ok'; return;
                  }
                  if (d.status === 'invalid' || d.status === 'denied') {
                    el.textContent = d.status === 'denied'
                      ? 'Diese CoreID ist nicht für die Verwaltung freigegeben.'
                      : 'Login abgelehnt: Signatur ungültig.';
                    el.className = 'msg bad'; return;
                  }
                  if (d.status === 'expired' || Date.now() > end) {
                    el.innerHTML = 'Abgelaufen. <a href="/admin" style="color:#4a9eff">Neuen QR-Code laden</a>'; return;
                  }
                  setTimeout(tick, 2000);
                })
                .catch(function () { setTimeout(tick, 4000); });
            }
            setTimeout(tick, 2000);
          })();
        </script>
      {% endif %}
    </div>
  {% else %}
    <p class="subtitle">Angemeldet als {{ name }}. Die Miner holen die Adresse bei jedem Zyklus (alle 5–15 Minuten) neu ab; Änderungen und Abläufe wirken also mit dieser Verzögerung.</p>

    <div class="card">
      <div class="lbl">Aktuell an die Miner ausgeliefert</div>
      <div class="addr">{{ effective or '(nicht gesetzt)' }}</div>
      {% if override and override.label %}<div class="lname">{{ override.label }}</div>{% endif %}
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
          <input type="text" name="wallet" required autocomplete="off" spellcheck="false" placeholder="CB…"></div>
        <div class="row"><div class="lbl">Name (optional)</div>
          <input type="text" name="label" maxlength="{{ max_label }}" autocomplete="off" class="plain" placeholder="z. B. Test-Wallet Dezember"></div>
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
    <div class="card wide"><div class="lbl">Letzte Änderungen</div>
      <table class="log">
        <tr><th>Zeit</th><th>Aktion</th><th>Adresse / Name</th><th>Dauer</th><th>von</th></tr>
        {% for e in log %}
        <tr><td class="nw">{{ fmt_ts(e.ts) }}</td><td>{{ e.action }}</td>
          <td><span class="full">{{ e.address or '–' }}</span>{% if e.label %}<div class="lname">{{ e.label }}</div>{% endif %}</td>
          <td class="nw">{{ fmt_duration(e) }}</td><td class="nw">{{ short(e.actor) if e.actor else '' }}</td></tr>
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
        SESSION_COOKIE_SECURE=public_url().startswith("https://"),
        PERMANENT_SESSION_LIFETIME=SESSION_TTL,
    )
    app.secret_key = _load_secret(secret_file)
    app.register_blueprint(bp)
