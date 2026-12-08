# drone-scan – identical commands for the PO and Claude Code (CLAUDE.md, "Stack & Befehle").
# Recipes must be indented with tabs.

UV ?= uv
VRAM_LIMIT_GB ?= 5.0
# GPU tests run on the GTX 1060 only; the RTX 2070 SUPER (index 1) needs the PO's consent (CLAUDE.md).
GPU_DEVICES ?= 0
# make bench GPU=1: RTX 2070 SUPER, only when free (PO approval until revoked, KAN-27)
GPU ?= $(GPU_DEVICES)

.DEFAULT_GOAL := help
.PHONY: help setup lint format typecheck test license-gate check test-gpu test-sitl docker-check smoke bench viewer-install viewer-check viewer-dev viewer-build viewer-serve viewer-e2e

help: ## Show available targets
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-12s %s\n", $$1, $$2}'

setup: ## Create Python 3.12 env (uv.lock), install pre-commit hooks
	$(UV) sync --locked
	$(UV) run pre-commit install
	@if command -v git-lfs >/dev/null 2>&1; then \
		git lfs install --local || echo "Hinweis: 'git lfs install --local' ist fehlgeschlagen (vermutlich existiert bereits ein Git-Hook, z. B. pre-push). Setup wird fortgesetzt; Beispielclips in data/samples/ ggf. manuell prüfen." >&2; \
	else \
		echo "Hinweis: git-lfs ist nicht installiert – Beispielclips in data/samples/ werden ohne LFS gespeichert. Abhilfe: sudo apt install git-lfs, danach make setup erneut ausführen. Setup wird fortgesetzt." >&2; \
	fi
	$(MAKE) viewer-install
	$(MAKE) viewer-build
	@mkdir -p workspace data
	@mkdir -p "$${DRONESCAN_GPU_LOCK_DIR:-$${XDG_STATE_HOME:-$$HOME/.local/state}/drone-scan}"  # GPU lock dir, mounted into the containers (KAN-80)
	@if [ -f docker-compose.yml ] || [ -f compose.yaml ]; then docker compose build; else echo "Docker-Compose-Datei fehlt noch (KAN-18) – docker build übersprungen"; fi

lint: ## ruff lint + format check
	$(UV) run ruff check src tests
	$(UV) run ruff format --check src tests

format: ## Apply ruff fixes and formatting
	$(UV) run ruff check --fix src tests
	$(UV) run ruff format src tests

typecheck: ## mypy --strict
	$(UV) run mypy

test: ## CPU tests (no gpu, no bench)
	$(UV) run pytest -m "not gpu and not bench"

license-gate: ## Check dependency, npm and model licenses (licenses/*.yaml, models.lock)
	$(UV) run python -m dronescan.common.licenses .

check: lint typecheck test viewer-check license-gate ## Run before every PR: lint, types, CPU + viewer tests, licenses

test-gpu: ## GPU tests on the GTX 1060 with VRAM limit (GiB): host (docker/COLMAP) + worker container (PyTorch)
	@mkdir -p workspace data
	@mkdir -p "$${DRONESCAN_GPU_LOCK_DIR:-$${XDG_STATE_HOME:-$$HOME/.local/state}/drone-scan}"  # GPU lock dir, mounted into the containers (KAN-80)
	@# 1) host: tests that drive containers (COLMAP, worker images). Exit 5 = none collected.
	CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=$(GPU_DEVICES) DRONESCAN_GPU_DEVICE=$(GPU_DEVICES) \
		DRONESCAN_VRAM_LIMIT_GB=$(VRAM_LIMIT_GB) $(UV) run pytest -m "gpu and not torch" || [ $$? -eq 5 ]
	@# 2) worker-test container: PyTorch/gsplat tests on the repo source (no PyTorch on the host,
	@#    KAN-41). A skipped PyTorch test fails there. Image: docker compose --profile test build
	@docker image inspect drone-scan/worker-test:0.1.0 >/dev/null 2>&1 || { \
		echo "Image drone-scan/worker-test:0.1.0 fehlt. Abhilfe: docker compose --profile test build worker-test" >&2; exit 1; }
	DRONESCAN_GPU_DEVICE=$(GPU_DEVICES) DRONESCAN_VRAM_LIMIT_GB=$(VRAM_LIMIT_GB) \
		docker compose run --rm -T worker-test

test-sitl: ## Flight tests against ArduPilot SITL (needs the SITL container, M5)
	@# pytest exit code 5 = no tests collected (no SITL tests yet) -> not a failure
	DRONESCAN_SITL=1 $(UV) run pytest -m sitl || [ $$? -eq 5 ]

docker-check: ## GPU visible in the worker container? (expects e.g. (6, 1) on the GTX 1060)
	@# create the bind-mount directories as the current user (Docker would create them as root)
	@mkdir -p workspace data
	@mkdir -p "$${DRONESCAN_GPU_LOCK_DIR:-$${XDG_STATE_HOME:-$$HOME/.local/state}/drone-scan}"  # GPU lock dir, mounted into the containers (KAN-80)
	docker compose run --rm worker python -W always -c \
		"import torch; print(torch.__version__, torch.cuda.get_device_name(0), torch.cuda.get_device_capability())"

smoke: ## Pipeline on data/samples/kurz.mp4 (poses + mini splat), GTX 1060
	CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=$(GPU_DEVICES) DRONESCAN_GPU_DEVICE=$(GPU_DEVICES) \
		DRONESCAN_VRAM_LIMIT_GB=$(VRAM_LIMIT_GB) $(UV) run python -m dronescan.common.smoke

bench: ## Benchmarks on reference rooms (KAN-27): GPU=1 uses the RTX 2070 SUPER (PO approval), ROOMS=a,b, PROFILE=preview_6gb, EVAL_AT=3000,5000, ITERATIONS=n, GAUSSIANS=n, VARIANTS=sh1,sh3 (phone scenes, KAN-96), WORKER_IMAGE=tag (branch build, never the shared tag), KEEP=1 keeps the scans
	@mkdir -p workspace/bench
	CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=$(GPU) DRONESCAN_GPU_DEVICE=$(GPU) \
		DRONESCAN_VRAM_LIMIT_GB=$(VRAM_LIMIT_GB) $(if $(WORKER_IMAGE),DRONESCAN_WORKER_IMAGE=$(WORKER_IMAGE)) \
		$(UV) run python -m dronescan.common.bench \
		$(if $(ROOMS),--rooms $(ROOMS)) $(if $(PROFILE),--profile $(PROFILE)) $(if $(EVAL_AT),--eval-at $(EVAL_AT)) $(if $(ITERATIONS),--iterations $(ITERATIONS)) \
		$(if $(GAUSSIANS),--gaussians $(GAUSSIANS)) $(if $(VARIANTS),--variants $(VARIANTS)) $(if $(KEEP),--keep)

# Viewer (KAN-43): pnpm runs locally if installed, otherwise in the official Node image (tools/pnpm.sh).
# Images are pinned by digest and only pulled, never pushed (PM condition KAN-43).
NODE_IMAGE ?= node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb
PLAYWRIGHT_IMAGE ?= mcr.microsoft.com/playwright:v1.65.1-noble@sha256:1507cbfc550a63a6b7396791ca4f00df17beb56342d2447b3f106c306f525579
PNPM ?= DRONESCAN_NODE_IMAGE=$(NODE_IMAGE) tools/pnpm.sh
VIEWER_PORT ?= 5173

viewer-install: ## Install the viewer's npm packages (pnpm-lock.yaml, needed by the license gate)
	$(PNPM) install --frozen-lockfile

viewer-check: ## Viewer: TypeScript check + Vitest
	@[ -d viewer/node_modules ] || { echo "viewer/node_modules fehlt. Abhilfe: make viewer-install" >&2; exit 1; }
	$(PNPM) exec tsc --noEmit
	$(PNPM) exec vitest run

viewer-dev: ## Vite dev server for viewer/ (SCAN=workspace/<id> serves that scan under /scan/; API=http://127.0.0.1:8765 forwards /api to `drone-scan serve`, upload page: /upload.html)
	PORT=$(VIEWER_PORT) $(PNPM) exec vite

viewer-build: ## Static viewer bundle in viewer/dist/ (installs missing packages first)
	@[ -d viewer/node_modules ] || $(MAKE) viewer-install
	@# the Node container has no git: the commit comes from the host (report and about panel, KAN-95)
	SOURCE_COMMIT=$${SOURCE_COMMIT:-$$(git rev-parse HEAD 2>/dev/null)} $(PNPM) run build

viewer-serve: viewer-build ## LAN server for phone measurements (Q-7): only scans of data/samples/kurz.mp4, never private scans
	@echo "Achtung: viewer/dist/ und SCAN=$(SCAN) sind jetzt im ganzen LAN erreichbar (Port 4173)." \
		"Nur Szenen aus data/samples/kurz.mp4 verwenden, keine privaten Scans. Beenden mit Strg+C." >&2
	BIND=0.0.0.0 PORT=4173 $(PNPM) exec vite preview

viewer-e2e: ## Playwright smoke tests (Chromium with software WebGL; runs in the Playwright image without local pnpm)
	@# the node image has no browsers: without a local pnpm use the official Playwright image
	@if command -v pnpm >/dev/null 2>&1; then $(PNPM) exec playwright test; else \
		CI=1 DRONESCAN_NODE_IMAGE=$(PLAYWRIGHT_IMAGE) tools/pnpm.sh exec playwright test; fi
