# ADR-0015: Trainingsiterationen: 15 000 als Standard, zusätzliches schnelles Profil

- **Status:** angenommen (PO, 2026-12-06: Standard 15 000 plus schnelles Profil)
- **Datum:** 2026-12-06
- **Jira:** KAN-27 (Benchmark), Werte aus KAN-41

## Kontext
`splat.max_iterations` steht in beiden Profilen auf 15 000 (KAN-41). Das Training ist die längste Stufe: Für `kurz.mp4` (15 s, 30 Keyframes) braucht `recon` auf der GTX 1060 etwa 45 min. Der PO hat gefragt, ob für kurze Clips weniger Iterationen reichen. Die Hypothese der Planung war: Kurze Clips sättigen früher, also wären etwa 100–150 Iterationen pro Trainings-View genug, für `kurz.mp4` also 3 000–5 000.

`make bench` (KAN-27) hat das auf der RTX 2070 SUPER geprüft, mit je einem eigenen Trainingslauf pro Wert. Verdichtungsplan und Lernraten-Abfall skalieren mit `max_iterations`, deshalb zählen Zwischenstände eines 15k-Laufs nicht. Gemessen wurde Holdout-PSNR/SSIM (jeder 8. Keyframe, `holdout_every: 8`). Private Räume sind nur mit Id und Kategorie genannt.

| Raum (Keyframes) | 5 000 | 7 500 | 10 000 | 15 000 |
|---|---|---|---|---|
| kurz, sample (30): PSNR dB / Training s | 29,13 / 125 | 30,60 / 208 | 31,52 / 311 | 32,09 / 721 |
| privat-1, keller (165): PSNR dB / Training s | 26,29 / 172 | 26,64 / 356 | 27,73 / 501 | 28,17 / 867 |

- Der dritte Raum (privat-2, Treppenhaus) scheiterte in allen Läufen schon in `sfm` (56 % registriert). Er sagt über die Iterationen nichts aus.
- Gegenüber 15 000 fehlen bei 10 000 Iterationen 0,57 bzw. 0,44 dB, bei 40–55 % weniger Trainingszeit. Bei 7 500 fehlen etwa 1,5 dB, bei 5 000 1,9–3,0 dB.
- **Kurze Clips sättigen nicht früher:** Der Abstand bei 10 000 ist für 30 und für 165 Keyframes etwa gleich.
- Keine kürzere Einstellung bleibt innerhalb von 0,3 dB des 15k-Werts. Diese Schwelle hatte der Plan als „verlustfrei“ angesetzt.
- Peak-VRAM blieb in allen Läufen unter 2,9 GiB (Q-2).

Einschränkungen: nur zwei auswertbare Räume, je ein Seed und wenige Holdout-Views (4 bzw. 21). Unterschiede unter etwa 0,3–0,5 dB sind daher Rauschen.

## Entscheidung
`splat.max_iterations` bleibt in beiden Profilen bei **15 000**. Es gibt keine Regel, die die Iterationen aus der Zahl der Views ableitet.

Zusätzlich kommt ein **schnelles Profil** für eine Vorschau (PO-Entscheidung vom 06.12.2026). Es wird als eigene Story umgesetzt, mit weniger Iterationen, z. B. 7 500 (−1,5 dB) oder 10 000 (−0,5 dB). Den genauen Wert, den Namen des Profils und wie die UI es anbietet, legt die Story fest. Die Bench-Zahlen oben sind ihre Datengrundlage.

Neu gemessen wird, sobald einer dieser Fälle eintritt:
- eine Messung auf der Zielhardware RTX 2060 liegt vor;
- eine 60-m²-Referenzwohnung ist in der Bench (Q-1, `rooms.local.yaml`);
- drei oder mehr auswertbare Referenzräume sind vorhanden.

Verwirft Q-1 die 15 000, ist **10 000** der vermessene Kompromiss.

Verworfene Alternativen:
- **Iterationen pro Trainings-View (z. B. 100–150, Grenzen 5k–15k):** Die Messung widerlegt die Annahme dahinter. Bei 5 000 verliert `kurz.mp4` 3 dB, obwohl es nur 30 Keyframes hat.
- **10 000 als neuer Standard:** spart 40–55 % Trainingszeit, kostet aber messbar etwa 0,5 dB, also sichtbar weichere Details in der Begehung. Laut Q-1 (≤ 60 min auf der RTX 2060) ist das heute nicht nötig. Hochgerechnet über das FP32-Verhältnis (Faktor 1,4 von der 2070 SUPER) braucht privat-1 mit 15k auf der 2060 etwa 41 min. Erst die 60-m²-Messung zeigt, ob gekürzt werden muss.

## Konsequenzen
- Keine Code- oder Profiländerung in diesem ADR. Laufzeit und Qualität des Standards bleiben wie in KAN-41.
- Neue Story für das schnelle Profil: neue Profildatei (VRAM-Werte wie `low_vram_6gb`), Auswahl in der UI, Kennzeichnung als Vorschau. Für Verkaufsgespräche bleibt der Standard maßgeblich.
  Umgesetzt in KAN-100: Profil `preview_6gb` (`extends: low_vram_6gb`, **7 500** Iterationen), Auswahl „Vorschau (schnell)“ / „Volle Qualität“ in der PWA. Begründung des Werts und Messung: KAN-100 und `docs/architektur.md` § 8.1.
- Auf der GTX 1060 dauert das Training eines kurzen Clips mit dem Standard weiter etwa 45 min. Mit 10 000 Iterationen wären es grob 20 min (hochgerechnet, nicht gemessen). Das schnelle Profil deckt diesen Bedarf ab.
- `make bench ITERATIONS=…` und `EVAL_AT=…` bleiben das Werkzeug für die Neubewertung. Neue Räume müssen nur in die Raumliste.
- Lizenz: nicht betroffen, keine neuen Abhängigkeiten oder Gewichte. VRAM: unverändert; weniger Iterationen senken den Peak nur, weil weniger Gaussians entstehen.
- Der Treppenhaus-Raum (privat-2) bleibt ein Testfall für texturarme Räume (KAN-39). Er belegt, dass die Registrierung dort heute an Q-3 scheitert.
