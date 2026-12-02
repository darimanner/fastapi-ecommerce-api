# ADR-0007: Stock reservation with a conditional UPDATE under a cart lock

- **Date:** 2026-11-29
- **Status:** Accepted

## Context

Checkout must turn a cart into an order and take the stock in one transaction, and the shop must never sell the same unit twice: ten customers checking out the last unit at once must produce one order and nine clear refusals, with stock ending at 0 and never below. A checkout that fails halfway must leave no trace: no reserved stock, no order, the cart unchanged. Checkout also races with other requests on the same cart: a second submit by the same user, and an add-to-cart in the same moment.

## Decision

`OrderService.checkout` runs in one Unit of Work and commits once, at the end:

1. Lock the cart: `SELECT id FROM carts WHERE user_id = :u FOR UPDATE`, then read the lines with `FOR UPDATE OF cart_items`, ordered by variant id. These are two statements on purpose, in the same order as `POST /cart/items` (`ensure` locks the carts row, then the line upsert locks the line). A single `FOR UPDATE OF cart_items, carts` was tried and rejected: Postgres locked the lines first, which can deadlock against an add that already holds the carts row and waits for a line. The lock serializes a checkout against a second checkout of the same cart (the second sees the lines gone and gets 409 "Cart is empty"), against add-to-cart and against changes to a line. Variants and products are not locked here.
2. Reserve each line with `UPDATE product_variants SET stock = stock - :q WHERE id = :id AND stock >= :q RETURNING id`, one statement per line, in variant id order. If no row comes back, the line is short. The update takes the row lock itself, and the `stock >= :q` check runs against the committed row after any concurrent winner has finished, so two checkouts cannot both take the last unit. Because every checkout locks variants in id order, two checkouts cannot deadlock each other.
3. A line whose product is inactive, or whose reservation failed, is collected. Every active line is still tried, so the 409 "Some items are unavailable" lists every failing variant in `unavailable`. Any failure raises before the commit, so the Unit of Work rolls back every reservation made so far: nothing is reserved and the cart is unchanged.
4. On success, insert the order and its items (snapshots of price, SKU and product name), delete the cart lines, commit. `expires_at` is `now + ORDERS__RESERVATION_TTL` (15 minutes by default); a periodic sweep cancels unpaid orders after that and releases the stock ([ADR-0008](0008-reservation-expiry-periodic-sweep.md)). Cancelling an order gives the stock back in the same transaction, one `UPDATE` per item in variant id order, the same order as step 2, so a cancel cannot deadlock a checkout.

Price and `is_active` are read without locking variants or products. An admin edit in the same millisecond as a checkout can race with it: the order may carry the price from just before the edit. This is accepted, the snapshot is still a price the customer could have seen.

## Consequences

**Positive:**

- Stock cannot go negative or be sold twice: the guard is in the `UPDATE`, and `CHECK (stock >= 0)` stands behind it.
- No version column, no retry loop, no read-then-write gap: a reservation is atomic in the database.
- The rollback needs no compensation code: failing before commit undoes everything.
- Lock order is fixed (carts row, cart lines, variants by id), so checkouts cannot deadlock each other or a cart write (add, set quantity, remove, clear).

**Negative:**

- An admin delete of a variant or product that sits in a customer's cart can still deadlock with a checkout through the `ON DELETE CASCADE` to `cart_items`: the delete holds the variant and waits for the line, the checkout holds the line and waits for the variant. Postgres aborts one side and the API answers 409 "Concurrent update, please retry" (sqlstate 40P01 or 40001, mapped centrally). Reordering the products module's deletes would make it write cart tables, so it is not done.
- One `UPDATE` per cart line, so a checkout costs one round trip per line.
- A checkout holds row locks on its variants until it commits. A very hot variant serializes the checkouts that contain it.
- The cart lock makes the same user's concurrent requests on one cart wait for each other; this is the point, but it is a wait, not an error, for add-to-cart.

**Neutral:**

- Shown by tests on real commits: ten parallel checkouts for the last unit (one order, nine `ConflictError`), a double checkout by one user (one order, stock taken once), and a checkout racing an add-to-cart (no deadlock).
- `order_items.variant_id` is `ON DELETE RESTRICT`, so a variant that was ever ordered cannot be deleted, and neither can its product (the cascade hits the restriction): both are 409, and a product is deactivated instead.

## Alternatives Considered

1. **`SELECT ... FOR UPDATE` on the variants, then `UPDATE`** - the same safety, but two statements per line and a longer window with the lock held; the conditional `UPDATE` does the check and the lock in one. Rejected as strictly more work for the same result.
2. **Optimistic version column with retries** - no row lock is held while the client works, but under contention for the last unit most attempts fail and retry, and the retry loop and the column are new code to get right. Rejected: the contention case is exactly the one the shop must handle well.
3. **A single multi-row `UPDATE ... FROM (VALUES ...)`** - one statement for the whole cart, but Postgres does not guarantee the order in which it locks the rows, so two checkouts with overlapping variants can deadlock. Rejected: it trades a round trip for a deadlock risk.
