# ADR-0012: Host metrics under their own compose profile

- **Date:** 2026-12-20
- **Status:** Accepted

## Context

The observability stack ([ADR-0011](0011-observability-stack-under-a-compose-profile.md)) shows what the app does: requests, latency, errors, traces, logs. It does not show the machine under it, so a slow period cannot be told apart from a busy host or a container that ran out of memory. Two exporters answer that: node-exporter for the host and cAdvisor for the containers.

Both need wide access to the host to do it (its root filesystem, its process namespace, the Docker and containerd sockets), and on Docker Desktop and OrbStack they see the Linux VM, not the Mac. Neither fits the default start.

## Decision

`node-exporter` and `cadvisor` live in `compose.yaml` under a second profile, `host-metrics`, pinned to `quay.io/prometheus/node-exporter:v1.13.1` and `ghcr.io/google/cadvisor:v0.61.1`. `make host-metrics-up` starts it together with `observability` (Prometheus and Grafana are there), and `make host-metrics-down` removes only the two exporters, like `make obs-down` does for the stack.

- Neither exporter publishes a port. Prometheus scrapes them over the compose network, with two jobs that use DNS discovery on the service names: while the profile is off the names do not resolve, so there are no targets and no permanently red rows.
- Every mount is read-only (node-exporter: `/` at `/host`, `--path.rootfs=/host`, `pid: host`; cAdvisor: `/`, `/var/run`, `/sys`, `/var/lib/docker`). `tests/test_compose.py` fails on a published port or a writable mount.
- cAdvisor runs with a 15 s housekeeping interval (the 1 s default costs a core), Docker containers only and no container labels as metric labels. It needs a containerd socket to name containers, so `CONTAINERD_SOCKET` sets it: the default is cAdvisor's own, and dockerd's own containerd (OrbStack, Docker Desktop) needs `/var/run/docker/containerd/containerd.sock`.
- A small dashboard, `host.json` ("Host"), is provisioned next to the API one: CPU, load, memory, disk usage and throughput of the host, and CPU, memory and network per container.

## Consequences

**Positive:**

- The default start and `make obs-up` are unchanged, and `tests/test_compose.py` fails if an exporter loses its profile.
- Without the profile nothing is scraped and nothing is red: the stack looks as before.
- The dashboard is small enough to read in review, and `tests/test_dashboard.py` checks its series names.

**Negative:**

- The two containers can read every file of the host and, through `/var/run`, reach the Docker API (a read-only mount does not limit a socket), which is root on the host. The profile is for a development machine or a host where that is acceptable, see [Security](../architecture/security.md#local-observability-stack).
- There is no host-wide network panel: on the compose network node-exporter sees only its own interface. Network is per container, from cAdvisor.
- On Docker Desktop and OrbStack the numbers describe the VM. It was run only on OrbStack, with `CONTAINERD_SOCKET` set; the default socket path and the panels on a real Linux host were not run.
- Two more images to pull and keep current, and the series names the dashboard uses belong to those versions: a renamed series after an upgrade shows as an empty panel, not as a test failure.

**Neutral:**

- Prometheus has to be restarted once to read the new jobs when it was started before this profile existed.

## Alternatives Considered

1. **node-exporter with `network_mode: host`, as upstream documents.** Rejected: it gives host-wide network metrics, but then Prometheus can reach it only on a port of the host (on OrbStack `host.docker.internal` is the Mac, not the VM), and the port is then bound on every interface unless it is restricted. Losing one panel is cheaper than a published metrics port.
2. **Static scrape targets (`node-exporter:9100`).** Rejected: with the profile off, both jobs would sit at `down` in Prometheus all the time.
3. **Put the exporters into `observability`.** Rejected: they mount the whole host and reach the Docker API, so they should be a deliberate choice, and on a Mac they show the VM, which would surprise a reader of a plain `make obs-up`.
4. **A community dashboard (Node Exporter Full, a cAdvisor dashboard).** Rejected: thousands of lines of JSON that nobody reviews here, with queries that `tests/test_dashboard.py` could not check; the small one covers what the questions above need.
