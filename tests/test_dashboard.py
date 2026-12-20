from collections.abc import Iterator
import json
from pathlib import Path
import re
from typing import Any

from prometheus_client import REGISTRY
import pytest

# Importing registers the app's metric families in the default registry.
import ecommerce.core.observability.metrics  # noqa: F401

DASHBOARDS = Path(__file__).parent.parent / "observability/grafana/dashboards"
API_DASHBOARD = DASHBOARDS / "ecommerce-api.json"
HOST_DASHBOARD = DASHBOARDS / "host.json"
DATASOURCE_UIDS = {"prometheus", "tempo", "loki"}
# Series names a family exposes, as suffixes of its name; a query on any other suffix
# matches nothing.
SERIES_SUFFIXES = {
    "counter": ("_total",),
    "gauge": ("",),
    "histogram": ("_bucket", "_sum", "_count"),
}
LABELS = {"method", "path", "status", "le"}
# The exporters are not importable, so their series are listed here. Each one was queried
# on a running stack with the pinned images (node-exporter 1.13.1, cAdvisor 0.61.1): after
# an upgrade, a renamed series shows up as an empty panel, not as a failure of this test.
HOST_SERIES = {
    "node_cpu_seconds_total",
    "node_load1",
    "node_load5",
    "node_load15",
    "node_memory_MemTotal_bytes",
    "node_memory_MemAvailable_bytes",
    "node_filesystem_avail_bytes",
    "node_filesystem_size_bytes",
    "node_disk_read_bytes_total",
    "node_disk_written_bytes_total",
    "container_cpu_usage_seconds_total",
    "container_memory_working_set_bytes",
    "container_network_receive_bytes_total",
    "container_network_transmit_bytes_total",
}
HOST_LABELS = {"mode", "cpu", "device", "fstype", "name"}
# PromQL functions with an underscore, which would pass for metric names.
FUNCTIONS = {"histogram_quantile"}


def _panels(panels: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for panel in panels:
        yield panel
        yield from _panels(panel.get("panels", []))  # a collapsed row nests its panels


def _dashboard(path: Path) -> dict[str, Any]:
    dashboard: dict[str, Any] = json.loads(path.read_text())
    return dashboard


def _query_panels(dashboard: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in _panels(dashboard["panels"]) if p["type"] != "row"]


def _promql_identifiers(path: Path) -> tuple[set[str], set[str]]:
    """Metric names and label names that a dashboard's Prometheus queries use."""
    exprs = [
        t["expr"]
        for p in _query_panels(_dashboard(path))
        for t in p["targets"]
        if t["datasource"]["uid"] == "prometheus"
    ]
    names: set[str] = set()
    labels: set[str] = set()
    for expr in exprs:
        code = re.sub(r'"[^"]*"', '""', expr)  # label values are not identifiers
        names |= {
            n for n in re.findall(r"\$?[A-Za-z_]\w*", code) if "_" in n and n[0] != "$"
        }
        for matchers in re.findall(r"\{([^}]*)\}", code):
            labels |= set(re.findall(r"(\w+)\s*(?:=~|!~|!=|=)", matchers))
        for grouping in re.findall(r"\b(?:by|without)\s*\(([^)]*)\)", code):
            labels |= {label.strip() for label in grouping.split(",")}

    assert exprs
    return names - FUNCTIONS, labels


@pytest.mark.parametrize("path", sorted(DASHBOARDS.glob("*.json")), ids=lambda p: p.stem)
def test_dashboard_is_valid_and_provisioned_uids_exist(path: Path) -> None:
    dashboard = _dashboard(path)
    panels = _query_panels(dashboard)

    uids = {p["datasource"]["uid"] for p in panels}
    uids |= {t["datasource"]["uid"] for p in panels for t in p["targets"]}
    uids |= {v["datasource"]["uid"] for v in dashboard["templating"]["list"]}

    assert dashboard["uid"] == path.stem
    assert panels
    assert uids - DATASOURCE_UIDS == set()


def test_prometheus_queries_use_registered_metrics() -> None:
    series = {
        family.name + suffix
        for family in REGISTRY.collect()
        for suffix in SERIES_SUFFIXES.get(family.type, ())
    }
    names, labels = _promql_identifiers(API_DASHBOARD)

    assert names - series == set()
    assert labels - LABELS == set()


def test_host_queries_use_the_series_of_the_pinned_exporters() -> None:
    names, labels = _promql_identifiers(HOST_DASHBOARD)

    assert names - HOST_SERIES == set()
    assert labels - HOST_LABELS == set()
