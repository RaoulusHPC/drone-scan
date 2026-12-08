# Architektur – drone-scan (Arbeitstitel)

> Gliederung nach **arc42** (Version 8). Stand: 20.11.2026 · Status: Entwurf v0.1 · Verantwortlich: Product Owner
> Verwandte Dokumente: [Projektmanagement](projektmanagement.md) · [User Stories](user-stories.md) · [Drohnen-Recherche](drohnen-recherche.md) · [ADRs](adr/)

---

## 1. Einführung und Ziele

### 1.1 Aufgabenstellung

Kleine Drohnen fliegen durch Gebäude und nehmen dabei Videos auf. Aus diesen Videos erzeugt das System **3D-Modelle der Innenräume**. Damit sind zwei Anwendungsfälle möglich:

| ID | Anwendungsfall | Kurzbeschreibung |
|---|---|---|
| UC-1 | **Verlorene Gegenstände finden** | Nutzer fragt per Text („Schlüsselbund“, „rote Brille“). Das System zeigt Fundstellen mit Belegbildern im 3D-Modell. |
| UC-2 | **Virtuelle Begehung** | Für Verkaufs- und Vermietungsgespräche wird eine begehbare, im Browser teilbare 3D-Szene mit Raumliste und Maßangaben erstellt. |
| UC-3 | Grundriss / Maße *(optional)* | Aus der Rekonstruktion werden ein 2D-Grundriss und ungefähre Flächen abgeleitet (ausdrücklich **nicht** rechtsverbindlich, z. B. keine Wohnfläche nach WoFlV). |

**Annahme (gesetzt):** Während des Flugs befinden sich keine Personen oder Tiere im Gebäude.

### 1.2 Qualitätsziele (Top 5, nach ISO/IEC 25010)

| Prio | Qualitätsziel | Konkretisierung |
|---|---|---|
| 1 | **Effizienz auf Consumer-Hardware** | Läuft vollständig auf einem Laptop mit RTX 2060 (6 GiB VRAM). Keine Stufe überschreitet 5,5 GiB VRAM pro Prozess (inkl. CUDA-Kontext). |
| 2 | **Rechtssicherheit / Lizenzreinheit** | Open Source plus NVIDIA-GPU-Laufzeit. Non-commercial-Komponenten sind erlaubt (ADR-0012, Non-Profit, nur lokale Nutzung), werden aber lückenlos erfasst. Vor jeder Weitergabe oder kommerziellen Nutzung werden sie neu geprüft. |
| 3 | **Datenschutz** | Offline-first: Alle Daten bleiben lokal. Es gibt keine Cloud-Pflicht und keine Telemetrie. |
| 4 | **Robustheit** | Schlechtes Material (Unschärfe, texturarme Wände, mehrere Akkuflüge) führt zu verwertbaren Ergebnissen oder zu **konkreten Handlungsempfehlungen**. |
| 5 | **Bedienbarkeit** | Laien kommen ohne Kommandozeile vom Video zur Begehung („Ein-Klick-Pipeline“, Bedienung per Android-Browser). |

### 1.3 Stakeholder

| Rolle | Erwartung |
|---|---|
| Product Owner / Gründer | Tragfähiges MVP, kommerzialisierbar, geringe Kosten |
| Privatnutzer (Persona „Suchende“) | Findet Gegenstände schnell, ohne Technikwissen |
| Makler / Verkäufer (Persona „Präsentierende“) | Ansprechende, teilbare Begehung; Datenschutz gegenüber Eigentümern |
| Interessent (Persona „Betrachtende“) | Begehung per Link auf Smartphone oder Laptop, ohne Installation |
| Pilot (oft = Nutzer) | Sicheres, einfaches Fliegen, klare Anweisungen zur Aufnahme |
| Entwicklung (PO + Claude Code) | Klare Schnittstellen, testbare Stufen, reproduzierbare Ergebnisse |

---

## 2. Randbedingungen

| Typ | Randbedingung |
|---|---|
| Technisch | Zielrechner: Laptop mit **RTX 2060 (6 GB, Turing, CUDA Compute Capability 7.5)**, Ubuntu LTS. Endgerät: Android-Smartphone (aktueller Chrome/Firefox). |
| Technisch | **Entwicklungsrechner:** Desktop mit **GTX 1060 6GB (Pascal, Compute Capability 6.1)**. Die zusätzlich verbaute RTX 2070 SUPER ist reserviert und wird nur mit Zustimmung des POs genutzt. Claude Code läuft lokal auf diesem Rechner. Pascal wird von aktuellen PyTorch-Builds nur noch über **CUDA-12.6-Wheels** unterstützt, **PyTorch 2.14 ist die letzte Version mit vorgefertigten Paketen** (siehe ADR-0010). Builds werden daher für `sm_61` **und** `sm_75` erzeugt, Tests laufen mit 5,0-GiB-Allocator-Grenze, damit der Zielrechner abgebildet ist. |
| Technisch | Drohne: „einfache Drohne mit Kamera“, Entwicklung ca. 100 €, Endnutzer max. 500 € → **das System muss drohnen-agnostisch sein** (Videodatei als Minimalschnittstelle). |
| Lizenz | Open Source, **bevorzugt** MIT/BSD/Apache-2.0. **Copyleft** (GPL/AGPL) nur als eigenständiges Werkzeug bzw. als separater Prozess. **Non-commercial/research-only erlaubt** (ADR-0012), im Lizenz-Gate als `NC` markiert. Proprietäre NVIDIA-GPU-Laufzeit erlaubt. Docker-Images nur lokal, nie in eine Registry. |
| Organisatorisch | Ein Gründer als Product Owner, Implementierung überwiegend mit Claude Code. Projektmanagement in **Jira** (Projekt „DRN“ (Schlüssel `KAN`)). |
| Rechtlich | DSGVO bei Aufnahmen fremder Räume; Haftpflicht für Drohnenbetrieb klären. Reiner Innenraumflug unterliegt nach gängiger Auslegung nicht den EU-Luftraumregeln (keine Kenntnisnachweispflicht). Das ist vor dem kommerziellen Einsatz juristisch zu bestätigen. |
| Konventionen | Doku auf Deutsch, Code/Bezeichner/Commits auf Englisch. arc42 für Architektur, ADRs (Nygard-Format) für Entscheidungen. |

---

## 3. Kontextabgrenzung

### 3.1 Fachlicher Kontext

```mermaid
flowchart LR
  P([Pilot / Nutzer]) -- fliegt --> D[Drohne mit Kamera]
  P -- bedient --> A[Android-Smartphone]
  D -- Videodatei<br/>(SD/USB/WLAN) --> S[(drone-scan<br/>auf Laptop)]
  A -- Upload, Suche,<br/>Begehung (Browser) --> S
  S -- Begehungslink /<br/>Export-Paket --> B([Interessent / Betrachtende])
  S -. MAVLink, ab M5 .-> D
  H[(Modell-Registry<br/>einmaliger Download)] -. Gewichte + Lizenzen .-> S
```

| Nachbar | Eingabe ins System | Ausgabe aus dem System |
|---|---|---|
| Drohne | Video (MP4/MOV), optional Telemetrie (CSV/MAVLink-Log) | ab M5: Flugbefehle (nur Simulation bzw. explizit freigegeben) |
| Android-Smartphone | Upload, Suchanfragen, Bedienung | Fortschritt, Begehung, Treffer |
| Betrachtende | – | statisches Viewer-Bundle oder Link im LAN |
| Modell-Registry (z. B. Hugging Face) | Modellgewichte (einmalig, versioniert, Lizenz geprüft) | – |

### 3.2 Technischer Kontext

- **Drohne → Laptop:** Dateitransfer (microSD, USB-Massenspeicher oder Herstellerapp → Smartphone → Upload). Es gibt keine Abhängigkeit von Hersteller-SDKs.
- **Smartphone ↔ Server-Rechner:** HTTP(S) im lokalen Netz (REST + Server-Sent Events), PWA im Browser.
- **Laptop ↔ Drohne (ab M5):** MAVLink 2 über WLAN/UART-Telemetrie (ArduPilot). Zuerst ausschließlich gegen SITL (Software-in-the-Loop).

---

## 4. Lösungsstrategie

| Ziel / Problem | Strategie |
|---|---|
| Drohnen-Agnostik | **„Bring your own video“**: Die Videodatei ist die universelle Schnittstelle. Adapter (Tello, ArduPilot) sind optional. |
| 6 GB VRAM | **Offline-Batch-Pipeline** statt Echtzeit-SLAM. Pro Stufe gibt es VRAM-Profile, GPU-Jobs laufen strikt nacheinander, große Gebäude werden in Raumabschnitte aufgeteilt. |
| Qualität der Begehung | **3D Gaussian Splatting** (gsplat, Apache-2.0) als primäre Darstellung, Mesh nur optional. |
| Robuste Kameraposen | **COLMAP** (BSD) als SfM-Kern mit sequenziellem Matching und Loop-Detection, **AprilTags** für Maßstab und Lot. |
| Gegenstandssuche mit wenig VRAM | Suche in **2D-Frames** (Open-Vocabulary-Detektion + CLIP-Embeddings), anschließend **3D-Lifting** über die bekannten Kameraposen. Keine sprachfähigen 3D-Felder (LERF/LangSplat), weil diese zu viel VRAM brauchen. |
| Bedienbarkeit | Lokale **Web-App** (FastAPI) mit **PWA-Viewer**: Das Smartphone dient als Fernbedienung und Bildschirm. |
| Nachvollziehbarkeit | **Pipes & Filters** mit Artefakt-Manifesten (Eingabe-Hashes, Parameter, Tool-Versionen). Das ermöglicht Caching und Reproduzierbarkeit. |
| Flugautonomie (riskant) | **Simulation first** (ArduPilot SITL + Gazebo). Bis M4 wird manuell geflogen, Autonomie folgt erst in M5. |
| Lizenz-Compliance | Allowlist und automatischer Lizenzcheck in der CI, SBOM nach **SPDX (ISO/IEC 5962)** bzw. CycloneDX, Modell-Lockfile mit Lizenzfeld. |

---

## 5. Bausteinsicht

### 5.1 Ebene 1 – Gesamtsystem

```mermaid
flowchart TB
  subgraph Laptop["drone-scan (Laptop)"]
    CAP[capture<br/>Erfassungsadapter] --> ING[ingest<br/>Frames & Qualität]
    ING --> SFM[sfm<br/>Posen, Maßstab, Merge]
    SFM --> REC[recon<br/>Splat / Mesh / Grundriss]
    ING --> SRCH[search<br/>Index & 3D-Lifting]
    SFM --> SRCH
    ING --> PRIV[privacy<br/>Schwärzung]
    PRIV --> REC
    REC --> EXP[export<br/>Viewer-Bundle, glTF, E57]
    SRV[server<br/>API, Jobs, Speicher] --- CAP & ING & SFM & REC & SRCH & EXP
    FLT[flight<br/>MAVLink, SITL, Missionen]
  end
  VIEW[viewer<br/>PWA im Browser] <--> SRV
  FLT -. ab M5 .- CAP
```

| Baustein | Verantwortung | Wichtigste Technologie (Lizenz) |
|---|---|---|
| `capture` | Video/Telemetrie entgegennehmen, Metadaten (Kamera, Zeit, Flug-ID) erfassen; Adapter `VideoFile`, `Tello` (optional), `ArduPilot` (M5) | ffmpeg/ffprobe (LGPL), djitellopy (MIT), pymavlink (LGPL-3.0) / MAVSDK (BSD-3) |
| `ingest` | Dekodieren, Schärfefilter (Laplace-Varianz), Duplikat- und Bewegungsfilter, Keyframe-Auswahl, Belichtungsprüfung, Qualitätsreport mit Handlungsempfehlungen | ffmpeg, NumPy (BSD-3-Clause), PyArrow (Apache-2.0) |
| `sfm` | Features, Matching (sequenziell + Loop), Mapping, AprilTag-Erkennung → metrischer Maßstab + Schwerkraftausrichtung, Zusammenführen mehrerer Flüge | COLMAP (BSD-3), pycolmap, AprilTag (BSD-2) |
| `recon.splat` | Gaussian-Splatting-Training mit VRAM-Profil (MCMC, Entzerrung mit COLMAP, Training im `worker`-Container, ein OOM-Wiederholungsversuch), Qualitätsmetriken (PSNR/SSIM auf Validierungsframes); Komprimierung (SPZ) in der eigenen CPU-Stufe `compress` (Paket `export`, KAN-42) | gsplat (Apache-2.0), Nerfstudio (Apache-2.0) optional |
| `recon.mesh` *(optional)* | Mesh aus Tiefen/TSDF oder OpenMVS als **separates Werkzeug** | Open3D (MIT), OpenMVS (AGPL-3.0, nur als CLI-Prozess) |
| `recon.floorplan` *(optional)* | Horizontalschnitt → 2D-Polygon, Flächen ±10 % | Shapely (BSD), Open3D |
| `search` | Pro Keyframe Detektionen + Embeddings → Vektorindex; Textanfrage → Kandidaten → Mehrfachsicht-Triangulation → 3D-Marker mit Konfidenz + Belegbildern | OWLv2 / Grounding DINO (Apache-2.0), OpenCLIP (MIT), FAISS (MIT), SAM 2 (Apache-2.0) optional |
| `privacy` | Gesichter, Bildschirme, Dokumente erkennen und unkenntlich machen (vor Training **oder** vor Export) | OpenCV-DNN, freie Detektoren (Lizenz je Modell prüfen) |
| `export` | Statisches Viewer-Bundle (offline teilbar), glTF 2.0 (+ `KHR_gaussian_splatting`), PLY, E57 | eigene Implementierung, pygltflib (MIT) |
| `server` | REST-API (OpenAPI 3.1), Job-Queue (GPU-Concurrency = 1), Fortschritt via SSE, Speicherverwaltung, Löschfunktion | FastAPI (MIT), SQLite, Pydantic (MIT) |
| `viewer` | Begehung (Splat-Rendering), Raumliste, Suche, Marker, Upload, Jobstatus; als PWA installierbar | TypeScript, Vite (MIT), three.js (MIT) + Spark bzw. PlayCanvas-Engine (MIT) |
| `flight` *(M5)* | Missionen (Raster-/Wandfolgeflug), Geofence, Failsafes, SITL-Welten, später Exploration | ArduPilot (GPL-3.0, unverändert genutzt), Gazebo (Apache-2.0), ROS 2 (Apache-2.0) |
| `common` | Datenmodell, Konfiguration (Profile), Logging, VRAM-Budget, CLI | Pydantic, Typer (MIT), structlog (MIT/Apache) |

> **Lizenzhinweis:** Alle Lizenzangaben werden bei Aufnahme einer Abhängigkeit im Lizenzregister (`licenses/allowlist.yaml`, `models.lock`) **erneut verifiziert** (User Story „Lizenz-Gate“). Bei Modellen gilt die Lizenz der **Gewichte**, nicht die des Codes.

### 5.2 Ebene 2 – Stufenvertrag (gilt für jede Pipeline-Stufe)

Jede Stufe ist ein **idempotenter CLI-Befehl** mit festem Vertrag:

```text
drone-scan <stufe> --scan <scan_dir> [--profile low_vram_6gb] [--force]
  liest:     definierte Eingabeartefakte
  schreibt:  <scan_dir>/<stufe>/...  +  <scan_dir>/<stufe>/manifest.json
  manifest:  {stage, version, inputs:{pfad: sha256}, params, tools:{name: version},
              started, finished, peak_vram_mb, status, warnings[], hints[], metrics{}}
  Exitcodes: 0 ok · 10 Eingabe fehlt · 20 Qualität unzureichend (mit hints) · 30 OOM · 1 sonstiger Fehler
```

Ist ein Manifest gültig (die Eingabe-Hashes und Parameter sind unverändert), wird die Stufe übersprungen (Cache).

Umsetzung (KAN-21): Basisklasse `dronescan.common.stage.Stage` und `run_stage()`.
- **Manifest:** Es wird immer atomar geschrieben, auch bei Fehlern, damit Status und `hints` für Server und UI vorliegen. Nur `status: ok` gilt als Cache. Der Cache-Schlüssel umfasst Stufenversion, Input-Hashes, Parameter (JSON-normalisiert) und Tool-Versionen. Eingaben müssen im Scan-Verzeichnis liegen; absolute Pfade werden aus Fehlertexten entfernt. Zusätzlich werden das Profil, `exit_code` und `error` festgehalten.
- **GPU-Stufen** (`uses_gpu = True`): `run_stage()` setzt vor dem Lauf das VRAM-Limit (`common.gpu.apply_vram_limit`). `peak_vram_mb` stammt aus `torch.cuda.max_memory_reserved` und enthält damit noch nicht den CUDA-Kontext; die Messung pro Prozess folgt mit KAN-41.
- **GPU-Lock** (KAN-80): Eine Stufe mit `uses_gpu = True`, die wirklich rechnet (nicht bei Cache-Treffer), nimmt vorher den Lock `common.gpu_lock` ihrer Grafikkarte (`flock` auf `gpu-<uuid>.lock`, KAN-92, ADR-0014). Die Karte ist `DRONESCAN_GPU_DEVICE` (nvidia-smi-Index); `nvidia-smi` löst sie in PCI-Bus-Reihenfolge und unabhängig von `CUDA_VISIBLE_DEVICES` zur GPU-UUID auf. Jobs auf verschiedenen Karten laufen parallel, auf derselben Karte nie. Ohne `nvidia-smi` (Rechner ohne NVIDIA-Tools, CI) gilt wie bisher ein Lock `gpu.lock` für den ganzen Rechner; fehlt `nvidia-smi` trotz NVIDIA-Treiber (`/dev/nvidiactl`) oder kennt es die Karte nicht, endet die Stufe mit `common.gpu_lock_unusable`. Ort: `$DRONESCAN_GPU_LOCK_DIR`, sonst `$XDG_STATE_HOME/drone-scan`, sonst `~/.local/state/drone-scan` (wird bei Bedarf angelegt; ohne nutzbares Verzeichnis Fehlermeldung statt stillem Ausweichen). Dadurch gilt ein Lock je Karte, unabhängig von Scan-Ort und Worktree. Container mounten dasselbe Host-Verzeichnis (`compose.yaml`, von `make setup` angelegt) und setzen `DRONESCAN_GPU_LOCK_DIR=/run/drone-scan-gpu` und `DRONESCAN_GPU_DEVICE=0`: Im Container ist die reservierte Karte Index 0, `nvidia-smi` meldet dort ihre echte UUID. `DRONESCAN_GPU__LOCK_FILE` übersteuert den Pfad für alle Karten (Tests). Der Lock liegt bis nach dem Schreiben des Manifests und wartet höchstens `gpu.lock_timeout_s` (Profil, 1800 s; `DRONESCAN_GPU__LOCK_TIMEOUT_S`), danach Exit 1 mit Abhilfe. Nach dem Warten werden Eingabe-Hashes und Cache neu geprüft: Hat die andere Stufe dasselbe Ergebnis erzeugt, wird übersprungen. Ein Timeout oder Strg+C beim Warten lässt ein vorhandenes Manifest unangetastet. Der Kernel gibt den Lock bei jedem Prozessende frei (auch SIGKILL), die Datei wird nie gelöscht. Der Deskriptor ist close-on-exec: COLMAP- oder `docker run`-Kindprozesse erben ihn nicht. Überlebt ein solches Kind einen gekillten Runner, ist der Lock frei, obwohl die GPU noch belegt ist; es muss dann von Hand beendet werden. Ausnahme: Die COLMAP-Container der Stufe `sfm` enden selbst, sobald der Runner weg ist (Überwachung über stdin). Nur auf einem Host (kein NFS).
- **`applies_vram_limit`** (Standard `True`, nur mit `uses_gpu`): setzt das PyTorch-VRAM-Limit und misst den Peak im eigenen Prozess. Stufen, die die GPU über Subprozess/Container nutzen (COLMAP), setzen `False`: sie nehmen den Lock, der Runner macht aber keine torch-Aufrufe. Ihren Peak melden sie selbst über `StageContext.record_peak_vram` (`peak_vram_mb`, inkl. CUDA-Kontext).
- **`metrics`** (KAN-36): Messwerte der Stufe im Manifest (nur Zahlen, keine Bildinhalte), auch bei Exit 20. Musste eine GPU-Stufe auf den GPU-Lock warten, steht die Wartezeit als `gpu_lock_wait_s` darin. Sie ist in `started`..`finished` enthalten und zählt nicht zum Cache-Schlüssel (KAN-27).
- **OOM** (`OutOfMemoryError`, „out of memory“, `MemoryError`) ergibt Exit 30 mit Abhilfe. Die automatische Wiederholung mit kleinerem Profil übernimmt die Job-Queue (KAN-52, `server.oom_retry_profile`).
- **CLI:** `register_stage(app, StageClass)` erzeugt `drone-scan <stufe> --scan --profile --force`.
- **Fehlercodes:** siehe `docs/fehlercodes.md`.

Umsetzung Import (KAN-28): `drone-scan scan create <name>` legt `workspace/<id>/scan.yaml` an (`--workspace` bzw. `DRONESCAN_WORKSPACE_DIR`). `drone-scan flight add <scan> <video>` prüft per ffprobe, kopiert nach `flights/<fNN>/video.<ext>` und trägt je Flug in `scan.yaml` ein: Flug-ID, kodierte Größe, Rotation (0/90/180/270), **Anzeigegröße nach Rotation** (`display_width/height`, maßgeblich für Frame-Extraktion), fps, Dauer, Codec, sha256. Importfehler enden mit Exit 10.

Umsetzung Frame-Extraktion (KAN-33): `drone-scan ingest --scan workspace/<id>` dekodiert je Flug mit ffmpeg (wendet die Rotation selbst an) `ingest.analysis_fps` kleine Graubilder pro Sekunde, misst die Schärfe (Varianz des Laplace-Operators) und wählt je Zeitfenster (`1/keyframes_per_s`) das schärfste Bild. Fenster unter `min_rel_sharpness` × Median des Videos entfallen, ebenso Bilder, die dem vorigen Keyframe gleichen (Kreuzkorrelation ≥ `max_similarity`). Nur die gewählten Bilder werden als JPEG geschrieben (lange Kante ≤ `max_image_edge_px`). Alle Werte stehen im Profil. Weniger als `min_keyframes` Bilder im ganzen Scan → Exit 20.

`frames.parquet` hat eine Zeile je analysiertem Bild: `index`, `timestamp_s`, `sharpness`, `window`, `similarity` (zum vorigen Keyframe, sonst leer), `selected`, `reason` (`keyframe`, `not_sharpest`, `blurry`, `duplicate`), `file` (relativ zum Flugordner). `ingest/manifest.json` ist das Stufenmanifest (§5.2) über alle Flüge, `ingest/<flight_id>/manifest.json` die Zusammenfassung je Flug (Größe, Schärfeverteilung, Schwelle, Anzahl je Grund).

Umsetzung schwierige Aufnahmen (KAN-99): Zur Ampel aus KAN-34 kommen zwei Kriterien, die vor der langen SfM-Stufe vorhersagen, ob sich die Aufnahme rekonstruieren lässt (nur numpy, CPU, gemessen auf den Analysebildern):
- **Textur:** Je Analysebild der Anteil der Rasterzellen (`texture_cell_px`) mit mindestens einer Ecke (kleinerer Eigenwert des Strukturtensors über 5×5 Pixel ≥ `texture_min_response`, Shi-Tomasi). Eine glatte Wand oder eine einzelne gerade Kante zählt nicht. Ein Bild unter `texture_min_ratio` ist texturarm; der Anteil texturarmer Bilder ergibt gelb/rot (`texture_warn_ratio`/`texture_bad_ratio`).
- **Drehung:** Phasenkorrelation (FFT) aufeinanderfolgender Analysebilder (lange Kante `motion_edge_px`) ergibt die Bildverschiebung, mit dem Sichtfeld entlang der langen Bildkante die Winkelgeschwindigkeit. Das Sichtfeld kommt aus der Intrinsik des Kameraprofils, sonst aus `default_fov_deg` (70°, Smartphone-Hauptkamera). Zu schnell ist ein Paar über `max_turn_deg_s` (30 °/s, PO/PM 06.12.2026) oder ohne klaren Korrelationsgipfel (`min_overlap_peak`, die Bilder haben keinen gemeinsamen Ausschnitt). Paare mit texturarmem Bild zählen nicht (dort entscheidet die Textur). Der Anteil zu schneller Paare ergibt gelb/rot (`fast_turn_warn_ratio`/`fast_turn_bad_ratio`).
- **Stellen im Video:** `quality.json` enthält je Flug `texture_passages` und `turn_passages` (Video-Zeit in Sekunden, näher als `passage_merge_gap_s` zusammengefasst), außerdem das verwendete Sichtfeld und das 90-%-Quantil der Drehgeschwindigkeit. Die Warnung nennt bis zu `max_listed_passages` Stellen als `m:ss–m:ss`, nie Bildinhalte. Bei mehreren Flügen mit gelber oder roter Textur bzw. Drehung kommt der Hinweis „Türdurchgänge doppelt fliegen“ dazu.
- **Trotzdem verarbeiten (PO-Entscheidung 06.12.2026):** Rot bricht weiterhin mit Exit 20 `ingest.quality_red` ab. `drone-scan ingest --accept-quality` macht daraus eine Warnung, `metrics.quality.accepted` ist dann `true`. Die Option gehört nicht zum Cache-Schlüssel: Ein angenommenes Ergebnis bleibt für spätere Läufe derselben Eingaben gültig. Server: `POST /api/jobs` mit `accept_quality: true` (im Job gespeichert) reicht die Option an `ingest` weiter. PWA: Nach `ingest.quality_red` bietet die Verarbeitungsseite neben „Neues Video hochladen“ und „Video ersetzen“ den Knopf „Trotzdem verarbeiten“ mit Rückfrage; die Ampel zeigt danach „Trotz roter Ampel auf Wunsch verarbeitet“.
- **Kalibrierung (06.12.2026, nur Zahlen):** texturarme Bilder `kurz.mp4` 0 %, privat-1 0 %, privat-2 17 %; zu schnelle Paare 0 %, 3 %, 14 %. Zusatzaufwand in ingest etwa 9 ms je Analysebild (privat-1: 4,5 s bei 86 s Video, ingest gesamt 15,6 s). privat-2 (scheitert in sfm) wird damit gelb, die anderen grün. Die Schwellen sind vorläufig und werden mit weiteren Referenzräumen nachgeschärft.

Umsetzung Kameraposen (KAN-36): `drone-scan sfm --scan workspace/<id>` läuft auf dem Host und startet je COLMAP-Befehl einen Container (`docker run`, Image `drone-scan/colmap:4.2.1`, ohne Netzwerk, als aufrufender Benutzer, `ingest/` nur lesend, GPU `DRONESCAN_GPU_DEVICE`, Standard 0). CPU-Schritte (Vocabulary Tree, Mapper) bekommen keine GPU.
- **Ablauf:** SIFT (GPU) → Matching (GPU) → Mapper (CPU). Alle Flüge werden gemeinsam rekonstruiert, mit einer Kamera je Flug; Bildnamen im Modell: `f01/frames/000001.jpg`. Wie mehrere Flüge zu einem Modell werden, steht unter *Mehrere Flüge* (KAN-38).
- **Matching:** bis `sfm.exhaustive_max_keyframes` (250) Keyframes werden alle Paare verglichen, darüber sequentiell mit Loop-Detection (PO-Entscheidung 25.11.2026). Den Vocabulary Tree baut `vocab_tree_builder` je Scan aus den eigenen SIFT-Merkmalen: kein Download, keine fremden Gewichte. Gelingt das nicht (z. B. zu wenige Merkmale, Zeitlimit `loop_vocab_timeout_s`), läuft das Matching mit Warnung ohne Loop-Detection.
- **Ergebnis:** `sfm/colmap/sparse/0` ist das größte Teilmodell im COLMAP-Textformat, `sfm/colmap/models/` enthält alle Teilmodelle (binär), `sfm/colmap/logs/` die COLMAP-Ausgaben. Im Manifest stehen unter `metrics` u. a. Registrierungsquote (Bilder im größten Teilmodell / Keyframes), mittlerer Reprojektionsfehler, Teilmodellgrößen, Anzahl je Flug und Laufzeiten.
- **Schwellen:** unter `min_registration_ratio` (80 %) Exit 20 mit Hinweisen und ohne `sparse/0`, damit keine Stufe auf einem Bruchstück aufbaut. Folgestufen prüfen zusätzlich, dass `sfm/manifest.json` den Status `ok` hat: Bei Exit 10 bleiben ältere Dateien liegen. Unter `target_registration_ratio` (90 %, Q-3) läuft die Pipeline mit Warnung weiter.
- **Diagnose (KAN-99):** Nach dem Matching liest die Stufe die COLMAP-Datenbank (`sqlite3`, nur lesend): Merkmale je Bild (Median), Bildpaare mit mindestens `min_link_matches` geprüften Übereinstimmungen und die Paare zwischen Bildern verschiedener Flüge. Flüge mit mindestens `min_link_pairs` solchen Paaren gelten als verbunden. Erreicht die größte verbundene Gruppe nicht `min_registration_ratio` der Keyframes, endet die Stufe **vor dem Mapper** mit Exit 20 `sfm.flights_disconnected` und nennt je getrennter Gruppe die Flüge und die Abhilfe (Türbereich doppelt aufnehmen oder AprilTag). Sonst läuft der Mapper, und eine Warnung nennt die fehlenden Flüge. `sfm.no_model` nennt die Zahl der Einzelbilder, Merkmale je Bild und passende Paare; Hinweise zur gemessenen Ursache stehen vor den allgemeinen: wenige Merkmale (unter `low_features_per_image`) → Textur/Licht, weniger passende Paare als für eine durchgehende Kette nötig → Überlappung. Bei einem Teilmodell nennen die Hinweise je Flug die nicht verorteten Stellen im Video (mindestens `min_gap_keyframes` aufeinanderfolgende Keyframes, Zeit aus `frames.parquet`). Unter `metrics` stehen `features_median`, `matched_pairs`, `flight_groups` und `unregistered_passages`.
- **Mehrere Flüge (KAN-38):** Sequentielles Matching vergleicht nur Nachbarn in Namensreihenfolge; zwei Flüge treffen sich dort nur, wo `f01` endet und `f02` beginnt. Beginnt ein Flug dort, wo ein anderer endete, oder überlappen Flüge mitten im Video, fehlen die Paare, und der Mapper zerlegt den Scan. Bei mehreren Flügen und sequentiellem Matching vergleicht die Stufe deshalb zusätzlich Bildpaare zwischen den Flügen (`sfm/merge.py`, `colmap matches_importer --match_type pairs`, GPU, dieselbe `max_num_matches`-Grenze wie der Matcher, also derselbe VRAM-Bedarf): die ersten und letzten `merge_edge_keyframes` Keyframes jedes Flugs (Akkuwechsel meist an einer Tür) gegen jedes `merge_stride`-te Keyframe der anderen Flüge, Rand gegen Rand vollständig. Das Budget `merge_max_pairs` (20 000, vorläufig) begrenzt Laufzeit und Host-RAM, nicht den VRAM (der hängt nur an `max_num_matches`): Darüber wird erst die Stichprobe dünner, dann der Rand kürzer; `0` schaltet es ab. Erschöpfendes Matching vergleicht ohnehin alle Paare. Der Mapper registriert dann alle Flüge nacheinander in ein Modell; mit AprilTags (KAN-37) kommen gemeinsame Tags als Verbindung dazu. Im Manifest: `merge_pairs`, `seconds.merge_matching`. Der Fortschritt teilt die Phase `match` im Verhältnis der Paare auf beide Matcher auf.
- **Brückenflug:** Bleibt ein Flug getrennt (vor dem Mapper `sfm.flights_disconnected`; nach dem Mapper liegt er überwiegend in einem anderen Teilmodell als dem größten), nennt ein Hinweis den Brückenflug mit der Stelle in beiden Videos, an der sich die Teile am nächsten kommen: das Bildpaar mit den meisten Übereinstimmungen zwischen ihnen (roh oder geprüft, auch unter `min_link_matches`), meist dieselbe Tür. Ohne jedes Paar gilt das Ende des vorigen Flugs und der Anfang des getrennten (bzw. sein Ende und der Anfang des nächsten). Nach dem Mapper werden dafür die weiteren Teilmodelle ab `min_gap_keyframes` Bildern als Text gelesen (nur Bildnamen). Erreicht das größte Modell trotzdem das Ziel, läuft die Stufe mit Warnung weiter. Im Manifest: `bridges` (`flights`, `times_s`, `matches`) und `model_flights` (Keyframes je Flug und Teilmodell). Bekannte Grenze: Die Restzeit-Schätzung (`server/eta.py`) zählt die zusätzlichen Paare noch nicht mit; frühere Läufe korrigieren das.
- **VRAM:** COLMAP unterliegt nicht der PyTorch-Grenze. Bildkante, Merkmale und Matcher-Kapazität stehen im Profil, der Peak des COLMAP-Prozesses wird mit `nvidia-smi` abgetastet (alle 0,25 s, also eine untere Schranke). COLMAP meldet fehlenden Grafikspeicher teils nur im Log (Code 0), der Adapter wertet deshalb das Log aus, wiederholt einmal mit `oom_retry_*` und endet sonst mit Exit 30. Die GPU-Sperre gilt auch während des Mappers (CPU); bei langen Scans kann das `gpu.lock_timeout_s` anderer Stufen überschreiten.
- **Cache:** Schlüssel ist der Image-Tag, nicht die Image-ID (ein gestopptes Docker darf kein Ergebnis entwerten). Änderungen am COLMAP-Dockerfile brauchen deshalb einen neuen Tag oder `--force`. Die Image-ID steht unter `metrics`.

Umsetzung Szenenkomprimierung (KAN-42): `drone-scan compress --scan workspace/<id>` ist eine reine CPU-Stufe (numpy). Eine eigene Stufe statt eines Schritts in `recon`: Geänderte Kompressionswerte erzwingen so kein neues Training. Eingabe ist `recon/splat/scene.ply`, sofern `recon/manifest.json` den Status `ok` hat (sonst Exit 10).
- **Pruning:** Zuerst entfallen Gaussians mit einer Opazität unter `compress.min_opacity`; sie wären nach der 8-Bit-Quantisierung kaum sichtbar (≈ 1 Stufe). Gaussians mit NaN/Inf werden ebenfalls verworfen. Bleiben mehr als `compress.max_gaussians` (1,5 M, Q-7), werden die wichtigsten behalten: Opazität × Fläche der beiden größten Achsen. Die Reihenfolge bleibt erhalten, die Ausgabe ist deterministisch. Bleibt kein Gaussian übrig → Exit 20.
- **Farben:** Der SH-Grad wird auf `compress.sh_degree` gesenkt (Standard 1: kleinere Datei, weniger Rechenlast auf dem Handy).
- **Format:** SPZ Version 2 (Niantic, MIT; eigener Writer, keine Abhängigkeit), gzip, deterministisch (mtime 0). Positionen 24-Bit-Festkomma mit 12 Nachkommabits (1/4096 m, ±2048 m), Opazität, Farbe, Skalen und Rotation (x, y, z mit w ≥ 0) je 8 Bit, SH-Grad 1 mit 5 Bit, höhere Grade mit 4 Bit. SPZ verwendet RUB (x rechts, y oben, z nach hinten). Der Writer dreht die COLMAP-Szene (RDF) deshalb um 180° um x: Positionen, Rotationen und die Vorzeichen der SH-Koeffizienten (`export.spz.to_rub`). Ob die Szene im Viewer richtig ausgerichtet ist, prüft KAN-43.
- **Ergebnis:** `compress/scene.spz`; unter `metrics` stehen Anzahl vorher/nachher (ungültig, transparent bzw. über der Obergrenze entfernt), SH-Grad vorher/nachher, Größe von PLY und SPZ sowie der Kompressionsfaktor.
- **Bildrate (Q-7, ≥ 30 fps):** gemessen mit dem Viewer, siehe „Umsetzung Viewer (KAN-43)“.

Umsetzung Viewer (KAN-43): `viewer/` ist eine TypeScript-App (Vite) mit three.js und dem Splat-Renderer Spark (`@sparkjsdev/spark`, MIT, World Labs). Spark lädt SPZ selbst, rechnet in einem Web Worker und braucht WebGL2. Das Bundle lädt nichts aus dem Netz: kein CDN, keine Web-Fonts (nur Systemschriften), keine Google-Dienste (Referenzgerät mit GrapheneOS/Vanadium ohne Play Services).
- **Szene laden:** `?scene=<url>&quality=<url>`; ohne Angabe sucht der Viewer neben der Seite `scan/compress/scene.spz` und `scan/ingest/manifest.json`. Fehlt die Szene, bietet er Dateiauswahl bzw. Drag & Drop an (`scene.spz`, optional `ingest/manifest.json`). Die Ladeanzeige zeigt Prozent und MB; ohne WebGL2 erscheint eine Meldung mit Abhilfe.
- **Orientierung:** SPZ ist RUB (y oben) wie three.js; Spark dreht beim Laden nicht, der Viewer auch nicht (E2E-Test: Boden der synthetischen Szene bei y = 0). Geprüft mit der Szene aus `kurz.mp4`: Die Kamerabahn aus `sfm` liegt bei etwa 60 % der Höhe zwischen Boden- und Deckenebene, also auf Augenhöhe; bei vertauschtem Oben/Unten läge sie bei etwa 40 %.
- **Sicherheit/Datenschutz:** Dev- und Preview-Server liefern vom Scan nur `compress/scene.spz` und `ingest/manifest.json` aus (keine Frames). `?scene`/`?quality` werden nur vom selben Ursprung geladen. `viewer/dist/THIRD-PARTY-LICENSES.md` enthält die Lizenztexte der gebündelten npm-Pakete. Spark bündelt zusätzlich ein Rust/WASM-Modul; dessen Crates sind laut `license-auditor` (KAN-43) alle permissiv, das Lizenz-Gate sieht sie aber nicht.
- **Orbit:** three.js `OrbitControls` (ein Finger/linke Maustaste drehen, zwei Finger/Mausrad zoomen und verschieben). WASD/Pfeile verschieben Kamera und Ziel waagrecht. `M` oder die Schaltfläche wechselt den Modus.
- **Begehung:** Umsehen mit einem Finger: Das Bild folgt dem Finger (KAN-101), nach links wischen dreht den Blick nach rechts, nach oben wischen senkt ihn; Maus ziehen am Desktop wie in Ego-Ansichten (Maus nach rechts = Blick nach rechts). Zwei Finger ziehen den Raum wie im Orbit, das Bild folgt also auch hier den Fingern (KAN-94): nach unten ziehen oder spreizen = vorwärts, nach oben ziehen oder zusammenführen = rückwärts, nach links ziehen = nach rechts gehen und umgekehrt; Desktop: WASD/Pfeile (Umschalt = schneller), Mausrad. Die Szene ist noch nicht metrisch (Maßstab über AprilTags: KAN-27). Alle Höhen sind deshalb relativ zur Raumhöhe. Echte Szenen enthalten Floater weit außerhalb des Raums (`kurz.mp4`: Splat-Höhen von −165 bis +165 Einheiten bei etwa 6,4 Einheiten Raumhöhe), Perzentile taugen dafür nicht. Boden und Decke sind deshalb die beiden stärksten waagrechten Ebenen, also Dichtespitzen im Höhenhistogramm innerhalb der Tukey-Grenzen (Quartile ± k × Interquartilsabstand, k = 1,5; liegt dort keine zweite Spitze, wird k bis zu dreimal verdoppelt, weil ein dominanter Boden den Interquartilsabstand stark verkleinert). Die untere Spitze ist der Boden. Eine zweite Spitze zählt nur hinter dem Tal der ersten, wenn sie mindestens 1,5-mal so dicht wie das Tal ist und mindestens 5 % der ersten erreicht; die Flanke der Bodenspitze wird so nicht als Decke erkannt. Für `kurz.mp4`: Boden −3,55, Decke 3,0 Einheiten, unabhängig von der Stichprobe. Die begehbare Fläche ist die x/z-Ausdehnung der Splats in Bodennähe (2–98 %) plus 10 % Rand. Die Augenhöhe liegt bei 64 % der Raumhöhe (1,6 m bei 2,5 m). Eine Höhenkarte (64 Zellen über die längere Seite, aus höchstens 300 000 Splat-Mittelpunkten) liefert den Boden je Zelle; der Betrachter wird nur auf Zellen mit eigenen Bodenpunkten abgesetzt. Bewegungen laufen in Teilschritten von höchstens einer halben Zelle, damit schnelle Schritte keine dünne Wand überspringen. Zellen, in denen mindestens 30 % der Punkte im Körperbereich (25–85 % der Raumhöhe über dem Boden) liegen, gelten als Wand oder Möbel und werden nicht betreten; der Betrachter gleitet daran entlang. Stufen über 15 % der Raumhöhe und das Verlassen der Szene sind gesperrt. Grob: Die Szene muss annähernd waagrecht liegen (Aufnahme aufrecht). Die Schwerkraftausrichtung folgt mit den AprilTags im `sfm`.
- **Startansicht und Touch (KAN-86):** Die Kamera startet im Raum auf Augenhöhe und blickt waagrecht über die Raummitte (`viewer/src/frame.ts`). Die Grundfläche bilden die Perzentile 5–95 % (x/z) der Splats zwischen Boden und Decke, ohne Höhenkarte die Perzentil-Box aller Splats statt Min/Max (Floater blähen sie sonst auf). Die Kamera steht auf der längeren Raumachse vor der Mitte, bei höchstens 70 % der halben Ausdehnung und höchstens 1,2 Raumhöhen. Liegt dieser Punkt in einer Wand, in Möbeln oder außerhalb der Bodenfläche, rückt sie zur Mitte. Die Orbit-Distanz ist auf 0,05–4 Raumhöhen begrenzt. Auf Touchscreens (`viewer/src/sensitivity.ts`) dreht ein Wisch über die Bildschirmbreite in beiden Modi um 105°, unabhängig vom Seitenverhältnis, ein Wisch über die Bildschirmhöhe neigt den Blick in der Begehung um höchstens 90°. OrbitControls rechnet sonst über die Bildschirmhöhe, hochkant ergab das etwa 160°, in der Begehung nur etwa 30°. Pinch und Verschieben im Orbit laufen mit Faktor 0,8. Zwei-Finger-Gehen bewegt 0,8 statt 1,5 Raumhöhen pro Bildschirmhöhe. Blick und Bewegung der Begehung werden exponentiell geglättet (Zeitkonstanten 0,05 s bzw. 0,15 s, unabhängig von der Bildrate) und laufen kurz nach. Maus und Tastatur bleiben wie in KAN-43. „Ansicht zurücksetzen“ in der Werkzeugleiste stellt die Startansicht im aktuellen Modus wieder her. Die Kamerabahn aus `sfm` wird dem Viewer noch nicht ausgeliefert und fließt daher nicht ein.
- **Qualitätsampel:** `metrics.quality` aus `ingest/manifest.json` (KAN-34) erscheint als Ampel oben links, bei Gelb/Rot aufgeklappt mit den Hinweisen, bei mehreren Flügen mit einer Ampel je Flug.
- **Befehle:** `make viewer-dev SCAN=workspace/<id>` (Dev-Server, nur localhost), `make viewer-build` (statisches Bundle `viewer/dist/`), `make viewer-serve SCAN=workspace/<id>` (Bundle im LAN auf Port 4173, für Messungen am Handy; nur auf ausdrücklichen Aufruf und nur mit Szenen aus `data/samples/kurz.mp4`, private Scans nie im LAN ausliefern), `make viewer-check` (tsc + Vitest, Teil von `make check`), `make viewer-e2e` (Playwright, Chromium mit Software-WebGL). `tools/pnpm.sh` nutzt ein lokales pnpm oder sonst das Image `node:22-bookworm-slim`; dieses und das Playwright-Image sind im Makefile per Digest festgelegt und werden nur gezogen, nie gepusht. Downloads (pnpm-Pakete, Chromium) gibt es nur in der Entwicklung.
- **Server (KAN-52):** Der Viewer lädt nur vom selben Ursprung. Die Qualitätsampel funktioniert mit `?quality=/api/scans/<id>/results/ingest` (das Manifest enthält `metrics.quality`). Die Szene lädt der Viewer mit `?scene=/api/scans/<id>/results/compress/files/scene.spz` (KAN-82, Medientyp `application/octet-stream`).
- **Quellcode-Hinweis (KAN-74, AGPL §13):** Das Menü „Über / Quellcode“ zeigt Lizenz, Version, Commit und einen Link zum Quellcode. Die Werte werden beim Build eingebrannt (`SOURCE_URL`, `SOURCE_COMMIT` überschreiben die Vorgaben); der Link wird nie abgerufen. `make viewer-build` liefert Source Maps (`*.js.map`) mit.
- **Bildrate messen (Q-7):** Laut PO (Kommentar KAN-43, verschärft in KAN-87) gilt Q-7 als erfüllt, wenn auf dem Pixel 8 Pro (Vanadium) normal und im Energiesparmodus sowie in Chrome-DevTools mit 4-facher CPU-Drosselung jeweils **fps ≥ 30 und min ≥ 24** erreicht werden, mit einer Szene aus `kurz.mp4` und einer typischen eigenen Szene. Gemessen wird reproduzierbar mit der **Messfahrt** (KAN-87): an die Viewer-URL `&bench=1` anhängen und 32 s nichts berühren. Nach 12 s Vorlauf (bis KAN-95: 6 s) fährt die Kamera eine feste, zeitgesteuerte Bahn ab, unabhängig von der Bildrate. Im Vorlauf dreht sie sich bereits langsam, damit die adaptive Auflösung eingeschwungen ist, bevor gemessen wird; der Vorlauf zählt nicht mit. Ablauf: 8 s Rundumblick an der Startposition, 4 s Blick hoch und runter, 8 s Kreis außerhalb des Raums mit der ganzen Szene im Bild. Danach steht das Ergebnis als Text auf der Seite: `fps` (Mittel), `min` (schlechtestes Fenster von mindestens 1 s), `p95` der Frame-Zeit, Splat-Zahl, Budget, Pixel-Ratio, `render=` und Version. Je Bedingung 3 Läufe, Median. Den Vorher-Wert liefert derselbe Lauf mit `&render=max`. Mit `?stats=1` oder dem Schalter „fps“ (KAN-86) gibt es zusätzlich die laufende Anzeige. Ausgangswert vor KAN-87 (PO, 05.12.2026, Pixel 8 Pro normal, 538.000 Gaussians, SH 1): fps 30, min 18. Dokumentiert werden nur Zahlen (fps, Ladezeit, Dateigröße), keine Bilder.
- **Render-Einstellungen (KAN-87, KAN-95, `viewer/src/render.ts`, `adaptive.ts`):** Standard ist `render=auto`. **Automatik nur bei Bedarf (KAN-95):** Der Viewer startet mit voller Qualität: alle Splats, Pixel-Ratio wie bei `render=max` (min(devicePixelRatio, 2)). Erst wenn die gemessene Bildrate das Ziel dauerhaft verfehlt, senkt er die Qualität. Dafür gibt es zwei Achsen: die Pixel-Ratio in Schritten ×0,85 bis 1 (eine Stufe ändert die Pixelzahl um den Faktor 0,72; ein letzter Schritt unter 5 % entfällt, also 2 → 1,7 → 1,45 → 1,23 → 1) und auf Touch-Geräten das Splat-Budget über Sparks Level of Detail (alle Splats → 1 M → 600.000 → 350.000 → 200.000; nur Budgets unter der Splat-Zahl der Szene; 200.000 seit dem KAN-95-Fix für schwere Modelle). Am Desktop passt die Automatik nur die Pixel-Ratio an (Entscheidung PM, 07.12.2026). **Engpass erkennen (Nachbesserung nach der PO-Abnahme vom 07.12.2026):** Welche Achse hilft, hängt von Gerät und Szene ab. Am Pixel 8 Pro senkte die erste Fassung die Pixel-Ratio von 2 auf 1, blieb aber bei etwa 20 fps; das Gerät war durch die Splats begrenzt, nicht durch die Pixel. Deshalb misst die Regel nach jedem Schritt nach unten den Gewinn: die Bildrate der Fenster, die das Absenken ausgelöst haben, gegen 2 s auf der neuen Stufe. Bis dahin entscheidet sie nichts anderes. Bringt ein Schritt weniger als das 1,10-Fache, nimmt sie ihn zurück, weil er Detail ohne Nutzen kostet, und versucht sofort die andere Achse. Die erste Achse lässt sie mindestens 30 s in Ruhe, bei jedem weiteren Urteil über diese Achse doppelt so lange. Danach endet das Urteil, wenn sich die Last ändert, also wenn die Bildrate über 3 s um mehr als 20 % vom ersten Messwert auf derselben Stufe abweicht (Gerät wird warm, Energiesparmodus). Die Regel misst dann neu, bevor sie entscheidet. Das Urteil endet auch, wenn die Regel senken muss und keine andere Achse mehr Spielraum hat. Bei gleichbleibender Last versucht sie eine wirkungslose Achse also nach 30 s, 60 s, 120 s … erneut, aber nie im Takt der Blickwechsel. Bleibt die Kamera stehen, bevor der Gewinn eines Schritts gemessen ist, nimmt die Regel den Schritt zurück. Begonnen wird mit der Pixel-Ratio. Hat eine Achse geholfen, nimmt die Regel bei großem Abstand zum Ziel mehrere Schritte auf einmal, so viele, wie der gemessene Gewinn je Schritt verlangt. Bei einem Gewinn unter ×1,2 sind es höchstens zwei, weil ein kleiner Gewinn teils Rauschen der Blickrichtung sein kann. Hilft keine Achse, bleibt die volle Qualität; so auch bei einem auf 30 Hz begrenzten Bildschirm, wo Senken nichts bringt. Angehoben wird in umgekehrter Reihenfolge der Absenkungen, erst wenn die Bildrate über max(45 fps, 30 × gemessener Gewinn des Schritts × 1,1) liegt. Scheitert ein Anheben während der Probe, geht die Regel auf derselben Achse zurück, ohne andere Achsen zu probieren. **Robustheit (Simulation):** Schwankt die Last eines Geräts mit Splat-Engpass um ±10 % mit der Blickrichtung, wird das Ziel in 20 von 20 Läufen gehalten; in 19 geht höchstens eine Pixel-Ratio-Stufe verloren. Bei ±20 % verfehlen 3 von 20 Läufen das Ziel innerhalb von 30 s. **Messregel:** Gemessen wird nur, solange sich die Kamera bewegt, in Fenstern von mindestens 0,5 s und 3 Frames. In jedem Fenster zählt das längste Frame als Ausreißer und nicht als Last, wenn es länger als das 4-Fache des Median-Frames dauert, höchstens eines pro Fenster. So lösen einzelne lange Frames (Sortieren, LoD-Wechsel, in der CI einmal 12 s Software-WebGL) nichts aus, wiederkehrende Hänger zählen dagegen als Last. Abgesenkt wird, wenn zwei Fenster nacheinander (1 s) unter 24 fps liegen oder das Mittel der letzten vier Fenster (2 s) unter 30 fps. Angehoben wird um einen Schritt, wenn sechs Fenster nacheinander (3 s) über der Anhebeschwelle liegen (siehe oben). Nach jedem Wechsel wird 0,5 s nicht gemessen, damit die neue Stufe einschwingt und der Hänger des Wechsels selbst nicht zählt. Ein Schritt mit Gewinnmessung dauert damit etwa 2,5 s. In der Simulation mit Gerätemodellen (Splat-Engpass, Pixel-Engpass, gemischt, je 17 bis 20 fps bei voller Qualität) ist das Ziel nach höchstens 12 s erreicht. Deshalb ist der **Vorlauf der Messfahrt seit dem KAN-95-Fix 12 s statt 6 s**; die Messung selbst bleibt 20 s. Nach einem Anheben ist die neue Stufe auf Probe, bis acht vollständig geprüfte Fenster ohne Absenken gemessen sind; Pausen beenden die Probe nicht. Fällt die Stufe während der Probe, ist sie 30 s gesperrt, bei Wiederholung doppelt so lange; so pendelt die Automatik nicht zwischen LoD an und aus. Steht die Kamera 0,5 s still, wird mit voller Pixel-Ratio gezeichnet; das Splat-Budget bleibt dabei, weil sein Umschalten selbst Zeit kostet. Kurze Pausen unter 0,5 s, etwa ein ruhender Finger, unterbrechen die Messung nicht. „Bewegt“ heißt: mehr als 0,01 % der Raumhöhe verschoben oder spürbar gedreht. Ohne diese Toleranz würde das Nachlaufen der Orbit-Steuerung noch sekundenlang als Bewegung zählen. Die Schwellen sind benannte Konstanten in `adaptive.ts`; `&target=<fps>` (0,1 bis 120; Tests mit Software-WebGL nutzen 0,1) setzt ein anderes Ziel, Minimum und Anhebeschwelle skalieren mit (×0,8 bzw. ×1,5). Ein unbekannter Wert bei `render=`, etwa der Tippfehler `render=1` aus der Abnahme, gilt als `auto`; der Messbericht zeigt ihn als „render=auto (unbekannter Wert „1“)“. **Splat-Budget technisch:** Auf Touch-Geräten baut Spark nach dem Laden einen LoD-Baum (`SplatMesh.createLodSplats`, Spark 2.4.0, MIT), schaltet ihn aber erst ab einer Budget-Stufe ein (`SplatMesh.enableLod`, `SparkRenderer.lodSplatCount`, beides pro Frame änderbar). Mit LoD wählt Spark die Splats blickabhängig aus: nah voll, fern gröber. Splats unter 2 Pixeln entfallen (`lodRenderScale`). Höhenkarte und Startansicht werden vorher aus allen Splats berechnet. Die Overlay-Anzeige (`?stats=1`) zeigt Stufe und Budget. Der Bericht der Messfahrt zeigt die Splat-Zahl und die Dateigröße der Szene (zum Vergleich von Modellen) und für die Messung (ohne Vorlauf) die Spanne der Stufen (Summe der Schritte beider Achsen), das kleinste Budget, die Pixel-Ratio und, falls zutreffend, „ohne Wirkung: Pixel-Ratio“ bzw. „Budget“. **URL-Schalter** für Messung und Vergleich: `&render=max` entspricht dem Stand vor KAN-87 (Pixel-Ratio fest min(devicePixelRatio, 2), kein LoD). `&budget=<n>` setzt ein festes Splat-Budget (10.000 bis 10 M, auch am Desktop; die Automatik passt dann nur die Pixel-Ratio an). `&dpr=<x>` legt die Pixel-Ratio fest (0,5 bis 3; die Automatik passt dann nur das Budget an). `?quality=` ist schon für den Qualitätsbericht vergeben, daher heißt der Schalter `render`. Messung am Entwicklungsrechner: nicht möglich (eingebauter Browser ohne WebGL2, Headless-Chromium als Snap hängt). In der CI läuft Software-WebGL, dort wird nur die Funktion geprüft. Die Abnahme-Messwerte trägt der PO bzw. die PM-Session hier ein. **Abnahme KAN-87 (PO, 06.12.2026, Pixel 8 Pro, Messfahrt):** `render=max` fps 50,9 / min 37, Automatik (damals sofort mit Budget) 49,6 / min 36, mit sichtbar etwas weniger Detail; daraus KAN-95. **Abnahme KAN-95, erster Versuch (PO, 07.12.2026, Pixel 8 Pro, neues Modell, Gerät warm):** `&bench=1`: fps 21,9 / min 9 / p95 208 ms, Pixel-Ratio 1,00–2,00, Budget alle, Stufe 0–4; nicht bestanden, Ursache siehe „Engpass erkennen“. **Vergleichsmessung PO (07.12.2026, Pixel 8 Pro, Modell der letzten Verarbeitung):** `render=max` fps 20,6 / min 10 / p95 225 ms; Automatik der ersten Fassung 23,2 / 15 / 192 ms (Budget nie gesenkt). Das Modell ist schwerer als das vom 06.12., keine Regression bei `render=max`. **Offen (Abnahme KAN-95):** Referenz `&bench=1&render=max` und `&bench=1` am Pixel 8 Pro mit demselben Modell, kühles Gerät: fps ≥ 30 und min ≥ 24; reicht `render=max` dafür schon, muss der Bericht „Stufe 0“ und „Budget alle“ zeigen.

Umsetzung Kameraprofile (KAN-29): Ein Kameraprofil ist eine YAML-Datei mit `name`, `description`, COLMAP-Kameramodell (`SIMPLE_PINHOLE`, `PINHOLE`, `SIMPLE_RADIAL`, `RADIAL`, `OPENCV`, `OPENCV_FISHEYE`), optional `intrinsics` (`width`, `height`, `params` in COLMAP-Reihenfolge und -Pixelkonvention, Mitte des ersten Pixels bei 0,5) und `source` (`manual`, `calibration`, `colmap`). Mitgeliefert wird nur `smartphone` (Hauptkamera, `SIMPLE_RADIAL`, ohne Zahlenwerte); Drohnenprofile folgen, sobald Geräte vorhanden sind (PO-Entscheidung 25.11.2026, keine Datenblattwerte).
- **Zuordnung:** `drone-scan flight add <scan> <video> --camera <name|pfad>` speichert eine **Kopie** des Profils beim Flug in `scan.yaml`; der Scan bleibt so reproduzierbar. `drone-scan camera list` zeigt die mitgelieferten Profile.
- **sfm:** Ohne Profil gilt `sfm.camera_model` aus dem Konfigurationsprofil, COLMAP schätzt die Intrinsik. Mit Profil bekommt COLMAP dessen Modell und, falls vorhanden, die auf die Keyframe-Größe skalierte Intrinsik als Startwert (`ImageReader.camera_params`); COLMAP verfeinert sie weiter. Flüge mit verschiedenen Einstellungen werden in getrennten `feature_extractor`-Aufrufen eingelesen, Matching und Mapper laufen gemeinsam. Passt das Seitenverhältnis des Profils nicht zu den Keyframes (anderer Videomodus), entfällt der Startwert mit Warnung. `scan.yaml` ist Eingabe der Stufe: Ein geändertes Profil entwertet den Cache.
- **Ergebnis:** Die geschätzte Intrinsik steht je Flug als Profil in `sfm/cameras/<flight_id>.yaml` (`source: colmap`, direkt mit `--camera` wiederverwendbar) und im Manifest unter `metrics.cameras`.
- **Kalibrierung (optional):** `drone-scan camera calibrate <video> --name … --cols … --rows … --square-mm … [--pattern charuco --marker-mm … --dictionary …] [--model OPENCV|OPENCV_FISHEYE|…]` sucht das Muster (Felder zählen, nicht innere Ecken) in `calibration.sample_fps` Bildern pro Sekunde (lange Kante ≤ `calibration.max_image_edge_px`) und kalibriert mit OpenCV. Weniger als `calibration.min_views` Ansichten oder Restfehler über `calibration.max_rms_error_px` → Exit 20 mit Hinweisen. OpenCV (`opencv-python-headless`, Apache-2.0) ist das optionale Extra `calibration` und nicht im Worker-Image.

Umsetzung Server und Job-Queue (KAN-52): `drone-scan serve [--workspace] [--host] [--port] [--profile]` startet FastAPI (uvicorn) für einen Workspace. Ohne `--lan` bindet er nur an localhost (`127.0.0.0/8`, `::1`, `localhost`, sonst Exit 2 `server.not_loopback`); Zugriff aus dem LAN siehe „LAN-Zugriff“ unten (KAN-54). FastAPI und uvicorn sind das optionale Extra `server` und nicht im Worker-Image. Werte stehen im Profilabschnitt `server` (`DRONESCAN_SERVER__*`).
- **API** (OpenAPI 3.1 unter `/api/openapi.json`): `GET /api/health`; `GET /api/about` (Quellcode-Hinweis nach AGPL §13: Lizenz, Quellcode-Link, Version, Commit; Link per `server.source_url` bzw. `DRONESCAN_SERVER__SOURCE_URL`, Commit per `DRONESCAN_SERVER__SOURCE_COMMIT`, sonst aus dem Checkout; gleicher Text in der OpenAPI-Beschreibung, nie abgerufen); Scans `GET/POST /api/scans`, `GET/PATCH/DELETE /api/scans/{id}` (siehe *Scan-Übersicht*); Flüge `GET/POST /api/scans/{id}/flights` und `DELETE /api/scans/{id}/flights/{flug}` (KAN-83: entfernt Video, `scan.yaml`-Eintrag und `ingest/<flug>`; die Manifeste von ingest, sfm, recon und compress werden verworfen, der nächste Job rechnet neu; 204, 404 `server.flight_not_found`, 409 `server.job_conflict` solange ein Job wartet oder läuft; wartet auf einen laufenden Upload über die Scan-Sperre; atomar: erst umbenennen nach `.deleted-*` im Scan-Ordner, dann löschen, Reste und nicht mehr gelistete Flug-Ordner räumt der Serverstart auf; UI: „Videos verwalten“ in der Scan-Übersicht, „Video ersetzen“ nach Exit 20) (Video als roher Request-Body mit `?filename=…[&camera=<name>]`, höchstens `server.max_upload_gb`, danach derselbe Import wie `flight add`, die Datei wird verschoben statt kopiert; nur Namen mitgelieferter Kameraprofile, keine Pfade; während ein Job des Scans wartet oder läuft 409 `server.job_conflict`; mit den Headern `Upload-Id` und `Content-Range: bytes a-b/gesamt` ist der Body ein Teil des Videos, siehe *Upload vom Smartphone*), `GET/DELETE /api/scans/{id}/uploads/{upload_id}` (Stand bzw. Verwerfen eines Teil-Uploads); Ergebnisse `GET /api/scans/{id}/results` (Manifest-Zusammenfassung je Stufe), `…/results/{stufe}` (Manifest), `…/results/{stufe}/files/{pfad}` (nur freigegebene Artefakte, z. B. `recon/splat/scene.ply`); Jobs `POST/GET /api/jobs` (POST für einen inzwischen gelöschten Scan: 404 `server.scan_not_found`), `GET /api/jobs/{id}`, `POST …/cancel`, `POST …/resume`, `GET …/events` (SSE). Fehler sind JSON `{code, cause, hints}` mit Codes aus `error_catalog.yaml`. Die Swagger-Seiten sind abgeschaltet (sie laden Skripte von einem CDN), ebenso die OpenTelemetry-Anbindung von FastAPI; Zugriffslogs gibt es nicht (Scan-IDs können Namen enthalten), Fehler werden nur mit ihrem Typ geloggt. Weil Webseiten im lokalen Browser localhost erreichen können, lehnt der Server Anfragen mit fremdem `Host` (DNS-Rebinding) und schreibende Anfragen mit fremdem `Origin` (Cross-Site) mit 403 `server.host_not_allowed` ab.
- **Job-Queue:** Jobs liegen in `<workspace>/jobs.sqlite3` (Tabellen `jobs`, `job_events`). Ein Job umfasst Stufen eines Scans in Pipeline-Reihenfolge (`ingest`, `sfm`, `recon`, `compress`), je Scan wartet oder läuft höchstens ein Job (sonst 409 `server.job_conflict`). Genau ein Worker-Thread arbeitet die Jobs nacheinander ab. Jede Stufe läuft als eigener Prozess `python -m dronescan <stufe> --scan … --profile …` in einer eigenen Prozessgruppe; Ausgaben gehen nach `<scan>/jobs/<job-id>.log`. Die GPU-Serialisierung bleibt der GPU-Lock (KAN-80) im Stufen-Runner, er gilt damit auch gegenüber CLI-Läufen neben dem Server.
- **LAN-Zugriff und installierbare PWA (KAN-54, ADR-0013):** Nur `drone-scan serve --lan [--host <LAN-IP>]` macht den Server im WLAN erreichbar. Er bindet an genau eine konkrete private Adresse (Standard: Adresse der Standardroute; `0.0.0.0`, `::`, öffentliche Adressen → Exit 2 `server.lan_address_invalid`) und zusätzlich an `127.0.0.1`, beides nur mit HTTPS (uvicorn, ohne Access-Log, `proxy_headers` aus). Ports und Firewall bleiben unverändert. Anleitung für das Handy: `docs/lan-handy.md`.
  - **Zertifikate:** `drone-scan lan cert [--host …] [--force]` bzw. der Start von `serve --lan` erzeugen mit `cryptography` eine lokale CA (EC P-256, `server.lan_ca_days`) mit kritischen *Name Constraints* (nur die LAN-Adressen plus `localhost`, `127.0.0.1`, `::1`) und ein Serverzertifikat (`server.lan_cert_days` ≤ 397, erneuert `server.lan_cert_renew_days` vor Ablauf). Ablage in `$DRONESCAN_LAN_DIR`, sonst `$XDG_STATE_HOME/drone-scan/lan` bzw. `~/.local/state/drone-scan/lan` (Ordner 0700, Dateien 0600). Eine Adresse außerhalb der CA → `server.lan_cert_mismatch`; eine neue CA gibt es nur mit `--force`.
  - **Kopplung:** Beim Start zeigt das Terminal einen QR-Code mit `https://<ip>:<port>/pair?t=<token>` (256 Bit, einmalig, `server.lan_pair_ttl_min`). Weitere Codes liefern `drone-scan lan pair` oder auf dem Server-Rechner (nur über Loopback) die Scan-Übersicht mit „Handy koppeln“ (`POST /api/lan/pairing`, sonst 403 `server.pairing_local_only`). `GET /pair` tauscht das Token gegen das Cookie `__Host-dronescan_session` (HttpOnly, Secure, SameSite=Strict, `server.lan_session_days`) und leitet mit 303 auf `/scans.html` weiter. Fehlversuche: 403 `server.pairing_invalid`, ab `server.lan_pair_failures_per_min` pro Minute und Gerät 429. Tokens und Sitzungen stehen nur als SHA-256 in `state.json` (Zugriff mit `flock`, von Server und CLI geteilt). `drone-scan lan unpair` widerruft alle Kopplungen, auch offene SSE-Streams enden. Token und Sitzung erscheinen in keinem Log.
  - **Durchsetzung:** Host/Origin-Schutz wie oben, erweitert um die gebundene LAN-Adresse (Schreibzugriffe nur mit Origin `https://<ip>:<port>` oder Loopback). Clients, die nicht von Loopback kommen, brauchen für alles unter `/api` eine gültige Sitzung, sonst 401 `server.not_paired`. Ohne Sitzung erreichbar sind nur `/pair`, `/ca.crt` (öffentliches CA-Zertifikat) und die statische PWA ohne Scandaten. Alle Antworten tragen `Referrer-Policy: no-referrer`.
  - **PWA:** Das Manifest hat `id`, `start_url` `./scans.html` und PNG-Icons (192/512). Der Service Worker `sw.js` (aus `viewer/src/sw.ts`) wird nur in einem sicheren Kontext registriert (HTTPS oder localhost). Er arbeitet network-first, nutzt den Cache als Rückfall für die App-Hülle und cacht nie `/api/`, Szenen, `/pair` oder `/ca.crt`. Es gibt kein CDN.
- **Scan-Übersicht (KAN-55):** Die Seite `scans.html` der PWA zeigt alle Scans, die neuesten zuerst. Zu jedem Scan stehen Name, Anlagedatum, Status, Flugzahl, Speicherbedarf und Notizen da. Bei Status `ready` gibt es den Link „Begehung öffnen“ auf das veröffentlichte Modell (`./?scene=/api/scans/<id>/model/<version>/scene.spz&quality=…/quality.json`, siehe *Veröffentlichtes Modell*).
  - **Status:** wird nicht gespeichert, sondern abgeleitet. Hat der neueste Job nicht mit Erfolg geendet, gilt sein Status (`queued`, `running`, `failed`, `cancelled`, `interrupted`). Sonst gilt `ready`, wenn das `compress`-Manifest `ok` meldet, `scene.spz` vorliegt und kein Flug später hinzukam. Sonst `uploaded` (Flüge vorhanden) bzw. `empty`.
  - **Veröffentlichtes Modell (KAN-91):** Die Begehung lädt nie direkt aus `compress/` oder `ingest/`, denn ein neuer Job schreibt dort neu (compress löscht `scene.spz` zu Beginn). Nach einem erfolgreichen Job kopiert der Worker-Thread `compress/scene.spz` und `ingest/manifest.json` (Qualitätsampel) nach `<scan>/model/<version>/` und meldet erst danach `succeeded`. Ablauf: Kopie in ein verstecktes Temp-Verzeichnis, fsync, `rename` als neue Version, dann `model/current.json` (Version, Stand = `finished` des compress-Manifests) per `os.replace` umschalten. Hat compress während der Kopie neu geschrieben, wird nicht umgeschaltet. Scheitert die Kopie, endet der Job mit `server.publish_failed` und der alte Stand bleibt aktuell. Versionsordner sind unveränderlich; die aktuelle und die vorige Version (laut `current.json`) bleiben erhalten (ein geöffneter Viewer lädt seine Version zu Ende), alle anderen Versionen und Temp-Reste werden beim nächsten Veröffentlichen gelöscht. Wird eine Version gerade gelöscht, antwortet der Datei-Endpunkt mit 404 statt 500. Ergebnisse ohne veröffentlichtes Modell (CLI-Lauf, Bestand vor KAN-91) veröffentlicht der Serverstart einmal (`publish_pending`); Anfragen kopieren nie und halten keine Sperre (Lessons Learned KAN-85). Bis dahin meldet ein solcher `ready`-Scan `model: null`, und die Seiten öffnen wie vor KAN-91 die Stufenergebnisse. Die `version` in den URLs muss genau der Form `v<Zeitstempel>Z-<8 Hex>` entsprechen, sonst 404. Die Modellversionen zählen im Speicherbedarf des Scans mit. API: `ScanSummary.model` (`{version, finished}` oder `null`), `GET /api/scans/{id}/model`, `GET /api/scans/{id}/model/{version}/{scene.spz|quality.json}` (sonst 404 `server.model_not_found`). Stufenvertrag und compress-Cache sind nicht betroffen. Wartet oder läuft ein Job, ist er fehlgeschlagen oder sind neuere Videos da, bieten Scan-Übersicht und Verarbeitungsseite „Letzten Stand öffnen“ mit „Stand vom <Datum>“ und dem Grund an; der Viewer zeigt denselben Hinweis (`?asof=<iso>&state=<status>`). „Flug entfernen“ verwirft auch `model/` (der Flug wurde vielleicht aus Datenschutzgründen entfernt), danach ist wie bisher nichts begehbar, bis der Scan neu verarbeitet ist. Die Szene wird kopiert, nicht verlinkt (ein Hardlink würde die Version verändern, sobald ein Schreiber `compress/scene.spz` an Ort und Stelle neu schreibt). Platzbedarf: bis zu drei Kopien der Szene je Scan (compress, aktuelle und vorige Version), sie zählen im Speicherbedarf des Scans mit. Eine Sperrdatei `model/.lock` serialisiert Veröffentlichungen desselben Scans (Worker-Thread und API). Ohne erfolgreich berechnetes Modell verhält sich alles wie zuvor.
  - **Vorschau (KAN-100, ADR-0015):** Die Verarbeitungsseite bietet „Volle Qualität“ (Standard) und „Vorschau (schnell)“. Die PWA kennt keine Profilnamen: `POST /api/jobs` mit `preview: true` startet den Job mit `server.preview_profile` des Serverprofils (`preview_6gb` bzw. `preview_8gb`; fehlt es: 422 `server.preview_unavailable`; `preview` zusammen mit `profile`: 422 `server.invalid_request`). Ob ein Profil eine Vorschau ist, sagt sein Wert `preview: true`; der Job trägt das als `preview`. Beim Veröffentlichen bekommt `current.json` `preview` aus dem Profil des recon-Laufs, aus dem die Szene stammt (unbekanntes Profil: keine Vorschau; ältere `current.json` ohne Feld: volle Qualität). Scan-Übersicht (Badge „Vorschau“), Verarbeitungsseite und Viewer (`?preview=1`, Hinweis „Vorschau: …“) kennzeichnen sie. Nach einer Vorschau bietet die Seite „Volle Qualität berechnen“ an. Weil sich die Profile nur in den Trainingsiterationen unterscheiden, kommen `ingest` und `sfm` dann aus dem Cache; nur `recon` und `compress` laufen neu, und bis zum Wechsel bleibt die Vorschau wie jeder alte Stand begehbar. Die Restzeit rechnet mit den Iterationen des Job-Profils und korrigiert nur mit früheren Läufen desselben Profils. Eine Vorschau ist nicht einfach ein halber 15k-Lauf: MCMC lässt die Gaussians nur bis 80 % der Iterationen wachsen, die Vorschau hört also früher auf zu wachsen. Ihre Iterationen sind im Mittel billiger, ihre Zeitkurve ist flacher. Deshalb überschreiben die Vorschau-Profile `server.eta.recon.per_iteration_s` und `curve`. `preview_6gb` ist an `make bench PROFILE=preview_6gb` kalibriert (kurz, RTX 2070 SUPER: recon 193 s, Golden-Daten `tests/golden/eta_trace_2070_preview.json`, größte Abweichung im Test 17 %). `preview_8gb` ist im Verhältnis von `default_8gb` zu `low_vram_6gb` skaliert und nicht gemessen. Ohne die Kalibrierung lag die Vorschau bei etwa 100 % Abweichung, weil die Startschätzung doppelt so lang war. Bekannte Grenze: Die Kalibrierung beruht auf einem kurzen Raum mit 30 Keyframes. In KAN-27 brauchte privat-1 (165 Keyframes) für 7 500 Iterationen 1,7-mal so lange Training wie kurz. Bei großen Räumen ist die Startschätzung der Vorschau also eher zu kurz, bis die Hochrechnung und frühere Vorschau-Läufe sie korrigieren.
  - **Speicherbedarf:** Summe aller Dateien im Scan-Ordner. Symlinks werden gezählt, aber nicht verfolgt.
  - **Speicher aufräumen (KAN-64):** Entfernt Zwischenstände, die nur eine spätere Stufe oder ein Neulauf aus dem Cache braucht: `ingest/<flug>/frames/` (größter Posten), `sfm/colmap/database.db`, `models/` und `best/`, `recon/work/` außer `logs/` sowie `recon/splat/scene.ply`. Es bleiben Videos, `scan.yaml`/`info.yaml`, alle Manifeste und Metriken, die Kameraposen (`sfm/colmap/sparse/0`, Messungen kommen aus SfM), `sfm/cameras/`, `compress/scene.spz`, alle veröffentlichten Modellversionen (`model/`) und die Logs. Der Scan bleibt `ready`, Begehung und Qualitätsbericht funktionieren weiter. Die unkomprimierte Szene `recon/splat/scene.ply` (bisher als Ergebnisdatei abrufbar) geht mit; Weboberfläche und CLI nennen das vor dem Löschen. **Cache:** Das Manifest jeder Stufe, die Dateien verliert, bekommt vorher `cleaned` (Zeitpunkt). Es beschreibt weiter das Ergebnis, ist aber nie mehr ein Cache-Treffer (Stufenvertrag): Der nächste Job rechnet ingest, sfm und recon neu, compress folgt über die neue PLY. Startet man eine Folgestufe allein, endet sie mit Exit 10 `common.input_cleaned`. Kommt nach dem Aufräumen ein Flug hinzu, rechnet ingest ohnehin alle Flüge neu. „Fortsetzen“ eines abgebrochenen oder fehlgeschlagenen Jobs beginnt wieder bei der ersten Stufe, wenn eine schon erledigte Stufe inzwischen aufgeräumt wurde (nicht Aufgeräumtes kommt aus dem Cache). Ein Job nur mit späteren Stufen endet dagegen mit Exit 10 `common.input_cleaned`. **Ablauf** wie beim Entfernen eines Flugs: unter Queue-Lock (409 `server.job_conflict`, solange ein Job wartet oder läuft) und Scan-Sperre nur Manifeste markieren und die Pfade nach `.deleted-*` im Scan-Ordner umbenennen; Messen und Löschen ohne Sperre (Lessons Learned KAN-85), Reste nach einem Absturz entfernt der Serverstart; scheitert das Umbenennen mittendrin, wird das schon Umbenannte sofort gelöscht. Ein Absturz zwischen Markieren und Umbenennen kostet nur einen Neulauf, nie einen falschen Cache-Treffer. Das Log nennt nur freigegebene Bytes und Stufen, keine Scan-IDs oder Pfade. **Bedienung:** `GET /api/scans/{id}/cleanup` (Probelauf) und `POST …/cleanup` antworten mit `{freed_bytes, areas: {ingest, sfm, recon}, size_bytes, dry_run}` (Fehler: 404 `server.scan_not_found`, 500 `server.cleanup_failed`). Die Scan-Übersicht zeigt unter „Speicher aufräumen“ zuerst die Zahlen des Probelaufs und die Folge („eine spätere Verarbeitung rechnet alle Stufen neu“), fragt nach und meldet danach „x GB freigegeben“ und den neuen Speicherbedarf. CLI: `drone-scan scan clean <scan> [--dry-run]` zeigt dasselbe je Bereich; läuft ein Server auf dem Workspace (`.server.lock` gehalten), bricht sie mit `cli.cleanup_server_running` ab, sonst hält sie diese Sperre während des Aufräumens (ein in dieser Zeit gestarteter Server bricht mit `server.workspace_locked` ab). Ein CLI-Stufenlauf parallel zu `scan clean` ist nicht gesperrt (Stufen halten keine Scan-Sperre). **Automatisch:** `server.cleanup_after_job` (Profil, Standard `false`, PM-Entscheidung 07.12.2026) räumt nach jedem erfolgreichen Job nach dem Veröffentlichen auf; ein Fehler dabei ergibt nur eine Warnung im Job. Standard aus, weil sonst z. B. „Volle Qualität berechnen“ nach einer Vorschau ingest und sfm nicht mehr aus dem Cache nehmen könnte.
  - **Umbenennen und Notizen:** `PATCH /api/scans/{id}` mit `{name?, notes?}` schreibt in `<scan>/info.yaml`, nicht in `scan.yaml`. `scan.yaml` ist Eingabe von ingest und sfm, eine Änderung würde deren Cache entwerten. Die ID (Ordnername) bleibt.
  - **Löschen:** `DELETE /api/scans/{id}` fragt die Seite vorher in einem Dialog ab. Wartet oder läuft ein Job des Scans, antwortet der Server mit 409 `server.job_conflict`. Sonst benennt er den Ordner unter dem Queue-Lock und der Scan-Sperre (`.scan.lock`; ein laufender Flugimport oder eine Umbenennung wird abgewartet, ein danach ankommender Import scheitert mit „gelöscht“) in `.deleted-<zufall>` um, löscht die Job-Historie (sonst erbte ein neuer Scan gleichen Namens sie) und entfernt danach den Ordner. Scheitert das Umbenennen (Rechte, Ordner in Benutzung), antwortet der Server mit 500 `server.scan_delete_failed`. Ist `info.yaml` unlesbar, bleibt der Scan mit seinem ursprünglichen Namen in der Liste (umbenennen oder löschen bleibt möglich).
  - **Vollständiges Löschen (KAN-63, US-048):** Alles eines Scans liegt in seinem Ordner (Videos, Einzelbilder, COLMAP-Daten, Trainingsdaten, Splats, veröffentlichte Modelle `model/`, Job-Logs `jobs/`, Teil-Uploads `.uploads/`); außerhalb liegt nur die Job-Historie in `jobs.db`. Die Zeilen werden mit `PRAGMA secure_delete` gelöscht und das WAL danach geleert (`wal_checkpoint(TRUNCATE)`), damit die Scan-ID (ein Slug des Namens) nicht in freien Seiten lesbar bleibt. Die Job-Historie wird vor dem Umbenennen gelöscht (nach einem Absturz ließe sie sich keinem Scan mehr zuordnen); scheitert danach das Umbenennen, bleibt der Scan ohne Historie stehen. Ist der Scan-Ordner ein Symlink (Daten auf einer anderen Platte), wird auch das Ziel gelöscht (PO-Entscheidung): Vor dem Umbenennen bekommt ein Ziel mit `scan.yaml` außerhalb des Workspace die Markierung `.deleting`, die zuletzt entfernt wird, so kann ein Serverstart eine abgebrochene Löschung zu Ende führen. Gelöscht werden nur markierte Ziele; zeigt der Link in den Workspace (auf einen anderen Scan) oder auf einen Ordner, der den Workspace enthält, und bei Resten des KAN-55-Codes wird nur der Link entfernt. Nach dem Löschen prüft der Server, dass nichts übrig ist. Antwort ist der Eintrag des **Löschprotokolls** `<workspace>/deletions.jsonl` (eine JSON-Zeile je Löschung, mit fsync): zufällige `deletion_id`, Zeitpunkt, Quelle (`api`, `cli`, `purge`), Anzahl Dateien und Bytes, gelöschte Jobs, `complete`. Scan-ID, Name, Notizen und Pfade stehen nie darin. Bleiben Dateien übrig, antwortet der Server mit 500 `server.scan_delete_incomplete` (Protokoll `complete: false`); der nächste Serverstart entfernt die Reste und schreibt eine Zeile mit Quelle `purge`. Lässt sich die Protokollzeile nicht schreiben (Speicher voll), ist der Scan trotzdem gelöscht: 500 `server.deletion_log_failed`; beide Antworten nennen die Löschprotokoll-ID. Die PWA fragt vor dem Löschen den Scan-Namen ab und zeigt danach die Protokoll-ID; während ein Job wartet oder läuft, ist „Löschen“ gesperrt. Kommandozeile: `drone-scan scan delete <scan-id> [--yes]` (nur Scans direkt im Workspace, sonst `cli.delete_outside_workspace`; nur ohne laufenden Server, `cli.delete_server_running`; ohne `--yes` mit Namensabfrage).
- **Upload vom Smartphone (KAN-30):** Die Seite `upload.html` der PWA lädt Videos in Teilen zu 8 MiB über denselben Endpunkt wie die CLI hoch (kein zweiter Upload-Weg). Die Upload-Id erzeugt der Browser und legt sie in `localStorage` ab (Schlüssel: Scan, Dateiname, Größe, Änderungszeit). Der Server hängt jeden Teil an `<scan>/.uploads/part-<id>/data` an und antwortet mit 202 und dem gespeicherten Offset; nach dem letzten Teil folgt derselbe Import wie beim Einzel-Upload (201 mit dem Flug inkl. Metadaten). Danach bleibt `.uploads/done-<id>.json` mit dem Flug liegen: Geht die letzte Antwort verloren, liefern der Status (`offset == total`, `flight`) und ein wiederholter letzter Teil denselben Flug, statt ihn ein zweites Mal anzulegen. Ein Teil muss am gespeicherten Offset beginnen, sonst 409 `server.upload_offset_mismatch` mit Header `Upload-Offset`. Bricht die Verbindung ab, bleiben die bis dahin empfangenen Bytes erhalten; die Seite wiederholt automatisch mit Backoff, fragt den Offset ab und setzt dort fort, auch nach Neuladen und erneuter Wahl derselben Datei. Hängende Verbindungen (KAN-85): Jede Anfrage liest ihren Body ohne Lock in eine eigene Staging-Datei (`part-<id>/in-*`) und hängt danach unter einem kurzen Lock nur die Bytes ab dem gespeicherten Offset an. Ein Retry über eine zweite Route wartet so nicht auf eine stehende Verbindung. Kommen länger als `server.upload_idle_timeout_s` (Profil, 30 s) keine Daten, gilt die Anfrage als abgebrochen: Der empfangene Präfix bleibt erhalten, Antwort 408 `server.upload_stalled` mit `Upload-Offset`. Die Seite sendet per XMLHttpRequest (Fortschritt innerhalb eines Teils) und bricht eine Anfrage ohne Fortschritt nach 15 s ab, um sie zu wiederholen. Upload während einer Verarbeitung (KAN-90): Uploads in andere Scans laufen normal. Wartet oder läuft ein Job desselben Scans, prüft der Server das vollständige Video sofort (ungültig: 422) und markiert den Upload als ausstehend (`part-<id>/pending`, Antwort 202 mit `pending: true`). Der Job sieht so eine stabile Flugliste. Der Worker-Thread der Job-Queue übernimmt ausstehende Uploads, sobald kein Job des Scans mehr aktiv ist: direkt nach dem Ende des Jobs (ok, Fehler oder Abbruch), vor dem nächsten Job und beim Serverstart. Die Übernahme läuft per `add_flight` unter der Scan-Sperre; ein Fehler landet in `failed-<id>.json` und wird vom Status-Endpunkt mit Code, Ursache und Abhilfe gemeldet. Solange ein Flug übernommen wird, warten Jobstart, Fortsetzen, Löschen des Scans und Entfernen eines Flugs. Das Löschen eines Scans verwirft seine ausstehenden Uploads. Die Upload-Seite fragt alle 5 s den Status ab und bietet danach „Erneut verarbeiten“ an. Vor dem ersten Byte prüft der Server die Gesamtgröße gegen `server.max_upload_gb` (413) und den freien Speicher (507 `server.upload_disk_full`; je Upload, mehrere gleichzeitige Uploads können den Platz zusammen überbuchen und enden dann mit 500 `server.upload_failed`, fortsetzbar). Teil-Uploads und Abschlussmarker, die länger als `server.upload_stale_h` (Profil, 72 h) unberührt sind, löscht der Server nur beim Start (nach dem Workspace-Lock, wie die Bereinigung verwaister Stufenprozesse). Der Server liefert die gebaute PWA (`viewer/dist`, `make viewer-build`) unter `/` aus (KAN-54). Für die Entwicklung leitet `make viewer-dev API=http://127.0.0.1:8765` `/api` des Vite-Servers an die API weiter, nur bei Bindung an Loopback (Vite bricht sonst ab, `tools/pnpm.sh` ebenso).
- **Abbruch und Wiederaufnahme:** Ein wartender Job endet sofort als `cancelled`. Eine laufende Stufe erhält SIGINT (Manifest wird geschrieben, GPU-Lock freigegeben, COLMAP-/Worker-Container enden über ihren Watchdog), nach `server.cancel_grace_s` SIGKILL an die Prozessgruppe. `resume` setzt Jobs mit Status `failed`, `cancelled` oder `interrupted` wieder auf `queued`; sie setzen an der ersten nicht abgeschlossenen Stufe fort (mit denselben Optionen, auch `--force`). Läuft beim Serverstart noch ein Job (Absturz) oder wird der Server während eines Jobs beendet, wird er `interrupted` (`server.job_interrupted`). Endet eine Stufe ohne Manifest, scheitert der Job mit `server.stage_crashed`. Bei Strg+C schließt `serve` offene SSE-Verbindungen nach `server.shutdown_grace_s` und unterbricht dann den laufenden Job. Wird der Server-Prozess dagegen hart beendet (SIGKILL, Absturz), läuft die Stufe in ihrer eigenen Prozessgruppe weiter; GPU-Stufen schützt der GPU-Lock vor einem zweiten Lauf. Dafür speichert der Job Prozessgruppe und Startzeit der laufenden Stufe (KAN-82). Beim nächsten Start beendet der Server diese Gruppe (SIGINT, nach `server.cancel_grace_s` SIGKILL), aber nur wenn sie sich über `/proc` eindeutig als Stufenprozess ausweist (Gruppenführer, gleiche Startzeit, `dronescan` in der Kommandozeile); ein nicht prüfbarer Prozess wird nie beendet (hat der Gruppenführer sich schon beendet, bleiben seine Kindprozesse unberührt). Eine Sperrdatei `<workspace>/.server.lock` verhindert zwei Server auf einem Workspace (`server.workspace_locked`). Der Job wird `interrupted` (mit Warnung, falls ein Prozess beendet wurde). Die Job-Tabelle hat eine indizierte Spalte `status` (ältere Datenbanken werden beim Öffnen ergänzt).
- **OOM:** Exit 30 wiederholt die Stufe einmal mit `server.oom_retry_profile` des Job-Profils (`default_8gb` → `low_vram_6gb`, Warnung im Job); die weiteren Stufen nutzen dann ebenfalls dieses Profil. `low_vram_6gb` hat kein kleineres Profil, dort endet der Job mit Exit 30.
- **Fortschritt (SSE):** `GET /api/jobs/{id}/events` sendet `job`- und `stage`-Ereignisse mit fortlaufender `id` (Reconnect über `Last-Event-ID`): Status, Stufe, Stufenstatus (`running`, `ok`, `skipped`, Manifest-Status), Prozent (abgeschlossene / alle Stufen des Jobs), Warnungen, Hinweise, Fehlercode. Der Stream endet nach dem Ereignis des Endstatus. Jedes Ereignis trägt seinen Zeitpunkt `at` (UTC). Den Fortschritt innerhalb einer Stufe senden weitere `running`-Ereignisse mit `stage_percent` und neuer Restzeit (KAN-93, siehe Restzeit).
- **Restzeit (KAN-53, KAN-93):** Beim Start jeder Stufe schätzt die Queue die Restzeit des Jobs und sendet sie als `remaining_s` (Stand `at`) mit dem `stage`-Ereignis `running`, zusammen mit dem Start der Stufe (`stage_started`). Die Startschätzung je Stufe kommt aus `server.eta` des Job-Profils (`StageEta`) und rechnet mit dem, was die Laufzeit treibt: `fixed_s + per_video_s × Videosekunden + per_keyframe_s × Keyframes + per_pair_s × Bildpaare + per_iteration_s × Iterationen`. Die Keyframes kommen aus dem ingest-Manifest (vorher: Videosekunden × `ingest.keyframes_per_s`), die Bildpaare aus dem Matcher (erschöpfend K(K−1)/2, sonst K × `sfm.sequential_overlap`), die Iterationen aus `splat.max_iterations`. Die Werte gelten für die GTX 1060; `server.eta_gpu` skaliert die GPU-Stufen je GPU-Modell (RTX 2070 SUPER: recon aus `make bench` gemessen, sonst vorläufig). Die GPU ermittelt der Server einmal per `nvidia-smi` (nur der Modellname). Korrigiert wird mit dem Median aus gemessener zu geschätzter Laufzeit früherer erfolgreicher Läufe desselben Profils, bei `sfm` und `recon` nur von Läufen auf derselben GPU (`metrics.gpu` im Manifest); die Wartezeit auf die GPU-Sperre zählt nicht. Musste eine GPU-Stufe auf die Sperre warten, legt der Stage-Runner danach `progress/started` an; die Queue zählt Laufzeit und „läuft seit“ ab dessen Änderungszeit. **Fortschritt:** Lange Stufen schreiben `<scan>/<stufe>/progress/progress.json` (`dronescan.common.progress`: nur Phase, `done`, `total`, atomar ersetzt). recon: der Trainer im Worker-Container alle `splat.progress_every` Iterationen (Phase `train`, Ordner als `/progress` gemountet). sfm: der COLMAP-Adapter liest das Log mit und zählt in den Phasen `extract` (Bilder), `match` (Blöcke bzw. Bilder) und `map` (registrierte Keyframes über alle Teilmodelle); Format von COLMAP 4.2.1, unbekannte Zeilen werden ignoriert. Während die Stufe läuft, liest die Queue die Datei alle `server.progress_poll_s` ohne Queue-Sperre. Den Anteil der Stufe gewichten `phases`; ab `eta_min_fraction` wird die Laufzeit als bisherige Dauer / Zeitanteil hochgerechnet (`curve`, weil das Training mit wachsender Gaussian-Zahl langsamer wird, Spike 01 § 6.2) und bis `eta_blend_until` mit der Startschätzung gemischt. Ein neues `running`-Ereignis mit `remaining_s` und `stage_percent` geht höchstens alle `progress_event_s` (60 s) raus, sofort bei mehr als `progress_event_change` (10 %) Abweichung vom Countdown oder beim Wechsel zu „unbekannt“. Läuft eine Stufe ohne Fortschritt länger als geschätzt, ist `remaining_s` leer. Stufen ohne Startwert zählen nicht mit. Die Seite zählt lokal herunter und gleicht die Handy-Uhr über den `Date`-Header ab. Ist der Countdown abgelaufen oder die Restzeit unbekannt, zeigt sie „Restzeit unbekannt · <Schritt> läuft seit N min“, nie „gleich fertig“. **Genauigkeit:** `make bench` zeichnet den Fortschritt jeder Stufe auf (`eta_trace` in `bench.json`, nur Zahlen) und spielt ihn durch die Schätzung nach (ohne frühere Läufe). Ab 25 % der Laufzeit soll die angezeigte Restzeit höchstens ±25 % neben der tatsächlichen liegen, mindestens aber ±1 min, weil die Seite nur ganze Minuten zeigt (Auslegung von PO/PM bestätigt, KAN-93); der Bericht zeigt die größte Abweichung. Die Aufzeichnung von `kurz.mp4` auf der GTX 1060 liegt als `tests/golden/eta_trace_1060.json` im Repo (das Feld `eta_trace` des Raums `kurz` aus `bench.json`) und wird im CPU-Test nachgespielt. **Bekannte Grenze:** Die Phasengewichte von `sfm` (`extract`/`match`/`map`) stammen aus einem Lauf mit erschöpfendem Matching (164 Keyframes). Bei sequentiellem Matching (mehr als `sfm.exhaustive_max_keyframes`) verschiebt sich das Verhältnis von Matching zu Mapper, die Hochrechnung in `sfm` wird ungenauer, bis frühere Läufe sie korrigieren (Folge-Story: Gewichte je Scan aus `per_pair_s` und `per_keyframe_s` ableiten).
- **Ein-Klick-Verarbeitung (KAN-53):** Die Seite `process.html?scan=<id>` der PWA startet mit „Verarbeiten“ einen Job über alle Stufen (`POST /api/jobs`) und folgt ihm per SSE. Sie zeigt Schrittliste, Prozent, Restzeit, Warnungen (z. B. die OOM-Wiederholung) und nach `ingest` die Qualitätsampel (KAN-34). Läuft schon ein Job des Scans, hängt sie sich an ihn an. Am Ende steht „Begehung öffnen“. Bei einem Fehler zeigt sie Ursache und Hinweise des Jobs (aus `error_catalog.yaml`) und den nächsten Schritt: bei Exit 20 (Qualität) oder 10 (Eingabe fehlt) den Link zum Upload eines neuen Videos, nach `ingest.quality_red` zusätzlich „Trotzdem verarbeiten“ (KAN-99), bei Exit 30 (nach der automatischen Wiederholung) und anderen Fehlern „Erneut versuchen“ (`resume`), bei Abbruch oder Unterbrechung „Fortsetzen“. Ein fortgesetzter Job spielt seine früheren Ereignisse erneut ab; die Seite beendet die Verfolgung deshalb erst, wenn `GET /api/jobs/{id}` einen Endstatus meldet. Einstiege: Upload-Seite (sobald der Scan Flüge hat) und Scan-Übersicht („Verarbeiten“ bzw. „Fortschritt ansehen“). Die Suchindex-Stufe (EP-07) kommt über `PIPELINE` in `server/queue.py` hinzu, die Seite übernimmt die Stufen aus dem Job.

### 5.3 Datenmodell / Artefakt-Layout

```text
workspace/<scan_id>/                 # ein Gebäude/Objekt, eine Erfassungskampagne
  scan.yaml                          # Name bei Anlage, Datum, Flüge mit Kamera (Stufeneingabe)
  info.yaml                          # geänderter Name, Notizen (KAN-55; keine Stufeneingabe)
  flights/<flight_id>/video.mp4      # ein Akku = ein Flug
  flights/<flight_id>/telemetry.csv  # optional
  ingest/manifest.json               # Stufenmanifest
  ingest/<flight_id>/frames/*.jpg, frames.parquet, manifest.json, quality.json
  sfm/colmap/{database.db, sparse/0, models/*, logs/}, sfm/cameras/<flight_id>.yaml, sfm/aligned/{transform.json, scale_report.json}
  recon/manifest.json (CLI-Stufe `recon` = recon.splat, KAN-41), recon/splat/{scene.ply, metrics.json}, recon/work/{logs/, undistorted/sparse/}
  compress/{manifest.json, scene.spz}  # SPZ v2 für Smartphones, ≤ 1,5 M Gaussians (KAN-42)
  model/current.json, model/<version>/{scene.spz, quality.json}  # veröffentlichte Begehung (KAN-91, Server)
  recon/mesh/scene.glb, recon/floorplan/plan.svg
  search/{detections.parquet, embeddings.faiss, objects.json}
  export/viewer_bundle/, export/scene.gltf, export/pointcloud.e57
  reports/summary.json
```

Domänenobjekte: `Scan` 1–n `Flight` 1–n `Frame` · `Scan` 1–1 `Reconstruction` · `Scan` 1–n `Room` · `Scan` 1–n `ObjectHit (label, xyz, confidence, evidence_frames[])` · `Scan` 1–n `Annotation`.

---

## 6. Laufzeitsicht

### 6.1 Szenario „Neuer Scan aus Video“ (MVP)

```mermaid
sequenceDiagram
  actor U as Nutzer (Android)
  participant V as Viewer/PWA
  participant S as Server
  participant Q as Job-Queue (GPU=1)
  U->>V: Video(s) hochladen, Scan benennen
  V->>S: POST /scans, POST /scans/{id}/flights
  U->>V: „Verarbeiten“ (process.html, KAN-53)
  V->>S: POST /jobs
  S->>Q: Pipeline-Job (ingest→sfm→recon→compress, später search-index)
  loop pro Stufe
    Q->>Q: Stufe ausführen, Manifest schreiben
    Q-->>V: SSE: Fortschritt, Restzeit, Warnungen, Hinweise
  end
  alt Qualität unzureichend (Exit 20)
    Q-->>V: Konkrete Hinweise („langsamer fliegen“, „Licht an“, „AprilTag platzieren“)
  else OOM (Exit 30)
    Q->>Q: Wiederholung mit kleinerem Profil (max. 1×)
  end
  Q-->>V: fertig → Begehung öffnen
```

### 6.2 Szenario „Wo ist mein Schlüssel?“

1. Der Nutzer gibt „Schlüsselbund“ ein (optional mit Raumfilter).
2. `search` bildet Text-Embeddings und ermittelt die Top-k-Frames per FAISS. Auf diesen Kandidaten läuft die Open-Vocabulary-Detektion (Box + Score).
3. Für Detektionen in ≥ 2 Frames wird **trianguliert** (Strahlenschnitt über die COLMAP-Posen). Ein Einzeltreffer wird über die Tiefe aus dem Splat-Rendering positioniert.
4. Ergebnis: Liste mit 3D-Markern (Raum, Konfidenz, 2–4 Belegbilder). Der Viewer fliegt zum Marker.
5. Ziel: Antwort in < 3 s nach der Indexierung.

### 6.3 Szenario „Mehrere Akkuflüge zusammenführen“

Alle Flüge werden in einem Lauf registriert (KAN-38). Zusätzliche Bildpaare zwischen den Flügen (Anfang und Ende jedes Flugs gegen die anderen) finden überlappende Bereiche wie Türdurchgänge; später verbinden auch gemeinsame AprilTags die Flüge (KAN-37). Bleibt ein Flug getrennt, nennt die Stufe einen „Brückenflug“ mit der Stelle in beiden Videos, an der sich die Teile am nächsten kommen. Der Pilot nimmt ihn auf, fügt ihn als weiteren Flug hinzu und verarbeitet neu.

### 6.4 Szenario „Assistierter Flug“ (M5)

Grundriss-Skizze bzw. Geofence → Missionsplanung (Bahnen mit 60–80 % Bildüberlappung, ≤ 0,5 m/s) → **SITL-Validierung** → Freigabe durch den Menschen → Flug mit optischem Fluss und Abstandssensor → automatische Rückkehr bei schwachem Akku oder Verbindungsverlust.

---

## 7. Verteilungssicht

```mermaid
flowchart LR
  subgraph Drone["Drohne"]
    CAM[Kamera / Action-Cam]
    FC[Flight Controller<br/>ArduPilot ab M5]
    CC[Companion<br/>z. B. Pi Zero 2 W, optional]
  end
  subgraph Laptop["Laptop · Ubuntu · RTX 2060 6 GB"]
    DC[docker compose]
    DC --> API[server: FastAPI]
    DC --> WRK[worker: Pipeline CPU/GPU]
    DC --> CLM[colmap-Container]
    DC --> SITL[sitl: ArduPilot + Gazebo, M5]
    FS[(workspace/ auf SSD)]
  end
  subgraph Phone["Android"]
    PWA[Viewer/PWA im Browser]
    QGC[QGroundControl, M5]
  end
  CAM -- SD/USB --> FS
  PWA <-- LAN HTTPS (serve --lan, gekoppelt) --> API
  QGC <-- MAVLink --> FC
  CC <-- MAVLink/UART --> FC
```

- Container: `server`, `worker` (CUDA, PyTorch, gsplat), `colmap` (offizielles Image bzw. eigener Build), `sitl` (M5). Das NVIDIA Container Toolkit wird vorausgesetzt.
- Speicherbedarf: ca. 2–8 GB pro Scan (Frames + Modelle). „Speicher aufräumen“ (KAN-64) löscht Zwischenstände; Videos, Ergebnisse und Begehung bleiben.
- Netzwerk: nur LAN und nur mit `serve --lan`: HTTPS über eine eigene, namensbeschränkte lokale CA, Zugriff nur für gekoppelte Geräte (ADR-0013, `docs/lan-handy.md`).

---

## 8. Querschnittliche Konzepte

### 8.1 VRAM-Budget
- Profile legen fest: max. Bildkante für SfM bzw. Training, Anzahl Iterationen, Obergrenze für Gaussians, Batchgrößen der Detektoren, fp16. Mitgeliefert werden:

  | Profil | Zweck | `vram_limit_gb` | `splat.max_iterations` | `splat.max_gaussians` |
  |---|---|---|---|---|
  | `low_vram_6gb` | Standard, Zielhardware RTX 2060 (6 GiB) | 5,0 | 15 000 | 1,5 M |
  | `preview_6gb` | „Vorschau (schnell)“ (KAN-100, ADR-0015): erbt alles von `low_vram_6gb` | 5,0 | 7 500 | 1,5 M |
  | `default_8gb` | Karten mit 8 GiB | 6,5 | 30 000 | 2,5 M |
  | `preview_8gb` | „Vorschau (schnell)“ auf 8-GiB-Karten: erbt alles von `default_8gb` (nicht gemessen) | 6,5 | 15 000 | 2,5 M |

  Die Iterationszahlen begründet ADR-0015 (Standard 15 000; Vorschau 7 500: etwa −1,5 dB PSNR bei 29–41 % der Trainingszeit, gemessen in KAN-27). Ein Profil kann mit `extends: <profil>` alle Werte eines anderen übernehmen und nur einzelne überschreiben (verschachtelte Abschnitte werden zusammengeführt, Listen und Einzelwerte ersetzt; Zyklen und fehlende Basis: `ProfileError`). So bleiben VRAM-, ingest- und sfm-Werte jeder Vorschau garantiert die ihres vollen Profils (`server.preview_profile`: `low_vram_6gb` → `preview_6gb`, `default_8gb` → `preview_8gb`); ein Test vergleicht die Cache-Schlüssel von ingest und sfm. `preview` kommt nur aus dem Profil, nie aus der Umgebung.
- Harte Grenze in Tests: `torch.cuda.set_per_process_memory_fraction`. Dadurch wird der Zielrechner auch auf stärkeren Entwicklungsrechnern simuliert.
- Umsetzung (KAN-20):
  - **Profile:** liegen als YAML in `src/dronescan/common/profiles/`. `common.config.load_settings()` lädt sie mit dieser Priorität: Umgebungsvariable `DRONESCAN_*` > Profil. Verschachtelte Werte werden mit `__` angesprochen, z. B. `DRONESCAN_SPLAT__MAX_GAUSSIANS`. Das Profil wählt `--profile`, sonst `DRONESCAN_PROFILE`, sonst `low_vram_6gb`.
  - **VRAM-Grenze:** `DRONESCAN_VRAM_LIMIT_GB` (in GiB) überschreibt `vram_limit_gb` (Profil `low_vram_6gb`: 5,0 GiB für den PyTorch-Allocator; CUDA-Kontext kommt hinzu, Ziel ≤ 5,5 GiB gesamt). `common.gpu.apply_vram_limit()` setzt daraus beim Start jeder GPU-Stufe den Speicheranteil. Der CUDA-Kontext selbst ist nicht begrenzt, deshalb bleibt Puffer unter 6 GB.
  - **Präzision:** `common.gpu.use_fp16()` erlaubt fp16 nur ab sm_70. Auf Pascal läuft immer fp32 (ADR-0010).
  - **Anzeige:** `drone-scan config [--profile …]` zeigt die wirksame Konfiguration.
- Bei OOM wird einmal automatisch mit verkleinertem Profil wiederholt. `peak_vram_mb` steht im Manifest.

### 8.2 Aufnahmequalität (Capture Guidance)
- Vor dem Flug zeigt der Viewer eine Checkliste: Licht an, Türen offen, Spiegel/Glas notieren, 2–4 AprilTags auslegen, langsam fliegen (≤ 0,5 m/s), Wände in 1–1,5 m Abstand, jeden Raum einmal umrunden, Türdurchgänge doppelt.
- Umsetzung (KAN-66, US-051): Die PWA-Seite `guide.html` („Vor dem Flug“, verlinkt von Upload und Scan-Übersicht) zeigt die Checkliste zum Abhaken (Licht, Türen, AprilTags, Propellerschutz, Akku, langsam fliegen) und eine Flugmuster-Grafik (Raum umrunden, Türdurchgang hin und zurück). Texte und Grenzwerte liefert `GET /api/capture-guide` (`ingest.guide`) aus denselben Sätzen (`ingest.hints`) und Profilwerten (`ingest.max_turn_deg_s`), die auch die Ampel nach dem Upload verwendet. So widersprechen sich Rat und Warnung nie. Häkchen und die letzte Antwort bleiben auf dem Gerät (localStorage), damit die Checkliste in der Wohnung auch ohne Server funktioniert. Drohnenspezifische Punkte werden nach US-050 (KAN-65) nachgeschärft.
- Nach dem Upload bewertet `ingest` je Flug Schärfe, Belichtung, Bewegungsgeschwindigkeit, Abdeckung (grob), Textur und Drehgeschwindigkeit (KAN-99) in `ingest/<flight_id>/quality.json` (Ampel grün/gelb/rot je Kriterium, Handlungsempfehlungen auf Deutsch). `ingest/manifest.json` (`metrics.quality`) fasst alle Flüge eines Scans zu einer Gesamtampel zusammen; der Viewer zeigt sie als Ampel mit Hinweisen an (US-019/KAN-34, Darstellung KAN-43).

### 8.3 Reproduzierbarkeit & Caching
Es gibt Manifeste pro Stufe, gepinnte Abhängigkeiten (`uv.lock`), ein `models.lock` (Name, Version, Quelle, Download-URL, SHA-256, Lizenz der Gewichte und des Codes; `drone-scan models pull` lädt nur diese Dateien nach `models/` und prüft den Hash, KAN-24) und feste Seeds.

### 8.4 Lizenz-Compliance
`licenses/allowlist.yaml` (erlaubte SPDX-IDs), `licenses/denylist.yaml` (bekannte NC-Pakete und -Modelle, die als `NC` markiert werden, sowie harte Verbote, jeweils mit Begründung). Der CI-Job prüft Python- und npm-Abhängigkeiten sowie das `models.lock`. Pro Release wird eine SBOM erzeugt (SPDX/CycloneDX). Copyleft-Werkzeuge (OpenMVS, ArduPilot, ggf. ORB-SLAM3) werden nur als separater Prozess bzw. separates Image genutzt und nicht in den eigenen Code eingebunden.

### 8.5 Datenschutz (Privacy by Design, Art. 25 DSGVO)
Es gibt keine Cloud und keine Telemetrie. Die Anonymisierung ist **vor dem Export standardmäßig aktiv**. Löschen erfolgt pro Scan vollständig, inklusive Index und Cache. Optional kommt eine Einwilligungsnotiz des Eigentümers in `scan.yaml`. Exporte erhalten ein Wasserzeichen bzw. Metadaten („Aufnahmedatum, nicht maßstabsverbindlich“).

### 8.6 Fehlerbehandlung & Nutzerführung
Fehler werden in Nutzersprache mit Ursache und Abhilfe gemeldet. Ein Fehlercode-Katalog liegt in `docs/fehlercodes.md`.

### 8.7 Sicherheit im Flugbetrieb (ab M5)
Propellerschutz ist Pflicht. Not-Aus liegt auf einem Schalter der Fernsteuerung. Dazu kommen Geofence, Batterie- und Link-Failsafe sowie eine Maximalgeschwindigkeit. **Claude Code darf keine echten Flugbefehle auslösen**: Dies wird technisch per Hook erzwungen, und echte Flüge laufen nur über einen manuell gestarteten Befehl mit Bestätigung.

### 8.8 Teststrategie
- Unit-Tests (CPU) für alle Stufen.
- Golden-Data-Integrationstest mit einem Kurzvideo (`data/samples/`, < 30 s) und einer Laufzeit unter 2 min.
  `make smoke` (`python -m dronescan.common.smoke`) führt `ingest`, `sfm` und `recon` (Mini-Splat) auf `data/samples/kurz.mp4` aus und prüft die Schwellwerte in `tests/golden/kurz.yaml` (Exit 0 = ok, 1 = Abweichung oder Stufenfehler), darunter `metrics.psnr_db` der Stufe `recon`. Der Mini-Splat nutzt das Profil mit den Werten aus `splat.overrides` der Golden-Datei (als `DRONESCAN_SPLAT__<NAME>`), damit Posen und Splat unter 2 min bleiben (KAN-41).
  `make test-gpu` hat zwei Teile: Auf dem Host laufen die GPU-Tests, die Container steuern (`-m "gpu and not torch"`). Im Container `worker-test` laufen die PyTorch/gsplat-Tests (`-m "gpu and torch"`). Dieser Container ist das Worker-Image plus Dev-Gruppe aus `uv.lock` (Build-Target `test`, Compose-Profil `test`). Er testet das read-only eingebundene Repository aus dem Quellcode, ohne Netz, mit ausgeblendetem `data/` und `workspace/`. Ein übersprungener `torch`-Test zählt dort als Fehler. Image bauen: `docker compose --profile test build worker-test`.
- GPU-Tests (`-m gpu`) mit VRAM-Grenze.
- Benchmarks (`-m bench`) auf 3 Referenzräumen mit Metriken.
- Viewer: Playwright-E2E (Apache-2.0).
- Flug: SITL-Tests in der CI.

### 8.9 Formate & Normen (Interoperabilität)

| Zweck | Format / Norm | Einsatz |
|---|---|---|
| 3D-Austausch | **glTF 2.0** (ISO/IEC 12113:2022) | Mesh-Export, Viewer |
| Gaussian Splats | **`KHR_gaussian_splatting`** (Khronos, Release Candidate seit 02/2026) + SPZ-Kompression; PLY als De-facto-Format | Export, sobald ratifiziert. Bis dahin PLY/SPZ, Exporter austauschbar halten |
| Punktwolken | **ASTM E2807 (E57)** | Export für CAD/BIM-Werkzeuge |
| BIM (Ausblick) | **IFC 4.3 (ISO 16739-1:2024)** | Nur Ausblick, keine MVP-Anforderung |
| Kameraposen intern | COLMAP-Textformat (De-facto-Standard) | Austausch zwischen Stufen |
| API | **OpenAPI 3.1** | Server-Schnittstelle |
| Drohnenkommunikation | **MAVLink 2** | ab M5 |
| SBOM / Lizenzen | **SPDX (ISO/IEC 5962:2021)**, CycloneDX (ECMA-424) | Compliance |
| Qualität | **ISO/IEC 25010** | Qualitätsziele |
| Drohnen-Produktnormen | EN 4709-Reihe, Klassenkennzeichnung C0–C6 | Nur relevant bei eigener Hardware für den Außenbetrieb |

---

## 9. Architekturentscheidungen (Kurzfassung, Details in `docs/adr/`)

| ADR | Entscheidung | Status |
|---|---|---|
| 0001 | Offline-Batch-Pipeline statt Echtzeit-SLAM im MVP | angenommen |
| 0002 | 3D Gaussian Splatting mit **gsplat** als primäre Darstellung (nicht Inria-Code) | angenommen |
| 0003 | **COLMAP** als SfM-Kern; Feed-forward-Modelle (VGGT, MapAnything u. ä.) nur nach Lizenz- und VRAM-Prüfung als Alternative | angenommen |
| 0004 | Drohnen-agnostisch: Videodatei als Minimalschnittstelle | angenommen |
| 0005 | **ArduPilot** als offene Flugplattform ab M5 (Unterstützung kleiner Flight Controller + optischer Fluss); PX4 bleibt Alternative | vorgeschlagen |
| 0006 | Web-PWA statt nativer Android-App | angenommen |
| 0007 | Lizenzpolitik: permissiv bevorzugt, Copyleft nur als separater Prozess, Nutzungsbeschränkung verboten | angenommen, teilweise abgelöst durch 0012 |
| 0008 | Gegenstandssuche über 2D-Detektion + 3D-Lifting statt semantischer 3D-Felder | angenommen |
| 0009 | Python 3.12 + uv (Pipeline/Server), TypeScript + Vite (Viewer), Docker Compose (Betrieb) | angenommen |
| 0010 | Dual-GPU-Unterstützung: Entwicklung auf GTX 1060 6GB (sm_61), Ziel RTX 2060 (sm_75); CUDA 12.6 + PyTorch ≤ 2.14 gepinnt | angenommen |
| 0011 | Projektlizenz **AGPL-3.0-or-later** für den eigenen Code (Copyleft auch bei Netznutzung); fremde Abhängigkeiten weiter nach ADR-0007 | angenommen |
| 0012 | **Non-commercial/research-only erlaubt** (Non-Profit, Images nur lokal), NVIDIA-Laufzeit erlaubt; Gate markiert NC; Neuprüfung vor jeder Weitergabe oder kommerziellen Nutzung | angenommen |
| 0013 | LAN-Zugriff nur mit `serve --lan`: TLS über eigene **namensbeschränkte lokale CA**, Kopplung per Einmal-Token/QR → HttpOnly-Sitzungs-Cookie | angenommen |
| 0014 | **GPU-Lock pro Grafikkarte** (`gpu-<uuid>.lock`, Karte aus `DRONESCAN_GPU_DEVICE` über nvidia-smi): GPU-Jobs laufen nie parallel auf derselben Karte | angenommen |
| 0015 | `splat.max_iterations` bleibt Standard bei **15 000** (KAN-27: 10k kostet ca. 0,5 dB, kurze Clips sättigen nicht früher); zusätzliches **schnelles Profil** für eine Vorschau als eigene Story | angenommen |

---

## 10. Qualitätsanforderungen (Szenarien)

| ID | Szenario | Messgröße / Ziel (zu validieren in Sprint 0) |
|---|---|---|
| Q-1 | 60-m²-Wohnung, ca. 4 min Video 1080p/4K, RTX 2060 | Begehbare Szene in **≤ 60 min** Gesamtlaufzeit |
| Q-2 | Beliebige Stufe im Profil `low_vram_6gb` | Peak-VRAM **≤ 5,5 GiB** pro Prozess inkl. CUDA-Kontext |
| Q-3 | Gut beleuchtete Räume, Aufnahme nach Checkliste | **≥ 90 %** der Keyframes registriert |
| Q-4 | AprilTags (2 Stück) im Raum | Maßstabsfehler **≤ 3 %** |
| Q-5 | Testset mit 20 platzierten Gegenständen | Gegenstand in Top-3-Treffern bei **≥ 70 %** |
| Q-6 | Suchanfrage nach Indexierung | Antwort **< 3 s** |
| Q-7 | Viewer auf Mittelklasse-Android | **≥ 30 fps**, min ≥ 24 (KAN-87) bei komprimierter Szene (≤ 1,5 M Gaussians) |
| Q-8 | Neue Abhängigkeit mit NC-Lizenz | Erscheint im Gate-Report als **`NC`** (ADR-0012); unklare Lizenz oder Copyleft in der Laufzeit → **CI schlägt fehl** (`make license-gate`, Teil von `make check`) |
| Q-9 | Unscharfes Video | Exit 20 mit **mind. 1 konkretem Hinweis** statt Absturz |

**Messung (KAN-27):** `make bench` misst Q-1 bis Q-4 und die Gaussian-Grenze von Q-7 auf Referenzräumen. Q-5/Q-6 kommen dazu, sobald die Suche existiert. Die Bench lässt die echten Stufen (ingest → sfm → recon → compress) je Raum in `workspace/bench/<lauf>/` laufen. Sie schreibt `bench.json`, `bench.csv` und `report.md` mit Ampel und Differenzen zum letzten Lauf mit gleichem Profil auf derselben GPU. Die Manifeste bleiben erhalten, die Scans werden gelöscht (`--keep` behält sie). `ingest` läuft dabei mit `--accept-quality`, damit auch Räume mit roter Aufnahmeampel vollständig gemessen werden; der Bericht zeigt je Raum die Ampel, den schlechtesten Anteil texturarmer Bilder und zu schneller Drehungen und ob trotz Rot verarbeitet wurde (KAN-99, nur Zahlen).
- **Räume:** `tests/bench/bench.yaml` enthält die Schwellen und nur freigegebene Clips. Private Aufnahmen stehen in `data/bench/rooms.local.yaml` (gitignored, gleiches Schema). Berichte und Logs nennen Räume nur mit Id und Kategorie.
- **Q-1 (Schätzung):** Die Bench rechnet die Gesamtlaufzeit eines Raums mit `area_m2` linear auf 60 m² hoch. Mit dem Verhältnis der FP32-Leistung (`gpu_fp32_tflops`, Datenblattwerte: GTX 1060 4,4 · RTX 2060 6,5 · RTX 2070 SUPER 9,1 TFLOPS) überträgt sie das Ergebnis auf die RTX 2060. Der Bericht kennzeichnet den Wert als Schätzung, solange keine RTX 2060 zum Messen da ist. Ohne Fläche oder bei unbekannter GPU steht dort n/a.
- **GPU:** Standard ist die GTX 1060. `make bench GPU=1` nutzt die RTX 2070 SUPER (PO-Freigabe bis auf Widerruf). Vor jedem Raum muss die GPU frei sein, sonst `bench.gpu_busy`. Auf der Anzeige-GPU (`display_gpu_index`) zählen nur Compute-Prozesse ab `gpu_busy_min_mib` (400 MiB); kleinere sind Desktop-Prozesse (Browser, Systemmonitor). Jede andere GPU muss ganz frei sein.
- **GPU-Sperre:** Die Sperre gilt pro Karte (KAN-92). Ein Bench-Lauf auf der RTX 2070 SUPER wartet also nicht mehr auf GPU-Jobs auf der GTX 1060, nur auf Jobs auf derselben Karte. Die Bench wartet bis `gpu_lock_timeout_s` (4 h). GPU-Stufen schreiben ihre Wartezeit als `gpu_lock_wait_s` ins Manifest, und die Bench zieht sie von der Laufzeit ab.
- **Konfiguration:** Die Bench ist keine Pipeline-Stufe. Sie liest ihre Schwellen aus `tests/bench/bench.yaml`, wie `make smoke` aus `tests/golden/`, und nicht aus `common.config`. Ändert sich eine Schwelle, wird `version` erhöht; nur Läufe mit gleicher Version, gleichem Profil, gleicher GPU und gleichem Iterations-Override werden verglichen.
- **Trainingskurve:** `make bench EVAL_AT=3000,5000,…` setzt `splat.eval_at`. Ein Trainingslauf liefert so Holdout-PSNR/SSIM bei mehreren Iterationszahlen (`curve` im recon-Manifest). Die Auswertungen messen nur, sie ändern weder das Ergebnis noch den Cache-Schlüssel. Ohne Override (`[]`) läuft das Training unverändert. `ITERATIONS=n` überschreibt `splat.max_iterations` für einen Lauf.

---

## 11. Risiken und technische Schulden

| ID | Risiko | W | A | Maßnahme |
|---|---|---|---|---|
| R-01 | Texturarme Wände, Glas, Spiegel → SfM scheitert | hoch | hoch | AprilTags, Licht, Capture Guidance, alternative Matcher (ALIKED+LightGlue), Spike in Sprint 0 |
| R-02 | Bewegungsunschärfe / Rolling Shutter bei Billigkameras | hoch | mittel | Schärfefilter, langsames Fliegen, höhere Bildrate, Drohnenauswahl |
| R-03 | 6 GB VRAM reichen für große Gebäude nicht | mittel | hoch | Raum-Chunking, Downscaling, Gaussian-Limit, Komprimierung |
| R-04 | Lizenzfallen (NC-Komponenten verhindern Weitergabe/Kommerzialisierung, ADR-0012; fremder GPL/AGPL-Code im Kern → verhindert Doppellizenzierung, ADR-0011) | mittel | hoch | Lizenz-Gate in der CI markiert NC, Denylist, Review bei jeder neuen Abhängigkeit, Neuprüfung vor jeder Weitergabe |
| R-05 | Autonomer Indoor-Flug für das Budget zu komplex | hoch | mittel | Manueller Flug bis M4, SITL zuerst, Autonomie als eigene Ausbaustufe |
| R-06 | Kurze Akkulaufzeit (5–19 min) → viele Teilflüge | hoch | mittel | Multi-Flight-Merge, Brückenflüge, Ladeplanung |
| R-07 | Optische-Fluss-Sensoren liefern indoor schlechte Qualität | mittel | mittel | Sensorvergleich (Matek 3901-L0X vs. MicoAir MTF-01/02), Bodentextur, Licht |
| R-08 | DSGVO/Haftung bei kommerzieller Nutzung | mittel | hoch | Anonymisierung, Einwilligung, Rechtsberatung vor Pilotkunden |
| R-09 | Turing-Support-Ende in CUDA/PyTorch-Releases | niedrig | mittel | Versionen pinnen, Containerisierung, Monitoring der Release Notes |
| R-13 | **Entwicklungs-GPU GTX 1060 6GB (Pascal, steuert den Bildschirm):** ab PyTorch 2.15 keine fertigen Pakete mehr, kein schnelles fp16 (keine Tensor Cores), gsplat-Kompilierung für sm_61 ungetestet | hoch | mittel | PyTorch ≤ 2.14 + cu126 pinnen, `TORCH_CUDA_ARCH_LIST="6.1;7.5"`, fp32-Fallback für Pascal, Machbarkeit im Spike US-004 prüfen; mittelfristig Ersatz durch Turing-oder-neuer-GPU einplanen |
| R-10 | Propellerwind verschiebt leichte Gegenstände | mittel | niedrig | Flughöhe/-abstand, Hinweis im UI, Vorher-Bilder |
| R-11 | Verfügbarkeit von Billigdrohnen (Tello eingestellt) | hoch | niedrig | Drohnen-Agnostik, Smartphone als Referenzquelle |
| R-12 | Kapazität eines Einzelgründers | hoch | mittel | Strikte Priorisierung (MoSCoW), kleine Stories, Claude Code für Routinearbeit |

---

## 12. Glossar

| Begriff | Bedeutung |
|---|---|
| SfM | Structure from Motion: Kameraposen + dünne Punktwolke aus Bildern |
| 3DGS / Splat | 3D Gaussian Splatting: Szene aus vielen farbigen 3D-Ellipsoiden, fotorealistisch und in Echtzeit renderbar |
| Keyframe | Für die Rekonstruktion ausgewähltes, scharfes Einzelbild |
| AprilTag | Ausgedruckte Passmarke bekannter Größe für Maßstab und Ausrichtung |
| SITL | Software-in-the-Loop: Flugsoftware läuft simuliert auf dem PC |
| Optischer Fluss | Nach unten gerichteter Sensor, der Bewegung über dem Boden misst (Positionshaltung ohne GPS) |
| VRAM-Profil | Parametersatz, der den Grafikspeicherbedarf begrenzt |
| Manifest | JSON-Datei pro Stufe mit Eingaben, Parametern, Versionen und Status |
| PWA | Progressive Web App: Web-App, die sich wie eine App installieren lässt |
| Open-Vocabulary-Detektion | Objekterkennung per freiem Text statt fester Klassenliste |
