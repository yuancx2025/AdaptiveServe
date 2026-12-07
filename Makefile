# AdaptiveServe developer commands. Needs uv (https://docs.astral.sh/uv/).
UV ?= uv

.PHONY: sync test lint fmt smoke run-mock run-gateway

sync: ## create .venv with runtime + dev deps
	$(UV) sync

# PYTHONASYNCIODEBUG=1 makes the test servers report any callback that holds
# the event loop for >100 ms; tests/conftest.py turns that into a failure.
test: ## unit + e2e tests (must pass before any commit)
	PYTHONASYNCIODEBUG=1 $(UV) run pytest -q

lint: ## ruff lint everywhere, format check on the request-path code
	$(UV) run ruff check .
	$(UV) run ruff format --check gateway mockworker tests

fmt: ## apply ruff fixes and formatting to the request-path code
	$(UV) run ruff check --fix .
	$(UV) run ruff format gateway mockworker tests

smoke: ## stream one request through gateway -> mockworker
	scripts/smoke.sh

run-mock: ## mock worker on :8000
	$(UV) run python -m mockworker --listen 127.0.0.1:8000 --ttft 200ms --itl 20ms

run-gateway: ## gateway on :8080 in front of :8000
	$(UV) run python -m gateway --listen 127.0.0.1:8080 --upstream http://127.0.0.1:8000
