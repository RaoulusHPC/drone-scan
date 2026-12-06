# ADR-0014: GPU-Lock pro Grafikkarte statt rechnerweit

- **Status:** angenommen (PO, 2026-12-06)
- **Datum:** 2026-12-06
- **Jira:** KAN-92

## Kontext
CLAUDE.md Regel 2 sagt „GPU-Jobs laufen nie parallel“. Damit soll das VRAM-Budget halten: Zwei Jobs auf einer 6-GiB-Karte würden sich gegenseitig den Speicher wegnehmen. KAN-80 hat das mit einem `flock` auf eine einzige Datei `gpu.lock` pro Rechner umgesetzt.

Der Entwicklungsrechner hat zwei Karten: die GTX 1060 (Standard) und die RTX 2070 SUPER (ADR-0010). Beim Benchmark aus KAN-27 wartete `sfm` auf der freien RTX 2070 etwa 40 Minuten auf das Lock. Gehalten hat es ein Job auf der GTX 1060. Das Lock schützt aber nur das VRAM einer Karte, und Karten teilen sich kein VRAM. Ein rechnerweites Lock bremst also Mehr-GPU-Rechner aus und schützt dabei nichts zusätzlich. Der PO hat am 06.12.2026 entschieden, das Lock pro Karte zu führen.

## Entscheidung
1. **Ein Lock pro physischer Karte.** Eine GPU-Stufe sperrt `gpu-<uuid>.lock` im bisherigen Lock-Verzeichnis (`$DRONESCAN_GPU_LOCK_DIR`, sonst `$XDG_STATE_HOME/drone-scan`, sonst `~/.local/state/drone-scan`). Die Karte ist `DRONESCAN_GPU_DEVICE` (nvidia-smi-Index), dieselbe Variable, mit der Stufen ihre Container starten. `nvidia-smi --query-gpu=index,uuid` löst sie zur GPU-UUID auf. nvidia-smi zählt immer in PCI-Bus-Reihenfolge und ignoriert `CUDA_VISIBLE_DEVICES`. Die UUID bleibt gleich, wenn Karten dazukommen oder umgesteckt werden.
2. **Container nehmen dasselbe Lock.** Im Container sieht `nvidia-smi` nur die zugewiesene Karte als Index 0, aber mit ihrer echten UUID (geprüft für die Images `worker` und `colmap`). compose.yaml setzt deshalb `DRONESCAN_GPU_LOCK_DIR=/run/drone-scan-gpu` (das gemountete Host-Verzeichnis) und `DRONESCAN_GPU_DEVICE=0`, statt eine feste Datei `gpu.lock` vorzugeben.
3. **Rechner ohne NVIDIA-Tools.** Fehlt `nvidia-smi` (z. B. in der CI), gilt wie bisher `gpu.lock` für den ganzen Rechner. Gibt es einen NVIDIA-Treiber (`/dev/nvidiactl`), aber kein `nvidia-smi`, oder scheitert `nvidia-smi` bzw. kennt den Index nicht, endet die Stufe mit `common.gpu_lock_unusable` und nennt eine Abhilfe. Ein stilles Ausweichen gibt es nicht.
4. **Regel 2 wird präzisiert:** „GPU-Jobs laufen nie parallel **auf derselben Karte**.“ Das Budget von ≤ 5,5 GiB pro Prozess bleibt. Die Anpassung von CLAUDE.md übernimmt die PM-Session nach PO-Freigabe dieses ADR.

### Verworfene Alternativen
- **Rechnerweites Lock beibehalten:** Es ist einfach, blockiert aber unabhängige Karten (40 Minuten Wartezeit in KAN-27). Einen VRAM-Vorteil hat es nicht.
- **Kennung über den CUDA-Index bzw. `CUDA_VISIBLE_DEVICES`:** Dieser Index ist relativ zur sichtbaren Teilmenge. Im Container und bei `CUDA_VISIBLE_DEVICES=1` ist dieselbe physische Karte jeweils „0“. Zwei Prozesse könnten so dieselbe Karte unter verschiedenen Locks nutzen.
- **Kennung über die PCI-Bus-Id:** Sie ist zwar stabil, ändert sich aber beim Umstecken einer Karte. Die UUID ist an die Karte selbst gebunden.
- **Zählendes Semaphor mit N Plätzen:** Es weiß nicht, welche Karte frei ist. Ein Job könnte auf einer belegten Karte landen.

## Konsequenzen
- Jobs auf verschiedenen Karten laufen parallel. Ein Bench-Lauf auf der RTX 2070 wartet nicht mehr auf die GTX 1060. Rechner mit einer Karte verhalten sich wie bisher, nur der Dateiname des Locks ändert sich.
- Fehlercodes und `gpu_lock_wait_s` bleiben unverändert.
- Beim Umstieg sperrt ein Prozess mit altem Code oder altem Image noch `gpu.lock`. Deshalb nach dem Merge die Images neu bauen (GPU-Prüfung Stufe (a)) und keine alten Läufe parallel weiterlaufen lassen.
- Pro GPU-Stufe gibt es einen zusätzlichen `nvidia-smi`-Aufruf (Timeout 10 s) vor dem Lock.
- Die Freigaberegel für die RTX 2070 SUPER (ADR-0010) gilt weiter. Das Lock verhindert keine Nutzung durch andere Projekte auf derselben Karte, und die Bench prüft weiterhin vorher mit `nvidia-smi`, ob die Karte frei ist.
- Lizenz: keine neue Abhängigkeit (`nvidia-smi` gehört zur NVIDIA-Treiber-Laufzeit, die erlaubt ist). VRAM: unverändert, das Budget gilt pro Karte und Prozess.
