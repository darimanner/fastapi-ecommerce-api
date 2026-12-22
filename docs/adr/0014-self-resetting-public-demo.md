# ADR-0014: A public demo that hands out admin accounts and resets itself

- **Date:** 2026-12-22
- **Status:** Accepted

## Context

The project needs a public URL where a visitor can try everything, the admin routes included, at no cost and with no one looking after it. Visitors will delete and deface data. The free hosting it runs on (Render) puts an idle service to sleep and has no cron jobs, background workers or pre-deploy step.

## Decision

One package, `src/ecommerce/demo/`, active only with `DEMO__ENABLED=true` (default `false`: no route, no OpenAPI entry, no reset).

- **Accounts:** `POST /api/v1/demo/accounts` creates a user with the existing `admin` or `customer` role and a random password, returned once. No new role or permission.
- **Reset:** the app truncates every table and runs `seed_catalog` at a fixed minute of each hour (`DEMO__RESET_MINUTE`, default 10). A task in the lifespan does it while the app is awake. If the app slept through a reset, it does it at startup, before serving.
- **Marker:** a reset is due when the oldest brand is older than the latest scheduled time, or when there are no brands. There is no separate timestamp to store or lose.
- **Atomicity:** the truncate and the seed are one transaction under an advisory lock. Requests wait for it instead of seeing an empty catalog, a failure keeps the old data and is retried after a minute, and two instances that overlap during a deploy reset once.
- **Start:** `python -m ecommerce.demo` runs the migrations and then uvicorn, so the image and its `CMD` stay as they are.

## Consequences

**Positive:**
- Damage lasts an hour at most, and there is no shared password to leak or rotate.
- Nothing runs outside the app: no scheduled workflow, and no database credentials in CI.

**Negative:**
- The repository contains code that wipes its database. Only the flag guards it.
- Requests stall while the reset runs, and one that deadlocks with it fails with 409.
- An access token issued before a reset works for up to 15 minutes after it.
- Reservation expiry is not shown, because no worker runs.

**Neutral:**
- An application table outside the SQLAlchemy metadata with a foreign key to a known one makes the reset fail (no `CASCADE`), rather than being wiped silently.

## Alternatives Considered

1. **Scheduled GitHub Actions workflow** - runs late under load, is switched off after 60 days without repository activity, needs the production database URL as a secret, and wakes the database every hour for nobody.
2. **A shared admin login in the README** - one public password that never changes, and every visitor shares the same user, cart and orders.
3. **Protected rows that cannot be deleted** - a flag and checks in every catalog module, for a problem the reset already bounds.
4. **Last reset time in Redis** - the free Redis has no persistence, so a restart would wipe visitors' data early, and the marker can disagree with the database.
