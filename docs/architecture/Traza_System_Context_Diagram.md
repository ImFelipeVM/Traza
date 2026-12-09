# Traza — System Context and Approved Architecture

## 1. Purpose and sources

Traza is a multi-tenant manufacturing operations platform for production contributions, individual compensation, payment tracking, and auditable administration.

Source order for this document set:

1. `docs/requirements/requirements.md` is the primary source for product requirements.
2. Explicitly approved architectural decisions clarify the model and resolve prior design questions.
3. `Traza_ERD.md` is the editable logical data-model source; `Traza_ERD.svg` and `Traza_ERD.pdf` are its exports.
4. This context document describes architecture and records requirement conflicts without silently changing requirements.

This is database and architecture documentation only. No SQLAlchemy models or Alembic migrations are defined here.

## 2. Approved model decisions

- `Batch` is one actual garment-production lot for one reference and a consistent production process. It is conceptually equivalent to a ProductionOrder; do not create a separate `ProductionOrder`, `Customer`, or `Product` entity.
- Batch stores `batch_code`, `reference_code`, `product_name`, `customer_name`, `total_quantity`, `status`, `created_by`, and `created_at` directly. The system generates its internal code and timestamp; users enter reference, product, and customer. Batch contains one or more BatchVariants.
- `BatchTemplate` is an optional reusable configuration. Creation from a template copies data into independent Batch-owned production records; direct Batch creation is supported. Later template changes never mutate an existing Batch.
- `Operation` belongs to Batch. `OperationVariant` connects Operation and BatchVariant, has its own positive target quantity, and is unique by `(operation_id, batch_variant_id)`. The target is not stored on Operation.
- Operators are factory-specific production identities, not administrative Traza accounts. `Operator.pin_hash` contains only an Argon2id hash; terminal credentials remain separate.
- Contributions refer to OperationVariant, Operator, and Terminal. `ACTIVE` and `WITHDRAWN` are the only permitted statuses. Only ACTIVE quantities consume capacity. Withdrawals require authorization and reason, retain the record, and generate AuditLog history with actor and old/new values.
- No `Discrepancy`, `ContributionCorrection`, `SpecialEvent`, or special-event participant entity is introduced.
- `CompensationAdjustment` appends a signed financial correction to a CompensationStatement. It never overwrites the statement or its applied statement-item values.
- Payments are partial administrative records under a statement; their Factory and Operator are derived through that statement. Status is `PENDING` or `COMPLETED`; `paid_at` is null iff PENDING and populated iff COMPLETED.
- Notifications are persisted in PostgreSQL, retrieved and displayed by Flutter through the API. Push is outside initial scope.
- AuditLog is append-only application data and supports actor, tenant, action, entity, old/new values, reason, and optional correlation ID.
- No failed-attempt counter or lockout timestamp is added to Operator. CON-20 limits Operator attributes; where lockout state is stored remains unresolved.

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
| PostgreSQL | Source of truth for tenant-scoped records, integrity constraints, durable notification storage, and history. |
| External accounting process | Receives authorized XLSX exports and imports them outside Traza. |

## 5. Production and contribution rules

1. A Batch stores customer/product/reference attributes and its production history. It may be created from an optional BatchTemplate or independently.
2. Template configuration is copied at creation time. Templates are not live parents of historical production data.
3. A Batch contains one or more variants. Operation belongs to Batch; OperationVariant targets a variant and carries the positive capacity for that operation/variant pair.
4. An active Operator registers an individual Contribution to an available OperationVariant using a factory Terminal. No receiver verification is required.
5. Only `ACTIVE` Contributions consume capacity. Within a transaction, the sum of ACTIVE quantities must satisfy `SUM(quantity) <= OperationVariant.target_quantity`, including concurrent submissions. Withdrawn rows remain stored and are excluded from the sum.
6. Withdrawal requires an authorized administrative user and a reason. AuditLog records actor, factory, entity, action, reason, and previous/new values. Relevant changes are append-only audit events.
7. Offline synchronization uses a stable contribution identifier and must detect idempotent retries and conflicting reuse.

## 6. Credential security

Operator authentication uses the factory-specific code and four-digit PIN in the requirements. Persist only an Argon2id hash in `Operator.pin_hash`; never persist or display the original PIN. `Terminal.credential_hash` is independent.

RF-57/CON-27 require no more than five failed PIN attempts within two minutes, followed by a temporary block. Updates to attempt state must be atomic and rate-limited. CON-20 restricts Operator to code, name, hashed PIN, active status, and creation timestamp, so attempt counters and lockout timestamps are not added to Operator without a requirements decision. Storage/scope of the lockout state and the duration of the temporary block remain open.

## 7. Compensation and payments

- CompensationStatement preserves its original generated values and identifies `generated_by_user_id`; this field is nullable only for automated generation.
- CompensationStatementItem retains the applied rate, quantity, and amount used when generated. A Contribution can occur at most once in a statement item.
- CompensationAdjustment records signed amount, reason, responsible user, and creation timestamp separately from the original statement.
- Payment refers only to CompensationStatement and has no `factory_id` or `operator_id`. Multiple partial payments are allowed.
- Payment status is restricted to `PENDING` and `COMPLETED`; a check enforces `PENDING => paid_at IS NULL` and `COMPLETED => paid_at IS NOT NULL`.
- Payment totals must not exceed outstanding statement balance. Cross-row balance and ACTIVE contribution capacity are validated transactionally with locking or equivalent serialization, not by a row-only CHECK.
- Money uses exact decimal types. Currency and adjustment precision policy still need agreement.

## 8. Notifications and audit history

Notification rows are persisted in PostgreSQL with factory, recipient user, type, title, message, read flag, and creation time. The recipient must be a member of the same factory. Flutter retrieves notifications through authenticated API calls. Push notifications and their provider are outside initial scope.

AuditLog is append-only at the application level. It records factory, actor, entity type and ID, action, old/new values, reason, timestamp, and optional correlation ID. A null actor may be used only for system-generated events. Withdrawal and other relevant changes preserve both the responsible actor and before/after values.

## 9. Tenant integrity

Tenant filtering in FastAPI is required but is not sufficient by itself. The relational design should use composite unique keys and foreign keys containing `factory_id` where a relationship crosses tenant-owned records. The ERD notes proposed tenant keys and identifies the special case of Payment, whose tenant comes through CompensationStatement.

At minimum, enforce factory consistency for Membership/Role, Operator, Terminal, Batch/BatchTemplate, BatchVariant, Operation, OperationVariant, Contribution, CompensationStatement, StatementItem, CompensationAdjustment, Payment actor, Notification, and AuditLog. In particular, Operation and BatchVariant referenced by OperationVariant must belong to the same Batch; notification recipient and audit/financial actors must be members of the referenced Factory. Where conventional FKs cannot express membership checks, evaluate database triggers or equivalent database-enforced constraints. Do not rely only on application filters.

## 10. Requirements reconciliation and remaining conflicts

See `docs/architecture/Traza_Reconciliation_Report.md` for the detailed audit. Requirements were reviewed but not modified.

- RF-33 can be implemented without a new correction entity by updating eligible contribution values with an authorized actor, reason, and append-only old/new AuditLog history. The precise correction transaction/workflow remains to be defined.
- RF-34 aligns with CompensationAdjustment and does not require a special-event workflow.
- CON-25 excludes a separate special production event workflow. RF-33 (contribution corrections) and RF-34 (compensation adjustments) describe ordinary traceable corrections, not special production events; there is no direct contradiction unless RF-34 is interpreted as requiring a special-event-specific adjustment path, which is not in the approved model.
- RF-41 still requires in-app and push notifications; the approved initial scope excludes push. This is a direct unresolved requirements conflict. Do not edit requirements without approval.
- RF-57 and CON-27 define the threshold and temporary block but do not define lockout duration or compatible persistence under the CON-20 Operator attribute limit.
- The requirements do not settle Batch internal-code format/uniqueness scope, currency/rounding and adjustment amount precision, or the authoritative statement period policy used for uniqueness.
