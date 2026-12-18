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
