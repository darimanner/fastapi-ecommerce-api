from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

import yaml

ROOT = Path(__file__).parent.parent
COMPOSE = ROOT / "compose.yaml"
MAKEFILE = ROOT / "Makefile"
PROMETHEUS = ROOT / "observability" / "prometheus.yml"
OBSERVABILITY = {"otel-collector", "tempo", "loki", "prometheus", "grafana"}
HOST_METRICS = {"node-exporter", "cadvisor"}
PGBOUNCER = {"pgbouncer"}
READ_ONLY_MOUNT = re.compile(r"/\S*:/\S+:ro(,rslave)?")
# APP_PORT is not published by compose: `make run` listens on it, Prometheus scrapes it.
# The value is the port the container listens on.
PORT_VARIABLES = {
    "POSTGRES_PORT": 5432,
    "PGBOUNCER_PORT": 5432,
    "REDIS_PORT": 6379,
    "OTLP_PORT": 4318,
    "PROMETHEUS_PORT": 9090,
    "GRAFANA_PORT": 3000,
}
# Unlike the others it is not the container port: 6432 is PgBouncer's usual one and
# keeps it next to PostgreSQL's 5432 on the host.
DEFAULT_HOST_PORTS = {"PGBOUNCER_PORT": 6432}


def _services() -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = yaml.safe_load(COMPOSE.read_text())["services"]
    return services


def test_default_profile_runs_only_the_dependencies() -> None:
    default = {name for name, service in _services().items() if "profiles" not in service}

    assert default == {"postgres", "redis"}


def test_each_profile_holds_exactly_its_services() -> None:
    by_profile: dict[tuple[str, ...], set[str]] = {}
    for name, service in _services().items():
        by_profile.setdefault(tuple(service.get("profiles", ())), set()).add(name)

    assert by_profile == {
        (): {"postgres", "redis"},
        ("observability",): OBSERVABILITY,
        ("host-metrics",): HOST_METRICS,
        ("pgbouncer",): PGBOUNCER,
    }


def test_pgbouncer_pools_per_transaction_and_keeps_prepared_statements() -> None:
    pgbouncer = _services()["pgbouncer"]
    env = pgbouncer["environment"]

    assert env["POOL_MODE"] == "transaction"
    # asyncpg prepares statements per connection; at 0 PgBouncer stops tracking them
    # and half the requests fail (measured: 1652 of 3000).
    assert int(env["MAX_PREPARED_STATEMENTS"]) > 0
    assert pgbouncer["depends_on"]["postgres"]["condition"] == "service_healthy"


def test_host_metrics_exporters_publish_nothing_and_mount_read_only() -> None:
    services = _services()

    for name in HOST_METRICS:
        # Prometheus reaches them over the compose network; a port would expose the host.
        assert "ports" not in services[name], name
        # :ro protects the host's files, not the Docker API behind docker.sock.
        mounts = [str(volume) for volume in services[name]["volumes"]]
        assert mounts, name
        assert all(READ_ONLY_MOUNT.fullmatch(mount) for mount in mounts), name


def test_prometheus_finds_the_exporters_by_service_name() -> None:
    jobs = {
        job["job_name"]: job
        for job in yaml.safe_load(PROMETHEUS.read_text())["scrape_configs"]
    }

    # Names that do not resolve (profile off) give no targets, so no permanent DOWN rows.
    for name, port in {"node-exporter": 9100, "cadvisor": 8080}.items():
        (discovery,) = jobs[name]["dns_sd_configs"]
        assert discovery == {"names": [name], "type": "A", "port": port}
        assert "static_configs" not in jobs[name]


def test_compose_renders_with_every_profile() -> None:
    docker = shutil.which("docker")
    assert docker
    result = subprocess.run(  # noqa: S603
        [docker, "compose", "--profile", "*", "config", "--services"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    every_service = {"postgres", "redis"} | OBSERVABILITY | HOST_METRICS | PGBOUNCER
    assert set(result.stdout.split()) == every_service


def test_published_ports_are_loopback_only_and_movable_by_env() -> None:
    ports = [
        str(port) for service in _services().values() for port in service.get("ports", [])
    ]
    pattern = re.compile(r"127\.0\.0\.1:\$\{(\w+):-(\d+)\}:(\d+)")

    # Each default is the port the container listens on, so a plain `up` is unchanged.
    published = {}
    for port in ports:
        match = pattern.fullmatch(port)
        assert match, port
        name, default, container_port = match.groups()
        assert int(default) == DEFAULT_HOST_PORTS.get(name, int(container_port)), port
        published[name] = int(container_port)

    assert published == PORT_VARIABLES


def test_grafana_redirect_follows_the_published_port() -> None:
    grafana = _services()["grafana"]

    assert (
        grafana["environment"]["GF_SERVER_ROOT_URL"]
        == "http://127.0.0.1:${GRAFANA_PORT:-3000}/"
    )
    # Inside the container the port never changes.
    assert "http://127.0.0.1:3000/api/health" in grafana["healthcheck"]["test"]


def test_prometheus_scrapes_the_app_on_the_published_port() -> None:
    compose = yaml.safe_load(COMPOSE.read_text())
    prometheus = yaml.safe_load(PROMETHEUS.read_text())
    service = compose["services"]["prometheus"]

    targets = [c["content"] for c in compose["configs"].values()]
    mounted = {mount["source"]: mount["target"] for mount in service["configs"]}

    assert any("host.docker.internal:${APP_PORT:-8000}" in content for content in targets)
    assert set(mounted) == set(compose["configs"])
    assert "8000" not in PROMETHEUS.read_text()
    # A missing file_sd file is no error: Prometheus would just have no target.
    file_sd = prometheus["scrape_configs"][0]["file_sd_configs"]
    assert [f for entry in file_sd for f in entry["files"]] == list(mounted.values())
    # Compose hashes a config's source and target, not its content: without the value
    # in the service itself, a new APP_PORT would not recreate a running Prometheus.
    assert service["labels"]["app-port"] == "${APP_PORT:-8000}"


def test_make_run_listens_on_app_port() -> None:
    makefile = MAKEFILE.read_text()

    assert "APP_PORT ?= 8000" in makefile
    assert "--port $(APP_PORT)" in makefile


def test_images_have_an_explicit_tag_that_is_not_latest() -> None:
    unpinned = []
    for name, service in _services().items():
        image: str = service["image"]
        if "@" in image:  # pinned by digest
            continue
        # Only the last path segment can carry a tag: a registry port is not one.
        _, has_tag, tag = image.rsplit("/", 1)[-1].partition(":")
        if not has_tag or tag in ("", "latest"):
            unpinned.append(name)

    assert not unpinned


def test_makefile_names_every_observability_service() -> None:
    # The down targets list the services; one they do not know would keep running.
    makefile = MAKEFILE.read_text()

    assert {
        name for name in OBSERVABILITY | HOST_METRICS | PGBOUNCER if name not in makefile
    } == set()


def test_host_metrics_up_starts_both_profiles() -> None:
    # Prometheus and Grafana, which use the exporters, are in the other profile.
    makefile = MAKEFILE.read_text()

    assert "--profile observability --profile host-metrics up -d --wait" in makefile


def test_pgbouncer_up_starts_only_pgbouncer() -> None:
    # Naming the service starts just it and its dependency, postgres.
    assert "--profile pgbouncer up -d --wait pgbouncer" in MAKEFILE.read_text()
