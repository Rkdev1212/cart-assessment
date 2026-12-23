# Architecture & Design Notes

## 1. Payment Provider Webhook Integration
In production, the payment provider (e.g., Stripe `payment_intent.succeeded`) delivers an asynchronous webhook to a dedicated endpoint such as `POST /api/webhooks/payments/`.
1. The webhook view verifies the raw request body against the provider's HMAC signature header (e.g., `Stripe-Signature`) using a constant-time comparison before parsing or trusting any payload fields.
2. When `begin_payment(cart_id)` creates a `PaymentAttempt`, its UUID `attempt.id` is attached to the provider's checkout/payment-intent metadata (e.g., `metadata["attempt_id"] = str(attempt.id)`).
3. On a verified `payment_intent.succeeded` event, the webhook handler extracts `metadata["attempt_id"]` and calls `services.complete_payment(attempt_id)`. Because `complete_payment` is idempotent, duplicate webhook deliveries safely return the existing `Order`. If `complete_payment` raises `hold_expired` (because the hold expired before the webhook arrived), the webhook handler logs an alert/triggers an automatic refund or manual reconciliation flow.

## 2. Concurrency Control on `complete_payment`
Two overlapping `complete_payment(attempt_id)` calls produce at most one `Order` through a two-layer defense inside `transaction.atomic()`:
- **Row-level pessimistic lock (`select_for_update()`)**: `PaymentAttempt.objects.select_for_update().filter(id=attempt_uuid).first()` acquires a PostgreSQL `FOR UPDATE` row lock on the `PaymentAttempt` row. The first transaction proceeds, inserts the `Order` and `OrderLine`s from `attempt.snapshot`, updates `attempt.status = 'completed'`, and commits. The second transaction blocks on `SELECT ... FOR UPDATE` until the first commits, then reads `attempt.status == 'completed'` and returns the already-created `Order`.
- **Schema-level unique constraint (`Order.attempt` `OneToOneField`)**: PostgreSQL enforces `UNIQUE (attempt_id)` on `shop_order`, guaranteeing that even if a caller bypassed the service lock, a second `Order` for the same attempt is rejected at the database level.

Similarly, `begin_payment` locks the `Cart` row (`select_for_update()`) and has a partial unique constraint (`uniq_pending_attempt_per_cart`, `WHERE status = 'pending'`) so concurrent `begin_payment` calls cannot take two holds, and locks `CatalogItem` rows in deterministic `sku` order (`order_by('sku')`) to prevent deadlocks.

## 3. Production Monitoring & Delayed Return Labels
`PredictionLog` records every served prediction's `model_version`, 6 input features, `probability`, and `created_at`:
- **Feature & score drift**: Track rolling distributions (e.g., daily PSI / KS test / mean shift) of `is_stool`, `has_extra`, `channel_app`, `channel_web`, `hour`, `prior_orders`, and predicted `probability` against the training set baseline. Sudden shifts (e.g., a surge in `prior_orders` or a channel mix change) surface upstream data or traffic changes immediately.
- **Delayed labels**: Returns arrive days or weeks after purchase. Rather than blocking serving, join `PredictionLog` to `Order` / return events asynchronously via an `order_id` or correlation key (once wired) on a 14-day and 30-day maturity window. Compute realized calibration (mean predicted probability vs. actual return rate) and rolling ROC AUC only on mature cohorts where the return window has closed, avoiding false alarms from censored recent orders.

## 4. Retraining & the AUC Gate
- **When & how**: Retrain on a schedule (e.g., weekly) or when mature calibration/AUC drops below threshold, using a sliding window of mature labeled orders so seasonal patterns stay fresh without stale behavior dominating.
- **What `--min-auc` protects against**: It blocks broken training runs (corrupted labels, pipeline bugs, or severe underfitting) from replacing a healthy active model.
- **What `--min-auc` does NOT protect against**:
  1. **Calibration drift**: ROC AUC is rank-order invariant; a model can keep AUC >= 0.60 while its predicted probabilities are systematically too high or too low.
  2. **Small-sample variance**: On 112 rows (23 holdout rows), a few noisy samples can swing holdout AUC significantly.
  3. **Data leakage or covariate shift**: A model can score high AUC on historical data while failing on new SKUs, channels, or pricing tiers.

## 5. Scaling to 100× Order Volume
- **Payment path**: Lock contention on hot `CatalogItem` rows (`lamp`, `bulb`) becomes the primary bottleneck. At 100×, keep transactions minimal (no external HTTP calls inside `transaction.atomic()`), consider sharded inventory counters or atomic conditional updates (`UPDATE catalog SET stock = stock - qty WHERE sku = %s AND stock >= qty`) instead of holding `FOR UPDATE` across multiple rows, and run `expire_holds` in bounded batches (`LIMIT 500` with `SKIP LOCKED`) so expiry sweeps don't stall checkout.
- **Import path**: Our streaming reader + batched `bulk_create` already avoids holding all rows in memory. For 50M+ rows, replace the in-memory `seen_order_ids` set with `COPY` into an unlogged staging table followed by a single SQL `INSERT ... ON CONFLICT (order_id) DO NOTHING`, or partition/external-sort by `order_id` to bound RAM.
- **Serving path**: `ModelVersion` is cached in-process keyed by `version`, avoiding disk I/O per request. At 100×, `HistoricalOrder.objects.filter(email=..., created_at__lt=...).count()` can be replaced by a precomputed `customer_order_count` materialization/cache, and `PredictionLog` writes can be buffered/queued asynchronously so logging latency never impacts API p99.

## 6. Indexes and Rationale
- `HistoricalOrder`:
  - `order_id` (`UNIQUE`): B-tree index for $O(\log N)$ deduplication during `import_history` batch checks.
  - `(email, created_at)` (`idx_hist_email_created`): Composite B-tree index serving `HistoricalOrder.objects.filter(email=..., created_at__lt=...).count()` during `POST /api/predictions/return-risk` via an index range scan.
  - `(created_at)` (`idx_hist_created_at`): Supports time-windowed training and monitoring queries.
- `PaymentAttempt`:
  - `(status, hold_expires_at)` (`idx_attempt_status_expires`): Partial/composite lookup for `expire_holds(now)` to find expired pending holds without scanning completed attempts.
  - Partial unique index `(cart_id) WHERE status = 'pending'` (`uniq_pending_attempt_per_cart`): Enforces at most one pending hold per cart.
- `ModelVersion`:
  - Partial unique index `(is_active) WHERE is_active = TRUE` (`uniq_single_active_model_version`): Enforces at most one active model version in PostgreSQL.
- `PredictionLog`:
  - `(model_version_id, created_at)` (`idx_predlog_version_created`) and `(created_at)` (`idx_predlog_created_at`): Support per-version and time-windowed drift monitoring queries.
