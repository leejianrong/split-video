IMAGE := split-video
PORT  ?= 8765
DIR   ?= $(PWD)

.PHONY: help build dev test fetch-model frontend frontend-dev api-client test-quick openapi schemas errors

.DEFAULT_GOAL := help

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

build: ## Build the Docker image
	docker build -t $(IMAGE) .

fetch-model: ## Download the YAMNet model for local (non-Docker) dev; the Docker build fetches it itself
	uv run --with kagglehub python scripts/fetch_yamnet_model.py

dev: ## Build and run the visual editor in Docker via Compose (override with DIR=./videos PORT=9000)
	DIR="$(DIR)" PORT=$(PORT) HOST_UID=$$(id -u) HOST_GID=$$(id -g) \
		docker compose run --rm --build --service-ports editor

frontend: ## Build the Svelte app into src/split_video/editor/static_app (served at /app/)
	cd frontend && npm ci && npm run build

frontend-dev: ## Vite dev server on :5173, proxying /api to `split-video edit` on :8765
	cd frontend && npm run dev

api-client: ## Regenerate the TypeScript API client from openapi.json (run after `make openapi`)
	cd frontend && npm run api:generate

test: ## Run the test suite locally via uv
	uv run pytest

QUICK_SURFACES := $(addprefix tests/integration/test_,api_versioning agent_guide_surfaces ops_surfaces cleanup_surfaces condensed_plan_surfaces mcp_server)

test-quick: ## Fast edit-loop tests: unit tests minus the slow files, plus surface smoke (about 1 minute on a quiet machine)
	uv run pytest tests/unit $(addsuffix .py,$(QUICK_SURFACES)) -m "not slow" -q

openapi: ## Regenerate openapi.json (the committed /api/v1 schema)
	uv run python scripts/export_openapi.py

schemas: ## Regenerate docs/schemas/*.schema.json (the published edit plan and edit ops schemas)
	uv run python scripts/export_edit_plan_schema.py
	uv run python scripts/export_edit_ops_schema.py

errors: ## Regenerate docs/errors.md (the error catalogue, generated from the registry)
	uv run python scripts/export_error_catalogue.py
