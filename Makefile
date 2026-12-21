.PHONY: install up down obs-up obs-down host-metrics-up host-metrics-down pgbouncer-up pgbouncer-down migrate revision admin seed run worker scheduler test check audit

install:
	uv sync
	uv run pre-commit install

up:
	docker compose up -d --wait

# Profile services are ignored by a plain `down`, so name every profile.
down:
	docker compose --profile "*" down

obs-up:
	docker compose --profile observability up -d --wait

# Keeps postgres and redis running; `make down` removes everything, profile services included.
obs-down:
	docker compose rm --stop --force --volumes otel-collector tempo loki prometheus grafana

# The exporters need Prometheus and Grafana, so both profiles start. Linux hosts only (see compose.yaml).
host-metrics-up:
	docker compose --profile observability --profile host-metrics up -d --wait

# Keeps the observability stack running.
host-metrics-down:
	docker compose rm --stop --force --volumes node-exporter cadvisor

# Optional, see docs/architecture/database.md: afterwards point DATABASE__URL at port 6432
# and DATABASE__MIGRATION_URL at 5432, or `make migrate` goes through the pooler too.
pgbouncer-up:
	docker compose --profile pgbouncer up -d --wait pgbouncer

# Keeps postgres and redis running.
pgbouncer-down:
	docker compose rm --stop --force --volumes pgbouncer

migrate:
	uv run alembic upgrade head

revision:
	uv run alembic revision --autogenerate -m "$(m)"

admin:
	uv run python -m ecommerce.cli create-admin "$(email)"

seed:
	uv run python -m ecommerce.cli seed

# Linux: Prometheus reaches the host at the docker0 address (`docker network inspect bridge`), so use
# `make run BIND_HOST=172.17.0.1`; 0.0.0.0 also works but exposes the dev server and /metrics to the LAN.
BIND_HOST ?= 127.0.0.1
# Must match the APP_PORT compose got: make does not read .env, so pass it here too.
APP_PORT ?= 8000

run:
	uv run fastapi dev src/ecommerce/main.py --host $(BIND_HOST) --port $(APP_PORT)

worker:
	uv run taskiq worker ecommerce.core.tasks:broker ecommerce.modules.orders.tasks

# Run exactly one: every instance would publish each task.
scheduler:
	uv run taskiq scheduler ecommerce.core.tasks:scheduler ecommerce.modules.orders.tasks

test:
	uv run pytest --cov

check:
	uv run pre-commit run --all-files

# Runtime dependencies only (dev tools are covered by Dependabot alerts). `uv audit` is
# still experimental, so the version of pip-audit is pinned here.
audit:
	@req=$$(mktemp) && uv export --locked --no-dev --no-emit-project --quiet -o $$req \
		&& uvx pip-audit@2.10.1 --requirement $$req --no-deps --disable-pip; \
		status=$$?; rm -f $$req; exit $$status
