# Traza — System Context and Approved Architecture

## 1. Purpose and sources

Traza is a multi-tenant manufacturing operations platform for production contributions, Cortes de producción (Production Cuts; period-based operational compensation calculations), manual payment tracking, and auditable administration. Production Cuts are distinct from future labor-payroll calculations.

Source order for this document set:

1. `docs/requirements/requirements.md` is the primary source for product requirements.
2. Explicitly approved architectural decisions clarify the model and resolve prior design questions.
3. `Traza_ERD.md` is the editable logical data-model source; `Traza_ERD.svg` and `Traza_ERD.pdf` are its exports.
4. This context document describes architecture and records requirement conflicts without silently changing requirements.

This is the architecture and data-model reference. SQLAlchemy models, modular services, APIs, and PostgreSQL trigger definitions are implemented locally. Alembic revisions are prepared for review only; none has been applied. PostgreSQL integration remains pending until the isolated test database can be verified.

## 2. Approved model decisions

- `Batch` is one actual garment-production lot for one reference and a consistent production process. It is conceptually equivalent to a ProductionOrder; do not create a separate `ProductionOrder`, `Customer`, or `Product` entity.
- Batch stores `batch_code`, `reference_code`, `product_name`, `customer_name`, `total_quantity`, `status`, `created_by`, and `created_at` directly. The system generates its internal code and timestamp; users enter reference, product, and customer. Batch contains one or more BIGINT BatchVariants whose quantities sum to `total_quantity`. `batch_code` is unique per Factory, as explicitly approved by the Product Owner.
- `BatchTemplate` is an optional reusable configuration. The client preloads it into the creation form and the Batch is created from the form the user submits, as independent Batch-owned production records; direct Batch creation is supported. Later template changes never mutate an existing Batch.
- `Operation` belongs to Batch. `OperationVariant` connects Operation and BatchVariant, has its own positive target quantity, and is unique by `(operation_id, batch_variant_id)`. The target is not stored on Operation.
- Operators are factory-specific production identities, not administrative Traza accounts. `Operator.pin_hash` contains only an Argon2id hash; terminal credentials remain separate.
- All production quantities use BIGINT. RF-14's prior 10,000-unit technical limit is replaced by a provisional 1,000,000-unit business maximum per Contribution; no factory-wide cap is introduced.
- Contributions refer to OperationVariant, Operator, and Terminal. `ACTIVE` and `WITHDRAWN` are the only permitted statuses. Only ACTIVE quantities consume capacity. Withdrawals require authorization and reason, retain the record, and generate AuditLog history with actor and old/new values. The database serializes writes at the OperationVariant row and rejects a target below active contributions.
- No `Discrepancy`, `ContributionCorrection`, `SpecialEvent`, or special-event participant entity is introduced.
- `CompensationAdjustment` appends a signed financial correction to a CompensationStatement and can optionally link to its related Contribution (`contribution_id` is nullable). It never overwrites the statement or its applied statement-item values. A StatementItem snapshots the Operator and its creation is rejected unless its statement and contribution match that Operator.
- A CompensationStatement preserves one Operator's Corte de producción (Production Cut), not labor payroll. Factory stores its IANA `timezone_name`, independent JSONB cut/payment cadences (`unit`, `interval`, `anchor_date`), and Operator session idle timeout. Statements store actual half-open period instants and link to Factory through `factory_id`; configuration changes do not rewrite history. No automatic scheduler or universal cadence applies.
- Notifications are persisted in PostgreSQL, retrieved and displayed by Flutter through the API. Push is outside initial scope.
- AuditLog is append-only data with actor, tenant, action, entity, old/new values, reason, and optional correlation ID. PostgreSQL rejects row UPDATE/DELETE and TRUNCATE; the application database role must not own tables or be able to disable triggers.
- No failed-attempt counter or lockout timestamp is added to Operator. CON-20 is preserved; PostgreSQL stores rolling failures and lock expiry in a separate tenant-scoped throttle row.

Operator sessions on a shared factory screen are not bound to an Operation. A successful contribution consumes the session only after commit; a failed contribution leaves it available for retry. A separate Factory-configured inactivity timeout also expires the session and returns the screen to Operator identification.

## 3. System context

```mermaid
flowchart LR
    Operator["Operator<br/>factory code and PIN"]
    Admin["Owner / Supervisor / Accountant<br/>administrative account"]
    App["Flutter application<br/>production and administration"]
    API["Traza modular monolith<br/>FastAPI backend"]
    DB[("PostgreSQL<br/>tenant-scoped data")]
    Accounting["Factory accounting process<br/>external XLSX import"]

    Operator -->|registers individual contribution| App
    Admin -->|manages factory and reviews authorized data| App
    App -->|HTTPS requests and sync| API
    API -->|validated transactions| DB
    DB -->|production, financial, audit, notification data| API
    API -->|responses and in-app notifications| App
    API -->|authorized XLSX export| Admin
    Admin -->|imports outside Traza| Accounting
```

The factory supplies the shared production device. Operators do not use administrative accounts. PostgreSQL is not exposed to Flutter. Traza exports accounting data but does not transfer funds or directly integrate accounting software. Push delivery is not included in the initial architecture.

## 4. Component responsibilities

| Component | Responsibility |
|---|---|
| Flutter | Administrative and production interfaces, API access, locally queued offline contributions, sync status, and retrieval/display of persisted notifications. |
| FastAPI backend | Authentication, factory membership and authorization, tenant-safe commands and queries, production capacity checks, transactional financial validation, audit history, notifications, and exports. |
| PostgreSQL | Source of truth for tenant-scoped records, composite constraints, concurrency-safe production capacity, durable notifications, and append-only history. |
| External accounting process | Receives authorized XLSX exports and imports them outside Traza. |

## 5. Production and contribution rules

1. A Batch stores product/reference attributes, an optional customer and its production history. It may be created from an optional BatchTemplate or independently. Deferred database checks require at least one variant and enforce the sum of variant quantities.
2. A template's configuration is preloaded by the client at creation time and the Batch is created from the submitted form; the server does not read the template to create it. Templates are not live parents of historical production data.
3. A Batch contains one or more variants. Operation belongs to Batch; OperationVariant targets a variant and carries the positive capacity for that operation/variant pair.
4. An active Operator registers a new Contribution to an OPEN OperationVariant using a same-Factory Terminal. No receiver verification is required. Existing contributions can still be corrected or withdrawn after the operation closes.
5. Only `ACTIVE` Contributions consume capacity. Within a transaction, the sum of ACTIVE quantities must satisfy `SUM(quantity) <= OperationVariant.target_quantity`, including concurrent submissions. Withdrawn rows remain stored and are excluded from the sum.
6. Withdrawal requires an authorized administrative user and a reason. AuditLog records actor, factory, entity, action, reason, and previous/new values. Relevant changes are append-only audit events.
7. Offline synchronization uses a stable contribution identifier and must detect idempotent retries and conflicting reuse.

## 6. Credential security

Operator authentication uses the factory-specific code and four-digit PIN in the requirements. Persist only an Argon2id hash in `Operator.pin_hash`; never persist or display the original PIN. `Terminal.credential_hash` is independent.

RF-57/CON-27 lock an Operator after five failed PIN attempts in a rolling two-minute window for 30 minutes. PostgreSQL stores recent failed-attempt timestamps in a separate tenant-scoped throttle row, not on Operator. The row is locked while attempts are checked and updated; the fifth failure creates a persistent notification for each active Owner account in that Factory. CON-20 continues to limit Operator fields to code, name, hashed PIN, active status, and creation timestamp.

Administrative users authenticate with an opaque bearer token returned by FastAPI over HTTPS. PostgreSQL stores only its SHA-256 digest in `AuthSession`; requests resolve the User from the digest, refresh the 15-day idle expiry, and may revoke one or all sessions. Operator tokens are stored separately in `OperatorSession` and are bound to an Operator and Terminal, but not to a specific Operation. After one contribution commits successfully, the session is revoked and the shared interface must return to Operator identification. A failed submission leaves the session usable for retry. The Factory-configured idle timeout also expires inactive sessions. The session-row lock is held until the contribution transaction completes so concurrent requests cannot use one session twice. FastAPI supplies authenticated identities to services; client request bodies must never choose the actor. Flutter must keep raw session tokens in platform secure storage; the API must be deployed behind TLS. Administrative login rate limiting remains a separate security decision.

## 7. Compensation and payments

- CompensationStatement preserves its original generated values and identifies `generated_by_user_id`; this field is nullable only for automated generation.
- CompensationStatementItem retains the applied rate, quantity, and amount used when generated. A Contribution can occur at most once in a statement item.
- CompensationAdjustment records signed amount, reason, responsible user, and creation timestamp separately from the original statement.
- Payment refers only to CompensationStatement and has no `factory_id` or `operator_id`. Multiple partial payments are allowed.
- Payment status is PENDING, COMPLETED, or CANCELLED; no status is terminal. Authorized actions may transition between any of these states, including COMPLETED back to PENDING. Every transition requires a responsible user, reason, timestamp, and AuditLog record of old/new status. `paid_at` is set only while COMPLETED and cleared on any transition out of COMPLETED.
- Payments are manual administrative records. They do not move money or reserve a balance. The adjusted net is original statement total plus signed adjustments and may not be negative; this is distinct from the original statement total check. Warn, without blocking, when total COMPLETED payments exceed that net; exclude PENDING/CANCELLED and recalculate when COMPLETED leaves its state.
- Permission codes are `payments.manage`, `contributions.correct`, `compensation.adjust`, `factory.settings.manage`, and the approved `operations.manage`; the initial Alembic schema seeds these catalog entries. Each write requires active membership in the target Factory. Mapping codes to Factory roles remains an onboarding/RBAC policy decision. Payment has no duplicated `factory_id` or `operator_id`.
- Money uses exact decimal types. Currency and adjustment precision policy still need agreement.

## 8. Notifications and audit history

Notification rows are persisted in PostgreSQL with factory, recipient user, type, title, message, read flag, and creation time. The recipient must be a member of the same factory. Flutter retrieves notifications through authenticated API calls. Push notifications and their provider are outside initial scope.

AuditLog is append-only at the application and PostgreSQL levels. A row trigger rejects UPDATE/DELETE and a statement trigger rejects TRUNCATE. It records factory, actor, entity type and ID, action, old/new values, reason, timestamp, and optional correlation ID. Every payment status change requires the responsible user, reason, and timestamp, and uses action `payment.status_changed` with `old_values={"status": ...}` and `new_values={"status": ...}`. Contribution corrections store full old/new row JSON. A null actor may be used only for system-generated events.

## 9. Tenant integrity

Tenant filtering in FastAPI is required but is not sufficient by itself. The relational design should use composite unique keys and foreign keys containing `factory_id` where a relationship crosses tenant-owned records. The ERD notes proposed tenant keys and identifies the special case of Payment, whose tenant comes through CompensationStatement.

At minimum, enforce factory consistency for Membership/Role, Operator, Terminal, Batch/BatchTemplate, BatchVariant, Operation, OperationVariant, Contribution, CompensationStatement, StatementItem, CompensationAdjustment, Payment actor, Notification, and AuditLog. Operation and BatchVariant referenced by OperationVariant must belong to the same Batch; notification recipients and financial actors must be active members with the required permission. Payment tenant is derived through its statement without duplicate tenant columns. PostgreSQL triggers cover these and cross-row constraints that conventional FKs cannot express. Do not rely only on application filters.

## 10. Requirements reconciliation and remaining conflicts

See `docs/architecture/Traza_Reconciliation_Report.md` for the detailed audit. RF-14 was updated in `requirements.md` per the Product Owner's explicit decision to replace 10,000 with 1,000,000 per Contribution and use BIGINT quantities.

- Discrepancy and external-record reconciliation workflows are outside current scope (RF-17, RF-18, RF-51, CON-23, CON-24). RF-33 remains an independent, authorized correction of an individual contribution: it requires actor/reason, serializes capacity, and appends old/new AuditLog values.
- RF-34 remains an independent CompensationAdjustment workflow and does not depend on discrepancy resolution or a special event.
- CON-25 excludes a separate special production event workflow. RF-33 (contribution corrections) and RF-34 (compensation adjustments) describe ordinary traceable corrections, not special production events; there is no direct contradiction unless RF-34 is interpreted as requiring a special-event-specific adjustment path, which is not in the approved model.
- RF-41 still requires in-app and push notifications; the approved initial scope excludes push. This direct requirements conflict remains unresolved. Discrepancy notifications are outside current scope; independent notifications remain.
- RF-57/CON-27 are implemented with five failures in a rolling two-minute window, a 30-minute lock, separate PostgreSQL throttle state, and persistent in-app notifications to active Factory Owners. CON-20's Operator field limit remains unchanged.
- Alembic revisions exist for review and explicitly install trigger DDL; none has been applied. PostgreSQL integration validation remains pending because `TRAZA_TEST_DATABASE_URL` is unavailable to this process.
- Technical decisions still open include administrative-login rate limiting, Batch internal-code format/collision handling, currency/rounding/adjustment precision, statement-period overlap policy, and zero-value adjustment semantics. Calendar cadences currently support DAY, WEEK, and MONTH with IANA zones and anchored half-open intervals; nonexistent local-midnight boundaries advance to the first valid instant and ambiguous boundaries use the earlier occurrence.
