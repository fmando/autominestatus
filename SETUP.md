# Miner-Status Dashboard – Setup

## 1. Container vorbereiten (Debian 12, IP 10.10.10.125)

```bash
apt update && apt install -y python3 python3-venv curl bc

# Systemuser anlegen (kein Login, kein Home-Verzeichnis)
useradd -r -s /usr/sbin/nologin miner-status

# App-Verzeichnis anlegen
mkdir -p /opt/miner-status
chown miner-status:miner-status /opt/miner-status
```

## 2. Flask-App installieren

```bash
# app.py UND corepass_admin.py in den Container kopieren (von deinem Rechner aus):
scp app.py corepass_admin.py requirements.txt root@10.10.10.125:/opt/miner-status/

# Im Container: virtualenv + Flask
cd /opt/miner-status
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# Kurz testen (Ctrl+C zum Beenden)
venv/bin/python app.py
# → http://10.10.10.125:5000 sollte das leere Dashboard zeigen
```

## 3. systemd-Service einrichten

```bash
# Service-File in den Container kopieren:
scp miner-status.service root@10.10.10.125:/etc/systemd/system/

# Im Container:
systemctl daemon-reload
systemctl enable miner-status
systemctl start miner-status
systemctl status miner-status     # sollte "active (running)" zeigen
```

## 4. Caddy-Config auf dem Proxmox-Host ergänzen

In deine bestehende Caddyfile (oder eine neue Datei in /etc/caddy/conf.d/):

```
status.m8u.de {
    reverse_proxy 10.10.10.125:5000
}
```

Danach:
```bash
caddy reload   # oder: systemctl reload caddy
```

Caddy holt automatisch ein Let's-Encrypt-Zertifikat für status.m8u.de –
dafür muss Port 80/443 öffentlich erreichbar sein und der DNS-Eintrag
status.m8u.de auf die Hetzner-IP zeigen.

## 4b. Wallet-Verwaltung mit CorePass-Login (ab v2.3.0)

Die Miner holen die Adresse unverändert per `GET /wallet?token=…` (Miner-Token).
Unter `https://status.m8u.de/admin` lässt sich die Adresse dauerhaft oder
temporär mit Ablaufzeit setzen (danach gilt wieder die Standardadresse aus
`wallet.cfg`). Jede Änderung wird protokolliert.

Der Login läuft über das CorePass-Protokoll `corepass:login` (QR-Code bzw.
Deeplink, docs.corepass.net → „CorePass Protocol“). Die CorePass-App schickt
`signature`, `session` und `coreID` per POST an
`https://status.m8u.de/auth/corepass/callback`. Eine Registrierung bei
CorePass ist dafür nicht nötig.

Die App signiert `SHA3-256(bytes.fromhex(session))` mit Ed448 und hängt den
öffentlichen Schlüssel an (`signature` = `0x` + 114 + 57 Byte). Der Server
prüft die Signatur und dass der Schlüssel genau zur `coreID` gehört (letzte
20 Byte von SHA3-256 des Schlüssels). Bestimmt an echten Logins mit CorePass
1.72.82 (iOS) am 08.12.2026.

`COREPASS_LOGIN_MODE`:
- `off`: kein CorePass-Login, Verwaltung nur über den Token-Link.
- `capture`: Antworten der App nur aufzeichnen, nie Zugang (zum Testen).
- `verify`: Login für CoreIDs aus `admin.cfg`. Der Token-Link für die
  Verwaltung ist dann aus; Notfall-Rückfall per SSH: `LEGACY_TOKEN_ADMIN=1`
  in `corepass.env` und Dienst neu starten.

Ein Login-QR-Code gilt 5 Minuten und nur in dem Browser, der ihn anzeigt.
Die Signatur deckt nur die Session ab, nicht die Domain: CorePass-Login-QR-Codes
nur auf `status.m8u.de` selbst scannen. Die letzten 50 Antworten der App liegen
in der Tabelle `login_capture` (`status.db`).

1. `corepass.env.example` nach `/opt/miner-status/corepass.env` kopieren,
   `chmod 600`, Besitzer `miner-status`.
2. Erlaubte CoreIDs in `/opt/miner-status/admin.cfg` eintragen (siehe `admin.cfg.example`).
3. `venv/bin/pip install -r requirements.txt`, Service-Datei neu kopieren,
   `systemctl daemon-reload && systemctl restart miner-status`.

Aufzeichnungen ansehen:
`sqlite3 -line /opt/miner-status/status.db 'SELECT * FROM login_capture ORDER BY id DESC LIMIT 3'`

Tests: `venv/bin/pip install pytest && venv/bin/pytest tests`

## 5. automine.sh auf den Mining-Servern aktualisieren

Die neue automine.sh ersetzen und sicherstellen dass `curl` installiert ist:

```bash
apt install -y curl bc    # oder: yum install curl bc
chmod +x automine.sh
./automine.sh
```

Optionaler eigener Hostname (falls hostname -s nicht aussagekräftig ist):
```bash
CUSTOM_HOSTNAME="miner-berlin-01" ./automine.sh
```

## 6. Überprüfen

```bash
# Manuell eine Meldung schicken (zum Testen):
curl -X POST https://status.m8u.de/report \
  -H "Content-Type: application/json" \
  -d '{"hostname":"test-host","threads":2,"wait_sec":600,"pool_server":"de.catchthatrabbit.com","worker":"Ccloud06"}'

# Logs des Dienstes live verfolgen:
journalctl -u miner-status -f
```

## Dateiübersicht

| Datei                  | Ziel                                    |
|------------------------|-----------------------------------------|
| app.py                 | /opt/miner-status/app.py                |
| corepass_admin.py      | /opt/miner-status/corepass_admin.py     |
| corepass.env           | /opt/miner-status/corepass.env (600)    |
| admin.cfg              | /opt/miner-status/admin.cfg             |
| miner-status.service   | /etc/systemd/system/miner-status.service|
| automine.sh            | auf jedem Mining-Server                 |
