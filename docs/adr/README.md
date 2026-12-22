# Architecture Decision Records

A log of significant architectural decisions. Format: Michael Nygard's ADR.

Each decision is documented once, at the moment it is made. If a decision is revisited, a new ADR is written with the status `Supersedes ADR-XXXX`, and the old one is marked `Superseded by ADR-YYYY`.

## Why

- Your future self (or a new developer) understands **why** the code is the way it is, and not some other way
- Alternatives that were considered stay in the history, so nobody has to go through the same debate again
- Discipline: writing a decision down makes you understand it more deeply
- For a portfolio, it is a strong signal of the ability to think architecturally

## Format

See [template.md](template.md). An ADR is short: 1 page, 2 at most.

## When to write an ADR

- Choosing between several approaches with long-term consequences
- Introducing a new pattern into the codebase
- Changing an existing architectural decision
- Deliberately choosing a "bad" option with a justification (technical debt with open eyes)

Not every decision is an ADR. There is no need for an ADR for "chose PyJWT over a hand-written encode" - there is no long-term alternative there. An ADR is needed for "chose PyJWT over python-jose, and not authlib" - that is a deliberate choice between close options.

## Index

- [0001 - Layered architecture with Unit of Work](0001-layered-architecture-with-uow.md)
- [0002 - UUIDv7 primary keys](0002-uuid7-primary-keys.md)
- [0003 - Pagination without count(*)](0003-pagination-without-count.md)
- [0004 - Category tree as an adjacency list with a locked guard](0004-category-tree-adjacency-list.md)
- [0005 - Variant options as JSONB](0005-variant-options-jsonb.md)
- [0006 - Stateless access tokens with rotating refresh tokens](0006-stateless-access-rotating-refresh.md)
- [0007 - Stock reservation with a conditional UPDATE under a cart lock](0007-stock-reservation-conditional-update.md)
- [0008 - Reservation expiry as a periodic sweep](0008-reservation-expiry-periodic-sweep.md)
- [0009 - A custom sliding window rate limiter on Redis](0009-custom-sliding-window-rate-limiter.md)
- [0010 - Prometheus metrics from our own ASGI middleware, scraped at /metrics](0010-prometheus-metrics-endpoint.md)
- [0011 - Observability stack under a compose profile](0011-observability-stack-under-a-compose-profile.md)
- [0012 - Host metrics under their own compose profile](0012-host-metrics-profile.md)
- [0013 - PgBouncer as an optional compose profile](0013-pgbouncer-optional-profile.md)
- [0014 - A public demo that hands out admin accounts and resets itself](0014-self-resetting-public-demo.md)

## Candidates

Decisions worth recording as they are made:

- In-process domain events with a migration path to a broker
- Modular monolith (modules by domain, not global layers)
- Argon2id for password hashing (instead of bcrypt)
- Taskiq instead of Celery for background tasks
- RFC 7807 for the error response format
- Soft delete by default for core e-commerce entities
