// SPDX-License-Identifier: AGPL-3.0-or-later
// Minimal SPZ v2 writer for test scenes (same layout as dronescan.export.spz, SH degree 0).
// Input positions are already RUB/y-up (the viewer's frame).

import { gzipSync } from "node:zlib";

const MAGIC = 0x5053474e;
const FRACTIONAL_BITS = 12;

/** Splats at `positions` (x, y, z, ...) with one colour per splat, ~2 cm, opaque. */
export function encodeSpz(positions: Float32Array, rgb: (i: number) => [number, number, number]): Buffer {
  const n = positions.length / 3;
  const header = Buffer.alloc(16);
  header.writeUInt32LE(MAGIC, 0);
  header.writeUInt32LE(2, 4);
  header.writeUInt32LE(n, 8);
  header.writeUInt8(0, 12); // SH degree
  header.writeUInt8(FRACTIONAL_BITS, 13);
  const pos = Buffer.alloc(n * 9);
  for (let i = 0; i < n * 3; i++) {
    const fixed = Math.round((positions[i] as number) * (1 << FRACTIONAL_BITS)) & 0xffffff;
    pos.writeUInt8(fixed & 0xff, 3 * i);
    pos.writeUInt8((fixed >> 8) & 0xff, 3 * i + 1);
    pos.writeUInt8((fixed >> 16) & 0xff, 3 * i + 2);
  }
  const alpha = Buffer.alloc(n, 240);
  const colors = Buffer.alloc(n * 3);
  for (let i = 0; i < n; i++) colors.set(rgb(i), 3 * i);
  const scale = Math.round((Math.log(0.02) + 10) * 16);
  const scales = Buffer.alloc(n * 3, scale);
  const rotations = Buffer.alloc(n * 3, 128); // identity quaternion (x = y = z = 0, w = 1)
  return gzipSync(Buffer.concat([header, pos, alpha, colors, scales, rotations]), { level: 9 });
}
