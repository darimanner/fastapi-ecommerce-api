# ADR-0008: Reservation expiry as a periodic sweep

- **Date:** 2026-12-02
- **Status:** Accepted

## Context

Checkout reserves stock and sets `expires_at` ([ADR-0007](0007-stock-reservation-conditional-update.md)). An order that is never paid must give the stock back, or abandoned checkouts slowly empty the shop. The release must survive a restart of any process and a lost or duplicated message, and it races with a customer cancel and with an admin marking the order paid on the same order.

## Decision

A Taskiq task, `expire_orders`, runs every minute (cron `* * * * *`, set as the task's schedule label; one scheduler process publishes it, a worker runs it). Each run lists up to `EXPIRE_BATCH` (500) ids of orders with `status = 'pending' AND expires_at < :now`, oldest first, and expires each one in its own transaction: the status compare-and-set `pending -> cancelled`, then the restock only if this call won, then commit. A partial index on `(expires_at) WHERE status = 'pending'` serves the query. A database error on one order is logged (`orders.expire_failed`) and the run continues; the order is retried on the next run.

The status compare-and-set ([Order status changes](../architecture/database.md#order-status-changes)) carries the correctness: it lets exactly one of the sweep, a customer cancel and a mark paid win, and only the winner restocks, so the stock comes back once. The sweep adds no lock, flag or state of its own. Exactly one scheduler must run.

## Consequences

**Positive:**

- Robust to lost messages and restarts: the state is in the database, so the next run finds whatever is still overdue. Nothing is scheduled per order, so nothing can be forgotten.
- Idempotent through the CAS: a duplicate message or a second scheduler expires nothing twice.
- One transaction per order has the same lock order as a customer cancel (the orders row, then items in variant id order), so the sweep cannot deadlock against checkout, and one failing order does not roll back the others.
- No new moving part beyond the broker and scheduler, which planned tasks (email, webhooks) will reuse.

**Negative:**

- Expiry takes effect when the sweep runs, up to a minute after `expires_at` (more if the scheduler or workers are down).
- Until then an overdue order is still `pending` and its stock is still reserved, so it can still be marked paid. The status CAS picks one winner: if the sweep wins first, the admin gets 409 with `current_status=cancelled`. This is accepted: a payment that arrives moments late is better honored than refused.
- A run handles at most 500 orders; a backlog larger than that drains over several minutes.
- Two more processes to run (worker, scheduler), and the scheduler must be a single instance.

**Neutral:**

- Shown by tests on real commits: the sweep racing mark paid (one winner) and the sweep racing a customer cancel (stock restored once). A database error on one order not stopping the others is shown with an injected error.
- The period counts from the scheduler's start, not from the top of the minute.

## Alternatives Considered

1. **A delayed task per order, sent at checkout** - exact timing, but the message is a second copy of the order's deadline: if it is lost, or Redis restarts without persistence, the order is never released, and checkout would need a broker call that can fail after the commit. Rejected: the stock must come back even when a message does not.
2. **A database job (`pg_cron` or a trigger)** - no extra processes, but the restock and the status rules live in Python, so the job would duplicate them in SQL, outside the tests and the migrations, and `pg_cron` is an extension a managed Postgres may not offer. Rejected: one place for the rules.
3. **Expire lazily on read** (treat an overdue order as cancelled when it is fetched) - cheap, but nothing returns the stock until somebody looks at the order, which defeats the purpose. Rejected.
