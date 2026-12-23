# PostgreSQL Integrity Guards

## Status and approved financial behavior

This document records the approved target behavior and its current local implementation. PostgreSQL integration remains unverified until `TRAZA_TEST_DATABASE_URL` is available to the test process and the database identity check passes.

Payments are manual administrative records. They do not reserve balances or move money. Allowed statuses are PENDING, COMPLETED, and CANCELLED; no status is terminal. Authorized transitions may move between any states, including COMPLETED back to PENDING. Every transition requires a responsible user, timestamp, and reason, and writes old/new status to AuditLog. `paid_at` is set only while status is COMPLETED and cleared when it leaves COMPLETED.

A CompensationStatement is the result of a Production Cut, not a labor-payroll settlement. Factory stores IANA `timezone_name` and independent JSONB `production_cut_cadence` and `payment_cadence` settings (`unit`, `interval`, `anchor_date`). Weekly and fortnightly are WEEK intervals 1 and 2. CompensationStatement stores actual half-open period instants and links to Factory by `factory_id`; later configuration changes do not alter historical periods. Automatic scheduling is not implied. The original `CompensationStatement.total_amount >= 0` check is distinct from the cross-row invariant `total_amount + SUM(adjustments) >= 0`; an adjustment that makes the adjusted net negative is rejected. Zero-valued adjustment policy remains open.

## Enforcement

| Invariant | Enforcement |
|---|---|
| A Batch has at least one BatchVariant and `SUM(quantity) = Batch.total_quantity` | Deferred constraint triggers check the final transaction state. Variant writes lock the parent Batch row. |
| Active Contribution quantity does not exceed `OperationVariant.target_quantity` | A `BEFORE` trigger locks the OperationVariant parent before summing ACTIVE rows. Target reductions are checked against the active sum. |
| A StatementItem belongs to the Statement Operator | `operator_id` is an immutable owner snapshot. Insert/update triggers verify statement, snapshot, contribution, and Factory agree. |
| An optional Adjustment contribution belongs to the same Statement Operator and Factory | Composite Factory FK plus a trigger comparing the Operator IDs. |
| Payment recorder and status-transition actor belong to the statement Factory and are authorized | Services check an active Membership and the corresponding RolePermission. PostgreSQL triggers repeat the checks using the statement's Factory. |
| Payment balance reservation | No payment-to-statement balance check or reservation is allowed. The trigger does not check statement balance; the service returns a non-blocking warning based on accumulated COMPLETED payments. |
| Financial and audit history | Statements, statement items, adjustments, contributions, and AuditLog retain their approved immutability rules. Every payment status transition, including a mistaken completion returning to PENDING, must retain the responsible actor, reason, timestamp, and before/after history. |

Discrepancy and external-record reconciliation workflows are out of scope. Independent contribution correction, compensation adjustment, payment transition, and notification behavior remain in scope.

The original statement total must be nonnegative. Independently, original total plus all signed adjustments must be nonnegative; adjustments that would make the net negative are rejected. This does not constrain payments.

Warn when the sum of COMPLETED payments exceeds net compensation (original total plus adjustments). Exclude PENDING and CANCELLED. Recalculate on payment creation, transition to COMPLETED, and any transition out of COMPLETED. Return/display a non-blocking warning; never reserve or reject based on payment totals.

Contribution changes use transaction-local `traza.actor_user_id` and `traza.reason`, set through `app.db.audit_context.set_audit_context`. Required permissions are `contributions.correct`, `payments.manage`, and `compensation.adjust`. The audit log uses action `payment.status_changed` with status-only JSON objects, required actor, required reason, and timestamp for every payment transition; contribution corrections store full old/new row JSON.

## Production orders, operations and templates

Current implementation (migrations 0010 and 0011; neither has been applied to any real database). Permission for every administrative production action is `operations.manage`.

| Invariant | Enforcement |
|---|---|
| Batch and Operation status are OPEN, CLOSED or CANCELLED with the transitions OPEN to CLOSED/CANCELLED and CLOSED to OPEN | `CHECK` constraints plus `BEFORE UPDATE` triggers; any other change is rejected with SQLSTATE 55000. The triggers write the AuditLog entry (`batch.closed/reopened/cancelled`, `operation.closed/reopened/cancelled`) with actor and reason from the transaction-local audit context, and require the actor to hold `operations.manage`. Closing an order with OPEN operations requires a note; the operations are never changed. |
| Cancelling an order or operation needs no ACTIVE contribution; an operation is created only in an OPEN order and reopened only while its order is OPEN | Triggers (23514); services check first and lock the order, then every operation in id order, before counting contributions. |
| Target of an OperationVariant does not exceed its BatchVariant quantity; a BatchVariant is never reduced below its largest target | Triggers on `operation_variants` and `batch_variants` (23514, constraint names `ck_operation_variants_target_within_variant` and `ck_batch_variants_quantity_covers_targets`). |
| A Batch has at most 100 Operations and 5,000 OperationVariant rows | Statement-level `AFTER INSERT` triggers (`traza_operation_limit`, `traza_operation_variant_limit`). Each takes `pg_advisory_xact_lock(hashtextextended('traza.batch_limits.' || batch_id, 0))` for every affected Batch in id order and then counts; excess raises 23514, mapped to 409. Operations of every status count. Only inserts are checked, so a pre-existing Batch above the limits is not rejected retroactively. Services pre-check for a clear message; index `ix_operation_variants_batch` serves the count. |
| Batch codes are unique per Factory and never reused by a failed creation | `batch_code_counters` row updated in the creating transaction (row lock) and `UNIQUE (factory_id, batch_code)`. |
| `Batch.customer_name` is optional | The column is nullable since 0011; `CHECK (customer_name IS NULL OR btrim(customer_name) <> '')`. No customer is stored as NULL. |
| Template names are unique per Factory ignoring case | Unique index on `(factory_id, lower(name))`; a duplicate is a 409 (23505). |
| Template configuration is a versioned JSON object of bounded size | `CHECK`s: JSON object with a positive integer `schema_version`, at most 393,216 bytes as `jsonb::text`, non-blank name and reference, `revision >= 1`. The 256 KB limit of the order form (compact UTF-8, without name, reason or revision) is validated by the API before saving or creating an order (422); the database limit is the 384 KB backstop. |
| A template used by an order cannot be deleted; `id` and `factory_id` never change | FK `Batch (template_id, factory_id)` with `ON DELETE RESTRICT` (a direct delete fails with 23001, mapped to 409) and an identity trigger on `batch_templates`. The service counts users first for a clear message. |
| Template edits do not overwrite each other | `revision` and the client's `expected_revision`: edit and delete lock the template row, compare the revision and answer 409 with `current_revision` on a mismatch. Edits replace the whole template and increment the revision. |
| A created order is independent of its template | The order is created from the submitted form, never from a server-side read of the template; it keeps only `template_id`. Creating an order takes the template `FOR KEY SHARE` (id only), so concurrent template edits do not wait and deletions do. |
| Template and order history | AuditLog: `batch_template.created`, `batch_template.updated` and `batch_template.deleted` (old and new values, actor and reason for edits and deletions) and `batch.created` (with `template_id` and the number of operations). |
| A contribution submission is idempotent | `UNIQUE (factory_id, client_request_id)`; the transaction also takes an advisory lock on the request id first. |

### Lock order

Every production flow takes locks in one order and never backwards: session or membership (`FOR NO KEY UPDATE`), template, code counter, production order, operation, BatchVariant, contribution, operator, terminal, OperationVariant. The Factory is taken only in share mode (it is the last lock of a registration), and several rows of one kind are locked in ascending id order. The order lock is shared except to close, reopen or cancel an order or change its variants. Template flows: create-from-template takes the template `FOR KEY SHARE`, then the counter and the new rows; edit takes it `FOR NO KEY UPDATE`; delete takes it `FOR UPDATE` and then counts the orders using it. The per-order advisory lock of the limits is taken at the end of the insert statement of an operation or operation variant, after the order lock, so it adds no backward step. Registration, withdrawal and correction flows are unchanged from the Block 8 order.

## Database role boundary

Triggers protect the normal application path, not a database owner or superuser. The deployed application role must not own these tables, alter/drop triggers, or disable triggers. Direct privileged database access can still bypass the guards and remains an operational security risk.

## Test isolation

`tests/test_postgresql_integrity.py` requires `TRAZA_TEST_DATABASE_URL`. Before creating any schema it checks that the URL database name and `SELECT current_database()` are both exactly `traza_test`. Each test creates a fresh `traza_it_<UUID>` schema and drops only that schema in teardown. It never drops or truncates the database.

Run the suite from `backend` with:

```powershell
python -m unittest discover -s tests -v
```

If the URL is absent, the PostgreSQL integration class is skipped. That skip is not evidence that the PostgreSQL invariants passed.

## Alembic

Contribution registration also takes shared locks on active Operator and Terminal rows while validating them. This serializes a contribution with Operator deactivation or Terminal revocation. Notification list/read queries similarly lock the active Factory Membership while returning recipient data. The raw Alembic trigger migration uses PostgreSQL-native `RAISE` format markers; static coverage exists, but installation and race behavior await PostgreSQL integration execution.

The trigger functions are registered for PostgreSQL MetaData.create_all() for isolated schema tests. Alembic does not discover trigger DDL from metadata, so the review-only trigger revision explicitly creates the functions and triggers. No migration has been applied. Do not deploy until the PostgreSQL integration suite passes and the revisions have been reviewed.

Administrative bearer sessions store only SHA-256 token digests in `auth_sessions`; activity refreshes the 15-day idle expiry. Operator sessions store separate digests and bind an Operator to a same-Factory Terminal, not to an Operation; they expire after one committed Contribution or the Factory-configured idle timeout. FastAPI resolves the actor from the relevant session and services set the transaction-local actor used by PostgreSQL checks. Operator PIN authentication uses Argon2id and a separate `operator_auth_throttles` row keyed by a tenant-scoped credential fingerprint. Five failures in any rolling two-minute window cause a 30-minute lockout and persistent notification to active Owner accounts. No lockout attributes are added to Operator. The initial schema seeds approved permission codes; default RolePermission grants remain subject to an explicit role matrix.

Production services and a PostgreSQL trigger accept new or reactivated ACTIVE Contributions only while the associated Operation is `OPEN`. The trigger shares a lock on the Operation row so a concurrent closure cannot race a new Contribution. Authorized corrections and withdrawals to existing rows remain possible after closure. The OperatorSession row lock is held through the contribution transaction; a successful Contribution revokes the session in that transaction, while a failed write rolls back the revocation and preserves the session for retry.
