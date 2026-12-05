# ADR-0013: LAN-Zugriff mit namensbeschränkter lokaler CA und Kopplung per Einmal-Token

- **Status:** angenommen (PO, 2026-12-05, mit Auflagen, siehe unten)
- **Datum:** 2026-12-05
- **Jira:** KAN-54

## Kontext
Die PWA (ADR-0006) soll sich auf dem Smartphone des Piloten installieren lassen. Browser erlauben Service Worker und die Installation nur in einem sicheren Kontext. Im LAN heißt das HTTPS mit einem Zertifikat, dem das Handy vertraut. Bisher bindet `drone-scan serve` nur an Loopback (KAN-52). Sobald der Server im WLAN erreichbar ist, könnte jedes Gerät im Netz Scans ansehen, Videos hochladen oder GPU-Jobs starten. Scans zeigen private Wohnungen, deshalb ist ein Zugriffsschutz Pflicht. Der Schutz gegen DNS-Rebinding und CSRF aus KAN-52 (Host/Origin-Prüfung) bleibt bestehen.

Randbedingungen: offline (CLAUDE.md Regel 3), kein Cloud-Dienst und keine öffentliche Domain. Das Zielgerät ist Android (Pixel 8 Pro mit GrapheneOS, Browser Vanadium/Chromium). Eine CA auf dem Gerät installiert nur der Nutzer selbst. Private Schlüssel kommen nie ins Repo und nie in Logs.

## Entscheidung
1. **TLS mit eigener, namensbeschränkter CA.** `drone-scan lan cert` erzeugt mit der Python-Bibliothek `cryptography` eine lokale CA. Sie trägt die X.509-Erweiterung *Name Constraints* (kritisch) und darf damit nur die LAN-Adresse bzw. den Namen des Rechners sowie `localhost`/`127.0.0.1` signieren. Dazu kommt ein Serverzertifikat mit höchstens 397 Tagen Laufzeit. Alles liegt in `$XDG_STATE_HOME/drone-scan/lan/` (Verzeichnis 0700, Dateien 0600). Auf das Handy kommt nur das öffentliche `ca.crt`.
2. **LAN nur auf ausdrücklichen Wunsch.** `drone-scan serve --lan [--host <ip>]` bindet an genau eine konkrete LAN-Adresse und zusätzlich an 127.0.0.1, beides nur mit TLS. Ein Binden an `0.0.0.0` oder `::` wird immer abgelehnt. Ports und Firewall bleiben unverändert. Ohne `--lan` läuft der Server wie bisher nur auf Loopback über HTTP.
3. **Kopplung per Einmal-Token und QR-Code.** Beim Start zeigt der Server im Terminal einen QR-Code mit `https://<ip>:<port>/pair?t=<token>`. Das Token hat 256 Bit, gilt nur einmal und läuft nach `server.lan_pair_ttl_min` ab. `/pair` tauscht es gegen ein Sitzungs-Cookie `__Host-dronescan_session` (HttpOnly, Secure, SameSite=Strict, Path=/, Laufzeit `server.lan_session_days`) und leitet danach ohne Token in der URL weiter. Der Server speichert Tokens und Sitzungen nur als SHA-256-Hashes (`state.json`, 0600). Weitere Geräte koppelt `drone-scan lan pair` oder ein QR-Code in der Oberfläche am Laptop (nur über Loopback). `drone-scan lan unpair` widerruft alle Sitzungen und offenen Codes, auch für laufende Fortschritts-Streams (SSE). Fehlversuche an `/pair` werden je Gerät begrenzt.
4. **Durchsetzung.** Clients von Loopback brauchen keine Sitzung. LAN-Clients brauchen für `/api/*` und alle Scandaten eine gültige Sitzung, sonst 401 `server.not_paired`. Ohne Sitzung erreichbar sind nur `/pair`, `/ca.crt` und das statische PWA-Bundle: Das ist öffentlicher AGPL-Code ohne Scandaten, und Browser laden das Manifest ohne Cookies. Die Host/Origin-Prüfung aus KAN-52 erlaubt zusätzlich nur die gebundene LAN-Adresse bzw. den Zertifikatsnamen.

### Auflagen des PO (2026-12-05)
1. Das Kopplungstoken erscheint nie in Logs (structlog, uvicorn-Access-Log, Fehlermeldungen). Ein Test zeichnet die Logs während einer Kopplung auf und prüft, dass das Token fehlt.
2. Nach erfolgreichem Einlösen leitet `/pair` mit 303 auf eine URL ohne Token weiter, damit es nicht im Verlauf oder in der Adresszeile bleibt. Auch fehlgeschlagene oder abgelaufene Tokens hinterlassen keine Spur in den Logs.
3. Vanadium und Name Constraints: Die Doku beschreibt eine manuelle Prüfung, die der PO auf dem Pixel 8 Pro durchführt (CA installieren, Seite öffnen, keine Zertifikatswarnung). Automatisch prüft Chromium (Playwright), dass die Constraints durchgesetzt werden. Lehnt Vanadium die CA ab, werden die Constraints nicht stillschweigend gelockert, sondern es folgt ein neues ADR.

### Verworfene Alternativen
- **mkcert:** BSD-3-Clause und lizenzrechtlich in Ordnung, erzeugt aber eine CA ohne Name Constraints. Würde deren Schlüssel kopiert, ließe sich jeder HTTPS-Verkehr des Handys abfangen. Außerdem bräuchten wir ein zusätzliches Go-Binary und mkcert verändert die Trust-Stores des Laptops.
- **Selbstsigniertes Zertifikat mit Klick durch die Warnung:** Bei Zertifikatsfehlern registriert Chromium keinen Service Worker. Die PWA ließe sich also nicht installieren, und die Nutzer würden daran gewöhnt, TLS-Warnungen wegzuklicken.
- **Nur HTTP im LAN, geschützt durch ein Passwort:** Kein sicherer Kontext, also keine Installation. Außerdem gingen Passwort und Daten im Klartext durchs WLAN.
- **Öffentliche Domain mit Let's Encrypt (DNS-01):** Braucht Netzwerkzugriff und einen externen Dienst, was gegen die Offline-Regel verstößt.
- **Token in jeder URL oder als Bearer-Header statt Cookie:** Das Token könnte über Verlauf, Referrer oder Logs nach außen gelangen. Ein HttpOnly-Cookie ist für Skripte nicht lesbar und funktioniert auch bei `<video>`- und Szenen-Downloads.

### Umsetzungshinweise (2026-12-05, KAN-54)
- **Zu Auflage 3, Freigabe durch den PO offen:** Mit einer installierten Nutzer-CA lässt sich Chromium im Playwright-Image nicht automatisch testen, weil `certutil` und eine NSS-Datenbank fehlen. Die Namensbeschränkung wird stattdessen automatisch mit dem webpki-Prüfer von `cryptography` getestet. Fremde IP-Adressen und Domains werden abgelehnt (`tests/test_lan.py`), TLS läuft Ende zu Ende über OpenSSL. Die PWA selbst prüft Playwright in Chromium über localhost. Am Gerät bleibt die manuelle Prüfung aus `docs/lan-handy.md`.
- **Zu Auflage 2:** Ein fehlgeschlagener Versuch erzeugt nur das Ereignis `pairing_failed`, ohne Token, Adresse oder Pfad.
- Der Service Worker wird auch auf `http://localhost` am Server registriert, denn Browser behandeln Loopback als sicheren Kontext. Im LAN ist er nur über HTTPS aktiv.
- Die CA hat zusätzlich EKU `serverAuth` und für E-Mail-Adressen und URIs einen nie passenden Teilbaum `.invalid`. Mit einem kopierten Schlüssel lassen sich damit auch keine S/MIME- oder Client-Zertifikate signieren.

## Konsequenzen
+ PWA installierbar, Service Worker möglich; Daten im WLAN verschlüsselt und nur für gekoppelte Geräte zugänglich.
+ Gerät der CA-Schlüssel nach außen, betrifft das nur die eigene LAN-Adresse, nicht beliebige Websites.
+ Keine neuen externen Werkzeuge. Neue Python-Abhängigkeiten im Extra `server`: `cryptography` (Apache-2.0 OR BSD-3-Clause, bündelt OpenSSL unter Apache-2.0 und Rust-Crates unter MIT/Apache), dazu `cffi` (MIT-0, PO-Entscheidung vom 2026-12-05) und `segno` (BSD-3-Clause) für den QR-Code. Kein NC-Anteil, kein GPU-Code, keine Auswirkung auf VRAM.
- Die CA muss der Nutzer einmalig selbst auf dem Handy installieren (Anleitung `docs/lan-handy.md`).
- Ändert sich die LAN-Adresse (DHCP), muss das Serverzertifikat neu erzeugt werden. Empfehlung: im Router eine feste Adresse reservieren.
- Ob Vanadium Nutzer-CAs mit Name Constraints akzeptiert, wird am Gerät geprüft. Falls nicht, entscheidet der PO über eine CA ohne Constraints (neues ADR).
- Das PWA-Bundle (Code, Icons) ist im WLAN auch ohne Kopplung abrufbar. Scandaten sind es nicht.
