// SPDX-License-Identifier: AGPL-3.0-or-later
// In-memory fake of the chunked flight upload (KAN-30), same protocol as src/dronescan/server:
// POST /api/scans/{id}/flights with Upload-Id + Content-Range, GET/DELETE …/uploads/{id}.
// Used by the Vitest unit tests and the Playwright test (page.route).

export interface FakeFlight {
  id: string;
  source_name: string;
  width: number;
  height: number;
  display_width: number;
  display_height: number;
  rotation: number;
  fps: number;
  duration_s: number;
  codec: string;
  sha256: string;
  added: string;
}

export interface FakeRequest {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: Uint8Array | null;
}

export interface FakeResponse {
  status: number;
  headers: Record<string, string>;
  json: unknown;
}

interface Part {
  scanId: string;
  filename: string;
  total: number;
  size: number; // bytes stored (the content itself is not needed)
  pending?: boolean; // complete, waits for the scan's running job (KAN-90)
}

/** Server state; ``failNext`` lets a test drop chunk requests or keep only a prefix. */
export class FakeUploadServer {
  readonly parts = new Map<string, Part>();
  readonly done = new Map<string, { flight: FakeFlight; total: number }>();
  /** Per upcoming final chunk: true stores the flight but loses the 201 answer. */
  loseFinalAnswer = false;
  readonly flights: FakeFlight[] = [];
  readonly scans = [{ id: "wohnung-eg", name: "Wohnung EG", created: "2026-12-04T10:00:00Z", flights: 0 }];
  readonly chunkLog: string[] = [];
  /** Per upcoming chunk: "drop" fails before storing, a number keeps that many bytes then fails. */
  failNext: ("ok" | "drop" | number)[] = [];
  /** Scans with a running job: complete uploads into them stay pending (KAN-90). */
  readonly busyScans = new Set<string>();

  /** The job of ``scanId`` ends: its pending uploads become flights. */
  finishJob(scanId: string): void {
    this.busyScans.delete(scanId);
    for (const [id, part] of this.parts) {
      if (part.scanId === scanId && part.pending) {
        this.parts.delete(id);
        this.done.set(id, { flight: this.addFlight(part.filename), total: part.total });
      }
    }
  }

  handle(req: FakeRequest): FakeResponse | "network-error" {
    const url = new URL(req.url, "http://127.0.0.1");
    const path = url.pathname;
    if (req.method === "GET" && path === "/api/scans") return ok(this.scans);
    if (req.method === "POST" && path === "/api/scans") {
      const name = (JSON.parse(new TextDecoder().decode(req.body ?? new Uint8Array())) as { name: string }).name;
      const scan = { id: name.toLowerCase().replace(/[^a-z0-9]+/g, "-"), name, created: "2026-12-04T11:00:00Z", flights: 0 };
      this.scans.push(scan);
      return { status: 201, headers: {}, json: { ...scan, flights: [] } };
    }
    const flights = path.match(/^\/api\/scans\/([^/]+)\/flights$/);
    if (flights && req.method === "GET") return ok(this.flights);
    if (flights && req.method === "POST") return this.chunk(req, url, decodeURIComponent(flights[1] ?? ""));
    const upload = path.match(/^\/api\/scans\/([^/]+)\/uploads\/([^/]+)$/);
    if (upload) {
      const id = decodeURIComponent(upload[2] ?? "");
      const finished = this.done.get(id);
      if (finished && req.method === "GET") {
        const { flight, total } = finished;
        return ok({ upload_id: id, filename: flight.source_name, offset: total, total, flight });
      }
      const part = this.parts.get(id);
      if (!part) return error(404, "server.upload_not_found");
      if (req.method === "DELETE") {
        this.parts.delete(id);
        return { status: 204, headers: {}, json: null };
      }
      return ok({ upload_id: id, filename: part.filename, offset: part.size, total: part.total, pending: part.pending ?? false });
    }
    return error(404, "server.scan_not_found");
  }

  private chunk(req: FakeRequest, url: URL, scanId: string): FakeResponse | "network-error" {
    const id = req.headers["upload-id"] ?? "";
    const range = (req.headers["content-range"] ?? "").match(/^bytes (\d+)-(\d+)\/(\d+)$/);
    const filename = url.searchParams.get("filename") ?? "";
    if (!/^[a-z0-9][a-z0-9-]{7,63}$/.test(id) || !range) return error(422, "server.invalid_request");
    const [first, last, total] = [Number(range[1]), Number(range[2]), Number(range[3])];
    this.chunkLog.push(`${first}-${last}/${total}`);
    const part = this.parts.get(id) ?? { scanId, filename, total, size: 0 };
    if (first !== part.size) {
      return { ...error(409, "server.upload_offset_mismatch"), headers: { "upload-offset": String(part.size) } };
    }
    this.parts.set(id, part);
    const received = req.body?.length ?? 0;
    const failure = this.failNext.shift();
    if (failure === "drop") return "network-error";
    if (typeof failure === "number") {
      part.size += Math.min(failure, received);
      return "network-error";
    }
    if (received !== last - first + 1) return error(422, "server.invalid_request");
    part.size += received;
    if (part.size < total) {
      return { status: 202, headers: {}, json: { upload_id: id, filename, offset: part.size, total } };
    }
    if (this.busyScans.has(scanId)) {
      part.pending = true;
      return { status: 202, headers: {}, json: { upload_id: id, filename, offset: total, total, pending: true } };
    }
    this.parts.delete(id);
    const flight = this.addFlight(filename);
    this.done.set(id, { flight, total });
    if (this.loseFinalAnswer) {
      this.loseFinalAnswer = false;
      return "network-error";
    }
    return { status: 201, headers: {}, json: flight };
  }

  private addFlight(filename: string): FakeFlight {
    const flight: FakeFlight = {
      id: `f${String(this.flights.length + 1).padStart(2, "0")}`,
      source_name: filename,
      width: 3840,
      height: 2160,
      display_width: 3840,
      display_height: 2160,
      rotation: 0,
      fps: 29.97,
      duration_s: 133.4,
      codec: "h264",
      sha256: "0".repeat(64),
      added: "2026-12-04T12:00:00Z",
    };
    this.flights.push(flight);
    return flight;
  }
}

function ok(json: unknown): FakeResponse {
  return { status: 200, headers: {}, json };
}

function error(status: number, code: string): FakeResponse {
  return { status, headers: {}, json: { code, cause: `Ursache ${code}.`, hints: [`Abhilfe: ${code}.`] } };
}
