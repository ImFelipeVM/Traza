# Traza — Data Model Reconciliation Report

## Scope and sources reviewed

Reviewed repository AGENTS.md, docs/requirements/requirements.md, the approved Ernesto audit attachment, the current System Context Diagram, ERD PDF/SVG, and backend database infrastructure. The SQLAlchemy model layer, authorization-aware API/service modules, and PostgreSQL integrity triggers are implemented locally. Review-only Alembic revisions have been generated and not applied. The PostgreSQL integration suite remains unverified because `TRAZA_TEST_DATABASE_URL` is unavailable to this executor.

requirements.md was updated for RF-14 in the prior model cycle and is updated in this documentation cycle for Production Cuts, factory-specific cadence, reversible audited payment-status transitions, removal of discrepancy/reconciliation workflows from current scope, and future low-priority payroll scope. Current editable ERD is Traza_ERD.md; the diagram exports are Traza_ERD.svg and Traza_ERD.pdf. System context is in Traza_System_Context_Diagram.md.

## Reconciliation of approved decisions

| Topic | Updated model and result |
|---|---|
| Batch / ProductionOrder | Batch is the production lot and conceptual ProductionOrder. It directly stores generated `batch_code`, user-entered reference/product names, an optional customer name, positive total quantity, status, creator, and generated timestamp. No separate ProductionOrder, Customer, or Product catalog. Batch contains at least one BatchVariant. |
| BatchTemplate | Reusable configuration (reference, product, optional customer, variants, operations and targets) with a name unique per Factory ignoring case and an optimistic `revision`. Optional same-Factory source FK on Batch (`ON DELETE RESTRICT`; a used template cannot be deleted); Batch may be direct-created. The client preloads the template into the creation form and the Batch is created from the submitted form, so the Batch is independent and keeps only `template_id`. Template edits cannot change Batch-owned data/history. |
| Operations | Operation belongs to Batch. OperationVariant links Operation and BatchVariant with positive target; pair is unique. Target quantity is not an Operation field. |
| Contributions | References OperationVariant, Operator, Terminal. Allowed states are exactly ACTIVE and WITHDRAWN; only ACTIVE consumes capacity. BIGINT quantities are positive and capped at 1,000,000 per contribution. Authorized corrections require `contributions.correct` and a reason; PostgreSQL locks the OperationVariant parent, checks capacity, and appends old/new values and actor to AuditLog. Physical deletion is rejected. No Discrepancy or ContributionCorrection. |
| Operator PIN | `pin_hash` is Argon2id only and separate from Terminal credential hash. No plaintext PIN. Opaque Operator sessions bind the Operator and Terminal, not a specific Operation; they expire after one successful contribution or the Factory-configured idle period. Failed registrations keep the session for retry. |
| Lockout state | CON-20 restricts Operator attributes to code, name, hashed PIN, active state, and creation time. Felipe approved a separate PostgreSQL throttle row, five failures in a rolling two-minute window, a 30-minute lockout, and persistent in-app notifications to active Factory Owners. |
| Production Cuts and compensation | A CompensationStatement preserves one Operator's Production Cut period and values. Factory stores IANA `timezone_name` plus separate JSONB cut/payment cadence settings (`unit`, `interval`, `anchor_date`); statements store actual half-open period instants and link by `factory_id`. Configuration changes do not alter historical periods. Adjustments are independent and `contribution_id` is nullable. Payroll is future low-priority scope with no ERD entities/implementation. |
| Payment | Payment is administrative and never moves funds or reserves compensation. PENDING, COMPLETED, and CANCELLED are reversible with required actor, timestamp, reason, and AuditLog old/new status; `paid_at` exists only while COMPLETED. Warn, without blocking, when SUM(COMPLETED payments) exceeds original statement total plus adjustments. Exclude PENDING and CANCELLED, and recalculate when a COMPLETED payment leaves that state. |
| Notification | Persistent PostgreSQL record tied to Factory and recipient User through same-Factory membership. Flutter retrieves/displays it. Push excluded initially. |
| AuditLog | Append-only data with actor, factory, entity/action, old/new values, reason, timestamp, optional correlation ID. PostgreSQL rejects UPDATE, DELETE, and TRUNCATE. Contribution changes require transaction-local actor/reason. Every payment transition uses `payment.status_changed` with status-only old/new JSON objects and requires actor, reason, and timestamp. |
| Special production events | No SpecialEvent or participant entity, consistent with CON-25. |

## Tenant integrity review

The ERD now proposes tenant-bearing composite foreign keys/unique keys for Membership, Operator, Terminal, Batch, Operation, OperationVariant, Contribution, CompensationStatement, CompensationStatementItem, CompensationAdjustment, Notification, and AuditLog. It requires Operation and BatchVariant to share a Batch; recipient and human actors to be members of the referenced Factory; and BatchTemplate provenance to be same-Factory. Payment intentionally derives Factory and Operator from CompensationStatement and has no duplicate tenant columns. User.email is globally unique.

Some tenant rules involve membership existence or sums across rows and cannot be expressed by a simple row CHECK. Composite FKs enforce tenant identity; PostgreSQL triggers plus parent-row locks enforce active contribution capacity, Batch variant totals, statement-item Operator correspondence, and Payment recorder membership/permission. The original Statement total has its own nonnegative constraint; separately, the total plus signed adjustments may not be negative. Payments do not reserve or block against a balance; the service returns a warning if COMPLETED payment totals exceed adjusted net compensation. The trigger DDL is explicitly installed by the review-only Alembic trigger revision.

## Requirement conflicts and impacts

### Discrepancy workflows removed from current scope

RF-17, RF-18, RF-51, CON-23, and CON-24 are explicitly marked withdrawn/out of scope following the Product Owner decision. This does not remove RF-33 contribution corrections, RF-34 compensation adjustments, independent audit history, or notifications for other in-scope events. Compensation adjustments no longer depend on discrepancy resolution.

### RF-41 versus initial push exclusion

RF-41 requires in-app and push notifications. The approved initial scope excludes push. This is a direct unresolved conflict: RF-41 still includes push notifications, while other approved documentation excludes them. Product Owner must authorize changing RF-41 or state a formal scope exception before implementation.

### RF-57/CON-27 and CON-20

Resolved by Felipe: five failed attempts in a rolling two-minute window trigger a 30-minute lockout, stored in a separate PostgreSQL table rather than on Operator. The fifth failed attempt creates a persistent in-app notification for each active Owner account in the Factory. Operator fields remain within CON-20. The administrative account login rate-limit policy remains undecided and is not invented by this implementation.

## Remaining missing decisions / attributes

1. **Batch internal code:** the Product Owner resolved uniqueness to `(factory_id, batch_code)`. Code format and collision-retry behavior remain unspecified. Product/reference/customer names are required; exact max lengths and whether blank values are allowed are not defined.
2. **Email uniqueness semantics:** `User.email` is globally unique. Define normalization/case-comparison behavior so equivalent account identifiers cannot bypass uniqueness.
3. **Statement period policy:** unique key is modeled by exact `(factory_id, operator_id, period_start, period_end)`. Confirm whether periods may overlap and what normalized time zone/boundary rules define identity. Manual/custom date ranges in requirements may not correspond to one fixed cadence.
4. **Statement generator nullability:** automated generation is contemplated by nullable `generated_by_user_id`; define how system identity/process and actor are represented in audit history.
5. **Financial values:** currency source, precision/scale and rounding remain open. The original statement total has its own nonnegative constraint; independently, total plus signed adjustments must remain nonnegative, and a violating adjustment is rejected. Zero-value item and adjustment policies remain pending. Payment overage only warns and does not reserve/block: compare the accumulated COMPLETED sum to adjusted net, exclude PENDING/CANCELLED, and recompute on record or relevant state change.
6. **Payment recorder tenancy:** implemented without adding `factory_id` or `operator_id` to Payment. A trigger derives the Factory through its statement and requires an active same-Factory member with `payments.manage`.
7. **Audit semantics:** status transition payload shape/action is fixed for Payment, and Contribution corrections store full old/new row JSON. Retention/indexing for correlation groups and polymorphic entity IDs remain open.
8. **Template lifecycle:** clarify whether source template may be deleted and how provenance FK behaves; copied Batch data/history must remain independent in either policy.
9. **Notification behavior:** define event type catalog, recipient selection and permissions, retention, unread pagination/indexing, and whether a read timestamp is needed beyond `is_read`.
10. **Tenant constraints:** membership and cross-row mechanisms are now implemented with composite FKs and PostgreSQL triggers. Integration verification against the dedicated PostgreSQL test database is still required.
11. **Factory cadence configuration:** implemented as IANA `timezone_name` plus independent JSONB cadence objects `{unit, interval, anchor_date}` on Factory. Weekly and fortnightly map to WEEK intervals 1 and 2. Periods are anchored, start-inclusive/end-exclusive, converted from local calendar boundaries to stored instants, and saved on each CompensationStatement. Configuration edits do not change historical bounds. No scheduler is included. DAY/WEEK/MONTH units are currently supported; nonexistent local midnights advance to the first valid instant and ambiguous midnights use the earlier occurrence.
12. **Sessions:** Administrative sessions use opaque bearer tokens, SHA-256 digests, sliding 15-day inactivity expiry, and individual/all-session revocation. Operator sessions are separate Factory/Operator/Terminal-bound tokens, are not bound to an Operation, are configured per Factory for idle expiry, and are consumed after one successfully committed Contribution. Failed registrations retain them for retry; the API holds a row lock across authentication and commit to prevent concurrent reuse. Request bodies never provide actor identity. PostgreSQL behavior still needs integration tests.
13. **Eligible deletion requests:** RF-60 requires an Owner-requested deletion process while preserving legally or operationally retained history. The ERD has no deletion-request workflow. Decide what information may be deleted/anonymized, how requests are recorded, and which relationships/audit records must remain.
14. **Cross-row enforcement:** implementation uses deferred checks for `SUM(BatchVariant.quantity) = Batch.total_quantity` and at least one variant, parent-row locks for active contribution capacity, and statement-row locks for payments/adjustments. Real PostgreSQL concurrency tests must pass before migration application or deployment.
15. **RBAC role assignment:** the initial schema seeds the five approved permission codes, but no default RolePermission grants are assigned. Recommendation: Felipe approve an explicit Owner/Supervisor/Accountant permission matrix before Factory onboarding; do not infer role grants from display names.
16. **Provisioning and session-timeout setup:** the service stores a required per-Factory Operator idle timeout, but Factory creation, Operator PIN enrollment, and Terminal credential provisioning endpoints are not implemented. Recommendation: make timeout entry required during Factory setup, without a universal default, and approve `operators.manage` for Operator PIN/account administration plus `terminals.manage` for device credential provisioning.
17. **Administrative login throttling:** no attempt limit has been approved for administrative email/password login. Recommendation for Felipe's review: five failures for one account within 15 minutes trigger a 30-minute temporary lock, stored in shared PostgreSQL state; this implementation does not apply that proposal.

## Independent audit follow-up — 2026-12-17

### Findings addressed

Ernesto's latest review identified one trigger-migration defect and five implementation risks. The code has been corrected as follows:

- The raw Alembic trigger revision now contains PostgreSQL-native single-`%` `RAISE` placeholders; SQLAlchemy `DDL` metadata keeps doubled percent signs because its compiler substitutes them. A static migration regression check and a PostgreSQL installation/error-path test were added.
- A locked Operator credential now performs an Argon2id dummy verification before the generic authentication failure, reducing the lockout timing signal.
- Contribution registration acquires shared row locks on the Operator and Terminal while checking their active state, serializing registration against deactivation/revocation.
- Notification listing and read acknowledgement both require an active membership, held with a shared row lock through the request transaction.
- Factory settings audit records distinguish cadence edits from Operator session-timeout edits.
- Unrepresentable cadence boundaries now become controlled validation errors instead of uncaught date/timedelta overflow errors.

The local suite reports 49 passing tests. The PostgreSQL integration class is skipped because `TRAZA_TEST_DATABASE_URL` is absent from the test process; the new raw-trigger migration and concurrency checks have therefore not run against PostgreSQL. Do not treat them as database-verified.

### Remaining implementation dependencies

- A fresh deployment has no implemented bootstrap endpoint or CLI for initial User/Factory/Role/Membership creation, Operator PIN enrollment, or Terminal credential provisioning. The five permission codes are seeded, but no role grants are inferred. Factory onboarding cannot be completed through the current API until Felipe approves the role-grant and provisioning policy.
- `operations.manage` is approved and seeded, but the API route to mark an Operation `COMPLETED` is not implemented because the permitted source statuses have not been specified. Contribution acceptance remains `OPEN`-only as approved. The route's authorization permission is known; the state transition rule is not.
- Administrative login throttling remains undecided. The existing proposal in the list above is not implemented.

## Readiness

These rules define the implementation target. Opaque administrative and Operator sessions, payment/adjustment services, cadence storage/calculation, contribution registration/correction, notifications, and Operator throttling have local implementations. Production Cut statement generation remains pending because calculation-type, currency, and rounding rules are unresolved. Alembic revisions are present for review and none has been applied. The PostgreSQL integration suite is pending secure access to the verified `traza_test` database:
