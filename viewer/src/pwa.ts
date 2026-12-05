// SPDX-License-Identifier: AGPL-3.0-or-later
// Registers the service worker (KAN-54). Browsers allow it only in a secure context: HTTPS from
// `drone-scan serve --lan`, or localhost on the server machine itself (browsers treat loopback as
// secure). Over plain HTTP in the LAN nothing is registered.

export interface ServiceWorkerHost {
  readonly isSecureContext: boolean;
  readonly navigator: { readonly serviceWorker?: { register(url: string, options: { scope: string }): Promise<unknown> } };
}

/** True if registration was started; failures are ignored (the app works without it). */
export function registerServiceWorker(host: ServiceWorkerHost, enabled: boolean): boolean {
  const container = host.navigator.serviceWorker;
  if (!enabled || !host.isSecureContext || !container) return false;
  container.register("./sw.js", { scope: "./" }).catch(() => undefined);
  return true;
}

/** The pairing QR code is offered only on the server machine itself (ADR-0013). */
export function pairingAvailable(health: { lan?: unknown }, hostname: string): boolean {
  const host = hostname.replace(/^\[|\]$/g, "");
  return health.lan === true && (host === "localhost" || host === "::1" || /^127\./.test(host));
}

/** Image source for the server's inline SVG (as an image: no markup enters the page). */
export function svgImageSource(svg: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

/** "Gültig bis 14:05 Uhr" for an ISO time. */
export function expiryText(iso: string): string {
  const time = new Date(iso).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
  return `Einmalig gültig bis ${time} Uhr.`;
}
