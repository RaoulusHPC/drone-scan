// SPDX-License-Identifier: AGPL-3.0-or-later
import type { BuildInfo } from "./about";

declare global {
  /** Injected by vite.config.ts (`define`). */
  const __BUILD_INFO__: BuildInfo;
}
