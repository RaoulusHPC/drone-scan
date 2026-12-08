// SPDX-License-Identifier: AGPL-3.0-or-later
// Source code notice (KAN-74, AGPL-3.0 section 13). The values are baked in at build time (see
// vite.config.ts); the link is only a link and is never fetched, so the viewer stays offline.

export interface BuildInfo {
  readonly sourceUrl: string;
  readonly version: string;
  readonly commit: string | null;
}

export const LICENSE_ID = "AGPL-3.0-or-later";
export const LICENSE_NAME = "GNU Affero General Public License, Version 3 oder neuer";
export const DEFAULT_SOURCE_URL = "https://github.com/RaoulusHPC/drone-scan";

export interface AboutView {
  readonly summary: string;
  readonly licenseText: string;
  readonly versionText: string;
  readonly linkText: string;
  readonly href: string;
}

/** Accept only http(s) links; anything else falls back to the public repository. */
export function safeSourceUrl(url: string): string {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : DEFAULT_SOURCE_URL;
  } catch {
    return DEFAULT_SOURCE_URL;
  }
}

/** Content hash of the running bundle (Vite names it assets/main-<hash>.js), so a report shows
 *  which build ran even without a commit (KAN-95: was an old version cached?); null in dev. */
export function bundleId(moduleUrl: string): string | null {
  // Vite's hash: 8 characters of [A-Za-z0-9_-], e.g. main-Bu_OhD-f.js
  const match = /-([A-Za-z0-9_-]{8})\.js(?:\?.*)?$/.exec(moduleUrl);
  return match ? (match[1] as string) : null;
}

export function aboutView(info: BuildInfo): AboutView {
  const commit = info.commit ? `, Commit ${info.commit.slice(0, 12)}` : "";
  return {
    summary: "Über / Quellcode",
    licenseText: `drone-scan steht unter der ${LICENSE_NAME} (${LICENSE_ID}).`,
    versionText: `Version ${info.version}${commit}`,
    linkText: "Quellcode ansehen",
    href: safeSourceUrl(info.sourceUrl),
  };
}
