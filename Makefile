# AdaptiveServe developer commands. Needs uv (https://docs.astral.sh/uv/).
UV ?= uv

.PHONY: sync test lint fmt smoke run-mock run-gateway dashboard observe observe-check observe-test observe-down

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

COMPOSE = docker compose -f deploy/compose/compose.yaml

dashboard: ## write the Grafana dashboard from its Python source
	$(UV) run python deploy/compose/grafana/dashboard.py

observe: ## mock replicas, gateway, load, Prometheus and Grafana (needs Docker)
	$(COMPOSE) up --build --detach --wait
	@echo "dashboard: http://127.0.0.1:$${GRAFANA_PORT:-3000}   (mock data; stop with: make observe-down)"

observe-check: ## fail if any dashboard query returns nothing
	$(UV) run python deploy/compose/check.py --prometheus http://127.0.0.1:$${PROMETHEUS_PORT:-9090}

observe-test: ## the dashboard's queries on made-up series with known answers
	$(UV) run python deploy/compose/query_tests.py

observe-down: ## stop the stack and delete its data
	$(COMPOSE) down --volumes

# A run that is over, in a second Grafana that can stay open beside `make observe`.
.PHONY: observe-run observe-replay observe-run-down
COMPOSE_RUN = docker compose -f deploy/compose/compose.run.yaml
REPLAY = runs/replay-$(notdir $(RUN:/=))

observe-run: ## open a copy of a job's Prometheus recording: make observe-run RUN=runs/<run>
	@test -d "$(RUN)/prometheus" || { echo "usage: make observe-run RUN=<a run with a prometheus/ directory>" >&2; exit 1; }
	RECORDING="$$(cd "$(RUN)/prometheus" && pwd)" $(COMPOSE_RUN) up --force-recreate --detach --wait
	@awk -F, 'NR == 2 { from = $$1 } { to = $$1 } END { printf "http://127.0.0.1:%s/d/adaptiveserve?from=%.0f&to=%.0f\n", \
	  port, from * 1000, to * 1000 }' port=$${GRAFANA_PORT:-3001} "$(RUN)/route-samples.csv"

observe-replay: ## REPLAY a run that was not recorded: make observe-replay RUN=experiments/raw/w4-main-principal
	mkdir -p "$(REPLAY)/prometheus"
	$(UV) run python -m benchmarks.replay_metrics "$(RUN)" --out "$(REPLAY)/prometheus/replay.om"
	cp "$(RUN)/route-samples.csv" "$(REPLAY)/"
	@$(MAKE) --no-print-directory observe-run RUN="$(REPLAY)"
	@echo "This is a REPLAY: request times are the client's, on a fitted clock."

observe-run-down: ## stop that Grafana and delete its copy of the data
	RECORDING=/ $(COMPOSE_RUN) down --volumes
