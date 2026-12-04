// SPDX-License-Identifier: AGPL-3.0-or-later
// Loading indicator and user-facing messages (KAN-43). German UI texts: cause plus remedy.

const MB = 1024 * 1024;
const number = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1, minimumFractionDigits: 1 });

/** "Szene wird geladen … 42 % (12,3 von 29,1 MB)"; without total only the loaded size. */
export function progressText(loaded: number, total: number | null): string {
  if (total && total > 0) {
    const percent = Math.min(100, Math.floor((loaded / total) * 100));
    return `Szene wird geladen … ${percent} % (${number.format(loaded / MB)} von ${number.format(total / MB)} MB)`;
  }
  return `Szene wird geladen … ${number.format(loaded / MB)} MB`;
}

/** 0..1 for the progress bar, null if the size is unknown (indeterminate bar). */
export function progressFraction(loaded: number, total: number | null): number | null {
  return total && total > 0 ? Math.min(1, loaded / total) : null;
}

export const WEBGL2_MISSING =
  "Dieser Browser unterstützt kein WebGL2, das für die 3D-Begehung nötig ist. Abhilfe: einen " +
  "aktuellen Browser verwenden (z. B. Chrome, Vanadium, Firefox oder Safari ab Version 15) und " +
  "in den Einstellungen die Hardwarebeschleunigung einschalten.";

export const NO_SCENE =
  "Keine Szene gefunden. Abhilfe: die Datei scene.spz aus dem Ordner compress/ des Scans " +
  "hierher ziehen oder auswählen (optional zusätzlich ingest/manifest.json für die " +
  "Qualitätsampel).";

export function loadFailed(detail: string): string {
  return (
    `Die Szene konnte nicht geladen werden (${detail}). Abhilfe: prüfen, ob die Stufe ` +
    "„compress“ des Scans fertig ist (drone-scan compress --scan <Scan>), und die Seite neu laden."
  );
}

export const FOREIGN_URL =
  "Die angegebene Szenen- oder Qualitätsadresse liegt auf einem anderen Server und wird nicht " +
  "geladen (der Viewer arbeitet offline). Abhilfe: eine relative Adresse verwenden, z. B. " +
  "?scene=scan/compress/scene.spz, oder die Datei hierher ziehen.";
