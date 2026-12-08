#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Run pnpm for viewer/ (KAN-43): the local pnpm if installed, otherwise the official Node image.
# The container runs as the current user so node_modules/ and dist/ stay owned by you; corepack
# and the pnpm store are cached in ~/.cache/drone-scan/node. PORT (if set) is the dev/preview
# server port; it listens on BIND (default 127.0.0.1, BIND=0.0.0.0 opens it for a phone in the LAN).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VIEWER="$ROOT/viewer"
# pinned in the Makefile (NODE_IMAGE); the same digest serves as default for direct calls
NODE_IMAGE="${DRONESCAN_NODE_IMAGE:-node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb}"

BIND="${BIND:-127.0.0.1}"
if [ -n "${SCAN:-}" ]; then
	# the dev/preview server serves this scan directory under /scan/ (viewer/vite.config.ts)
	if [ ! -d "$SCAN" ]; then
		echo "Scan-Ordner '$SCAN' nicht gefunden. Abhilfe: SCAN=workspace/<id> auf einen" \
			"vorhandenen Scan setzen (mit compress/scene.spz)." >&2
		exit 10
	fi
	SCAN="$(cd "$SCAN" && pwd)"
	export SCAN
fi
if [ -n "${API:-}" ]; then
	# /api proxy to `drone-scan serve` (KAN-30): loopback only until KAN-54 (HTTPS in the LAN)
	case "$BIND" in
	127.* | localhost | ::1) ;;
	*)
		echo "API=… (Proxy zur drone-scan-API) geht nur mit BIND=127.0.0.1: die API ist bis KAN-54" \
			"nicht für das LAN freigegeben. Abhilfe: BIND weglassen oder API weglassen." >&2
		exit 2
		;;
	esac
fi
if command -v pnpm >/dev/null 2>&1; then
	cd "$VIEWER"
	export HOST="$BIND"
	exec pnpm "$@"
fi

if ! command -v docker >/dev/null 2>&1; then
	echo "Weder pnpm noch docker gefunden. Abhilfe: Node 22 + pnpm installieren" \
		"(corepack enable) oder Docker einrichten." >&2
	exit 1
fi

CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/drone-scan/node"
mkdir -p "$CACHE"
args=(--rm -i -u "$(id -u):$(id -g)" -e HOME=/cache -e COREPACK_HOME=/cache/corepack
	-e COREPACK_ENABLE_DOWNLOAD_PROMPT=0 -e npm_config_store_dir=/cache/pnpm-store
	-e CI="${CI:-}" -e SOURCE_COMMIT="${SOURCE_COMMIT:-}" -e SOURCE_URL="${SOURCE_URL:-}"
	-v "$CACHE:/cache" -v "$ROOT:$ROOT" -w "$VIEWER")
[ -t 0 ] && args+=(-t)
if [ -n "${API:-}" ]; then
	# the API listens on the host's loopback: share the host network, Vite binds to BIND itself
	args+=(--network host -e "API=$API" -e "HOST=$BIND")
	[ -n "${PORT:-}" ] && args+=(-e "PORT=$PORT")
elif [ -n "${PORT:-}" ]; then
	args+=(-e "PORT=$PORT" -e HOST=0.0.0.0 -p "$BIND:$PORT:$PORT")
fi
if [ -n "${SCAN:-}" ]; then
	args+=(-e "SCAN=$SCAN" -v "$SCAN:$SCAN:ro")
fi
# corepack picks the pnpm version from package.json ("packageManager"); images without corepack
# (e.g. the Playwright image) fetch exactly that version via npx
# shellcheck disable=SC2016
exec docker run "${args[@]}" "$NODE_IMAGE" sh -c 'if command -v corepack >/dev/null; then
	exec corepack pnpm "$@"; fi
	exec npx --yes "$(node -p "require(\"./package.json\").packageManager")" "$@"' pnpm "$@"
