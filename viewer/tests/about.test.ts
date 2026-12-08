// SPDX-License-Identifier: AGPL-3.0-or-later
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { DEFAULT_SOURCE_URL, aboutView, bundleId, safeSourceUrl } from "../src/about";

describe("source code notice (KAN-74)", () => {
  it("shows licence, version and the configured link", () => {
    /** Given build info with a commit, When the view is built, Then licence, version and link are in German. */
    const view = aboutView({ sourceUrl: "https://example.test/fork", version: "0.1.0", commit: "0123456789abcdef" });
    expect(view.licenseText).toContain("AGPL-3.0-or-later");
    expect(view.versionText).toBe("Version 0.1.0, Commit 0123456789ab");
    expect(view.href).toBe("https://example.test/fork");
    expect(view.summary).toContain("Quellcode");
  });

  it("names the running bundle (KAN-95: which build did the phone run?)", () => {
    expect(bundleId("https://192.168.1.5:8765/assets/main-a5yG6xSF.js")).toBe("a5yG6xSF");
    expect(bundleId("https://192.168.1.5:8765/assets/main-Bu_OhD-f.js")).toBe("Bu_OhD-f");
    expect(bundleId("http://127.0.0.1:5173/src/main.ts")).toBeNull(); // dev server
  });

  it("omits the commit when unknown", () => {
    expect(aboutView({ sourceUrl: DEFAULT_SOURCE_URL, version: "0.1.0", commit: null }).versionText).toBe("Version 0.1.0");
  });

  it("falls back to the public repository for unusable links", () => {
    expect(safeSourceUrl("javascript:alert(1)")).toBe(DEFAULT_SOURCE_URL);
    expect(safeSourceUrl("not a url")).toBe(DEFAULT_SOURCE_URL);
    expect(safeSourceUrl("")).toBe(DEFAULT_SOURCE_URL);
  });

  it("is present in the page as a link", () => {
    /** Given index.html, Then the about section with the source link exists without script. */
    const html = readFileSync(new URL("../index.html", import.meta.url), "utf-8");
    expect(html).toContain('id="about"');
    expect(html).toMatch(/<a id="source-link"[^>]*href="https:\/\/github\.com\/RaoulusHPC\/drone-scan"/);
  });
});
