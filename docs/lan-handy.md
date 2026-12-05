# Handy im WLAN: HTTPS, Kopplung, App installieren

Anleitung zu KAN-54 (US-039) und ADR-0013. Damit öffnest du drone-scan auf dem Handy und installierst die App auf dem Startbildschirm. Getestet wird mit einem Pixel 8 Pro unter GrapheneOS und dem Browser Vanadium (Chromium-basiert). Mit Chrome auf Android funktioniert es genauso.

**Reihenfolge auf dem Server-Rechner:** `make setup` → `make viewer-build` → `drone-scan lan cert` → `drone-scan serve --lan`. `make setup` baut die Weboberfläche bereits mit; `make viewer-build` wiederholst du nach Änderungen am Viewer oder wenn `viewer/dist/` fehlt (fehlende Pakete installiert es selbst). Ohne gebaute Oberfläche bricht `serve --lan` mit `server.viewer_missing` ab.

**Vorab: feste Adresse und Firewall**

- Der Server-Rechner braucht eine **feste LAN-Adresse**. Hat er mehrere Netzwerkschnittstellen im selben Subnetz (z. B. Kabel und WLAN), wähle eine davon aus, am besten das Kabel, und reserviere sie im Router.
- Ist auf dem Server-Rechner eine lokale Firewall aktiv (z. B. ufw), öffnest du Port 8765 für dein Heimnetz selbst, z. B. `sudo ufw allow from 192.168.1.0/24 to any port 8765 proto tcp`. drone-scan verändert Firewall-Regeln nie.

**Grundsätze**

- Der Server ist im WLAN nur erreichbar, wenn du ihn mit `--lan` startest. Ohne `--lan` bleibt er auf dem Server-Rechner (localhost).
- Die Verbindung läuft über HTTPS mit einer **eigenen lokalen CA**. Sie kann nur Zertifikate für die Adresse(n) deines Server-Rechners ausstellen (X.509 *Name Constraints*). Würde ihr Schlüssel kopiert, könnte damit niemand andere Webseiten auf deinem Handy fälschen.
- Nur **gekoppelte** Geräte sehen Scans, laden hoch oder starten Jobs. Andere Geräte im WLAN bekommen nur die leere App-Hülle, also öffentlichen Quellcode ohne Daten.
- Die CA auf dem Handy installierst **du selbst**. drone-scan verändert weder dein Handy noch die Firewall oder den Router.

## 1. Feste Adresse für den Server-Rechner (empfohlen)

Das Zertifikat gilt für eine bestimmte IP-Adresse. Reserviere im Router (DHCP) eine feste Adresse für den Server-Rechner. Sonst musst du nach einem Adresswechsel ein neues Zertifikat und eine neue CA erzeugen (Fehler `server.lan_cert_mismatch`).

Die aktuelle Adresse zeigt dieser Befehl:

```bash
ip -brief address
```

## 2. Zertifikat erzeugen

```bash
drone-scan lan cert --host 192.168.178.20
```

Ohne `--host` nimmt drone-scan die Adresse der Standardroute. Die Ausgabe nennt die Datei `ca.crt`, ihren **SHA-256-Fingerabdruck**, die Adressen und die Gültigkeit.

Alle Dateien liegen in `~/.local/state/drone-scan/lan/` bzw. `$XDG_STATE_HOME/drone-scan/lan/`, abweichend in `$DRONESCAN_LAN_DIR`. Der Ordner hat die Rechte 0700, die Dateien 0600. Die privaten Schlüssel (`ca.key`, `server.key`) verlassen diesen Ordner nie. Gib sie nicht weiter und kopiere sie nicht ins Repo.

`drone-scan serve --lan` erzeugt fehlende Zertifikate auch selbst und erneuert das Serverzertifikat 30 Tage vor Ablauf. Die CA bleibt dabei dieselbe. Eine neue CA gibt es nur mit `drone-scan lan cert --force`. Danach musst du sie auf dem Handy neu installieren und die alte entfernen.

## 3. CA auf dem Handy installieren (einmalig, nur durch den PO)

Kopiere `ca.crt` auf das Handy, am besten per USB-Kabel oder über einen anderen vertrauenswürdigen Weg. Alternativ öffnest du bei laufendem Server `https://<adresse>:8765/ca.crt` im Browser des Handys. Weil die CA noch fehlt, warnt der Browser hier einmalig. Das ist das einzige Mal, dass du die Warnung übergehst („Erweitert“ → „Weiter“).

Installation unter GrapheneOS bzw. Android 14/15 (die Menünamen können je nach Version leicht abweichen):

1. **Einstellungen → Sicherheit und Datenschutz → Weitere Sicherheits- und Datenschutzeinstellungen → Verschlüsselung und Anmeldedaten → Zertifikat installieren → CA-Zertifikat**.
2. Die Warnung bestätigen und `ca.crt` bzw. `drone-scan-ca.crt` auswählen.
3. Prüfen: Unter **Vertrauenswürdige Anmeldedaten → Nutzer** steht „drone-scan LAN CA …“. Der SHA-256-Fingerabdruck in den Details muss mit der Ausgabe von `drone-scan lan cert` bzw. `drone-scan serve --lan` übereinstimmen. Stimmt er nicht, die CA sofort wieder entfernen.
4. Vanadium bzw. Chrome einmal ganz schließen und neu öffnen.

## 4. Server starten und koppeln

```bash
drone-scan serve --lan --host 192.168.178.20
```

Das Terminal zeigt den CA-Fingerabdruck, die Adressen und einen **QR-Code**. Scanne ihn mit der Kamera des Handys und öffne den Link in Vanadium. Der Code gilt nur einmal und 10 Minuten (Profil `server.lan_pair_ttl_min`). Danach leitet die Seite auf die App ohne Code in der Adresse weiter, und das Handy bleibt 30 Tage gekoppelt (`server.lan_session_days`).

Der Code wird beim ersten Aufruf verbraucht. Hat eine Link-Vorschau (z. B. in einem Messenger) ihn vorher geöffnet, erzeuge einen neuen. Teile den Link deshalb nicht über Messenger, sondern scanne ihn direkt.

Weitere Geräte oder ein abgelaufener Code: Führe am Server-Rechner `drone-scan lan pair` aus. Alternativ öffnest du auf dem Server-Rechner `https://127.0.0.1:8765/scans.html` und wählst „QR-Code zum Koppeln anzeigen“. Neue Codes gibt es nie aus dem WLAN, nur am Server-Rechner selbst.

## 5. App installieren

In Vanadium: **Menü (⋮) → „App installieren“** bzw. **„Zum Startbildschirm hinzufügen“**. Die App startet danach im Vollbild mit der Scan-Übersicht. Die App-Hülle bleibt im Cache, damit die App auch bei ausgeschaltetem Server-Rechner öffnet. Scans, Szenen und Videos landen nie im Cache.

## 6. Entkoppeln und aufräumen

- Alle Geräte entkoppeln (auch offene QR-Codes werden ungültig, laufende Fortschrittsanzeigen enden):

  ```bash
  drone-scan lan unpair
  ```

- CA vom Handy entfernen: **Vertrauenswürdige Anmeldedaten → Nutzer → drone-scan LAN CA → Entfernen**.
- Zertifikate auf dem Server-Rechner löschen: den Ordner `~/.local/state/drone-scan/lan/` entfernen.

## Manuelle Prüfung durch den PO (Auflage 3 zu ADR-0013)

Automatisch geprüft werden die Namensbeschränkung (pytest mit dem webpki-Prüfer von `cryptography`, `tests/test_lan.py`), TLS Ende zu Ende mit OpenSSL und die PWA in Chromium (Playwright, über localhost). Eine Prüfung mit einer installierten Nutzer-CA in Chromium ist im Playwright-Image nicht automatisierbar, weil dafür `certutil` und eine NSS-Datenbank fehlen. Deshalb prüft der PO einmal pro neuer CA am Gerät:

| Schritt | Erwartung |
|---|---|
| CA wie in Abschnitt 3 installieren und den Fingerabdruck vergleichen | Der Fingerabdruck stimmt überein |
| `https://<adresse>:8765/` in Vanadium öffnen | **Keine** Zertifikatswarnung; das Schloss-Symbol zeigt als Aussteller „drone-scan LAN CA …“ |
| QR-Code scannen | Die Scan-Übersicht erscheint, ohne `t=` in der Adresszeile |
| Menü → „App installieren“ | Ein Icon auf dem Startbildschirm, die App startet im Vollbild |
| Ein zweites, nicht gekoppeltes Gerät öffnet `https://<adresse>:8765/scans.html` | Die Liste bleibt leer mit dem Hinweis „nicht gekoppelt“ (`server.not_paired`) |

Zeigt Vanadium trotz installierter CA eine Zertifikatswarnung (z. B. `NET::ERR_CERT_AUTHORITY_INVALID`), dann wird die Namensbeschränkung nicht still gelockert. Notiere die Fehlermeldung in KAN-54. Über eine andere Lösung entscheidet der PO mit einem neuen ADR.

## Fehlerbilder

| Code | Bedeutung |
|---|---|
| `server.lan_address_invalid` | `--host` ist keine konkrete private Adresse (z. B. `0.0.0.0` oder eine öffentliche IP) |
| `server.lan_address_unknown` | Keine Netzwerkverbindung; Adresse mit `--host` angeben |
| `server.viewer_missing` | Weboberfläche nicht gebaut; `make viewer-build` ausführen |
| `server.lan_cert_mismatch` | Die CA gilt nicht für diese Adresse (neue DHCP-Adresse) |
| `server.not_paired` | Das Gerät ist nicht oder nicht mehr gekoppelt |
| `server.pairing_invalid` | Der QR-Code ist abgelaufen oder schon benutzt |

Alle Codes mit Abhilfe stehen in `docs/fehlercodes.md`.
