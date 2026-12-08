# ADR-0016: Detailgrad der Handy-Szene: SH-Grad 3 mit feinerer SH-Quantisierung

- **Status:** vorgeschlagen (wartet auf fps-Messung am Pixel 8 Pro und PO-Freigabe)
- **Datum:** 2026-12-08
- **Jira:** KAN-96

## Kontext
Der PO hatte am 06.12.2026 am Pixel 8 Pro „etwas wenig Details“ bemängelt, bei rund 50 fps, also mit Luft nach oben. `compress` macht aus dem trainierten Modell (`recon/splat/scene.ply`: SH-Grad 3, MCMC-Grenze 1,5 M) die Handy-Szene `scene.spz` in drei Schritten:
- Gaussians mit Opazität unter 0,005 entfallen.
- Die SH-Koeffizienten werden auf Grad 1 gekürzt.
- Die Szene wird in SPZ v2 quantisiert, mit 5 Bit für SH-Grad 1 und 4 Bit für die SH-Grade 2/3, wie im Referenz-Encoder.

Bisher maß die Bench (KAN-27) den Holdout-PSNR nur am trainierten Modell, nicht an dem, was das Handy bekommt.

KAN-96 hat dafür ein Messwerkzeug gebaut:
- `make bench VARIANTS=…` lässt den Trainer nach dem Training jede Handy-Variante so bauen wie `compress`, sie über SPZ kodieren und wieder dekodieren und dann auf den Holdout-Bildern bewerten.
- `GAUSSIANS=…` setzt die Trainingsgrenze.
- Mit `raw…`-Varianten lässt sich die Quantisierung je Attribut ausschalten (Diagnose).

Gemessen wurde auf der RTX 2070 SUPER, mit 5,0-GiB-Allocator-Grenze, `kurz.mp4` (30 Keyframes, 4 Holdout-Bilder) und 15 000 Iterationen (ADR-0015). Zwischen zwei Läufen schwankt der PSNR um etwa ±0,15 dB.

**1. Die Trainingsgrenze ist nicht der Hebel.**

| `splat.max_gaussians` | PLY dB | Gaussians nach compress | Peak MiB |
|---|---|---|---|
| 1,5 M (heute) | 32,16 | 540 k | 2 690 |
| 2,5 M | 32,04 | 719 k | 3 886 |
| 3,5 M | 32,01 | 715 k | 3 836 |

MCMC lässt etwa zwei Drittel der Gaussians unter der Opazitätsgrenze liegen. Die compress-Grenze (1,5 M, Q-7) greift deshalb nie. Eine Schwelle von 0,002 statt 0,005 verdoppelt die Gaussians auf 1,05 M, ändert den PSNR aber nicht.

**2. Der Verlust entsteht zwischen PLY und SPZ.** Diagnose bei 1,5 M (PLY 32,19 dB):

| Handy-Szene | PSNR dB | Δ zum PLY |
|---|---|---|
| SH 3, ohne Quantisierung | 32,19 | ±0,00 (Pruning kostet nichts) |
| SH 3, nur SH-Koeffizienten unquantisiert | 31,95 | −0,24 |
| SH 3, SPZ wie heute (5/4 Bit) | 29,93 | −2,26 |
| SH 1, ohne Quantisierung | 27,74 | −4,45 |
| SH 1, SPZ (heute) | 27,60 | −4,59 |

Positionen, Größen, Farben, Opazität und Rotation kosten zusammen höchstens etwa 0,25 dB. Den Verlust verursachen zwei Dinge:
- die Kürzung auf SH-Grad 1: etwa 4,4 dB;
- die 4-Bit-Quantisierung der SH-Grade 2/3: etwa 2 dB. Die Koeffizienten liegen meist innerhalb ±0,27, der 4-Bit-Schritt beträgt aber 0,125.

**3. Feinere SH-Quantisierung bleibt Standard-SPZ.** Die Bit-Tiefe wählt nur der Encoder. Jeder SPZ-v2-Leser dekodiert `(x − 128) / 128`, Viewer (Spark 2.4) und Dateiformat bleiben also unverändert. Dafür gibt es neu `compress.sh1_bits` und `compress.sh_rest_bits`. Die Defaults 5/4 schreiben dieselben Bytes wie bisher (Test), und die Cache-Schlüssel bleiben gleich.

| Handy-Szene (1,5 M) | SPZ MiB | PSNR dB | gegenüber heute |
|---|---|---|---|
| **A** SH 1, 5/4 Bit (heute) | 9,7 | 27,69 | – |
| **B** SH 2, 6 Bit | 13,3 | 29,75 | +2,1 dB, +3,6 MiB |
| SH 3, 5/4 Bit | 13,5 | 30,26 | +2,6 dB, +3,8 MiB |
| **C** SH 3, 6 Bit | 17,9 | 31,82 | +4,1 dB, +8,2 MiB |
| **D** SH 3, 8 Bit | 23,6 | 31,97 | +4,3 dB, +13,9 MiB |

Bei SH 1 bringen 8 Bit nichts (27,67 dB).

**Offen vor der Entscheidung:**
- **fps am Pixel 8 Pro:** SH 3 wertet je Gaussian 15 statt 3 SH-Koeffizienten aus und braucht mehr GPU-Speicher. Der PO misst A–D mit `&bench=1`, je 3 Läufe, Median. Die Messung findet nach dem KAN-95-Fix statt, damit sich die Effekte nicht vermischen.
- **Ladezeit:** Der PO misst sie im LAN mit derselben Szene.
- **privat-1 (Keller, 165 Keyframes):** Für die Messung braucht die Dev-Session den Ask-Modus. Sie soll klären, ob das Bild bei einem größeren Raum gleich bleibt und ob dort eine höhere Trainingsgrenze doch hilft.

## Entscheidung
*Vorschlag, wartet auf die fps-Messung und die PO-Freigabe.*

- `compress.sh_degree` wird **3**, `compress.sh1_bits` und `compress.sh_rest_bits` werden **6** (Variante C) in `low_vram_6gb` und `default_8gb`. Die Vorschau-Profile erben das.
  - Das bringt etwa +4 dB Holdout-PSNR, also fast das ganze trainierte Modell, bei knapp doppelter Dateigröße (kurz: 9,7 → 17,9 MiB).
- Bleibt C am Pixel unter Q-7 (≥ 30 fps, min ≥ 24), gilt **B** (SH 2, 6 Bit) als Rückfallebene: +2,1 dB bei +37 % Dateigröße.
- D (8 Bit) bringt gegenüber C nur 0,15 dB, also im Rauschen, und kostet 5,7 MiB mehr. D wird deshalb nicht gewählt.
- `splat.max_gaussians` bleibt 1,5 M. Höhere Grenzen bringen bei kurz nichts. 2,5 M wären laut vram-guard im 6-GiB-Profil möglich (Peak 3,9 GiB), 3,5 M nur mit hohem OOM-Risiko.
- `compress.min_opacity` bleibt 0,005.

Verworfene Alternativen:
- **Mehr Gaussians im Training** (2,5 M / 3,5 M): kein messbarer Gewinn, aber mehr VRAM und mehr Trainingszeit.
- **Niedrigere Opazitätsschwelle:** doppelte Datei und Gaussian-Zahl ohne Gewinn.
- **Anderes Dateiformat** (z. B. SPZ v3 oder ein eigenes Format): nicht nötig, weil feinere Bits Standard-SPZ v2 bleiben.

## Konsequenzen
- **Q-7 nachziehen:** Die Grenze von 1,5 M Gaussians bleibt, sie ist aber nicht der Engpass. Nach der fps-Messung bekommt Q-7 zusätzlich den SH-Grad der Handy-Szene und eine Obergrenze für die SPZ-Größe (`docs/architektur.md` § 10, `tests/bench/bench.yaml`). Den Wert legt der PO nach der Ladezeit-Messung fest.
- Die **Profiländerung** kommt in einem eigenen PR nach der Freigabe dieses ADR. Er braucht GPU-Prüfung Stufe (a) durch die PM-Session, weil der Container die Profile liest.
- Szenen werden größer. Upload und Speicherplatz sind nicht betroffen, das Handy lädt die SPZ einmal pro Version (Service-Worker-Cache).
- **VRAM:** Am Training ändert sich nichts. Die Variantenmessung nach dem Training gibt vorher den Trainingszustand frei und liegt weit unter dem Trainingspeak (vram-guard).
- **Lizenz:** nicht betroffen, keine neuen Abhängigkeiten.
- **Bench-Werkzeug:** `make bench VARIANTS=… GAUSSIANS=… WORKER_IMAGE=…` bleibt für Neubewertungen, z. B. auf der RTX 2060 oder mit einer 60-m²-Wohnung (Q-1). Läufe aus einem Branch-Build bekommen ein eigenes Image-Tag, das gemeinsame Tag `drone-scan/worker:0.1.0` bleibt immer auf main.
- **Einschränkung:** bisher nur ein auswertbarer Raum, ein Seed und 4 Holdout-Bilder. Die SH-Unterschiede von 2–4 dB liegen aber weit über dem Rauschen (±0,15 dB).
