# Traza ERD — Approved Logical Model

This Mermaid file is the editable logical ERD source. `Traza_ERD.svg` and `Traza_ERD.pdf` are visual exports. It describes PostgreSQL design only; it is not an ORM implementation or migration.

## Entities

```mermaid
erDiagram
    User {
        UUID id PK "NOT NULL"
        VARCHAR email UK "NOT NULL"
        VARCHAR password_hash "NOT NULL"
        VARCHAR status "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Factory {
        UUID id PK "NOT NULL"
        VARCHAR name "NOT NULL"
        VARCHAR status "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Membership {
        UUID id PK "NOT NULL"
        UUID user_id FK "NOT NULL"
        UUID factory_id FK "NOT NULL"
        UUID role_id FK "NOT NULL"
        VARCHAR status "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Role {
        UUID id PK "NOT NULL"
        UUID factory_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        TEXT description "NULL"
    }
    Permission {
        UUID id PK
        VARCHAR code UK "NOT NULL"
        TEXT description "NOT NULL"
    }
    RolePermission {
        UUID id PK
        UUID role_id FK "NOT NULL"
        UUID permission_id FK "NOT NULL"
    }
    Operator {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        VARCHAR operator_code "NOT NULL"
        VARCHAR name "NOT NULL"
        VARCHAR pin_hash "NOT NULL; Argon2id only"
        VARCHAR status "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Terminal {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        VARCHAR status "NOT NULL"
        VARCHAR credential_hash "NOT NULL; separate from Operator PIN"
        TIMESTAMPTZ created_at "NOT NULL"
        TIMESTAMPTZ revoked_at "NULL"
    }
    BatchTemplate {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        VARCHAR reference_code "NOT NULL"
        JSONB default_configuration "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Batch {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        VARCHAR batch_code "UQ; generated"
        UUID template_id FK "NULL; provenance only"
        VARCHAR reference_code "NOT NULL; user input"
        VARCHAR product_name "NOT NULL; user input"
        VARCHAR customer_name "NOT NULL; user input"
        INTEGER total_quantity "NOT NULL; CHECK > 0"
        VARCHAR status "NOT NULL"
        UUID created_by FK "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL; generated"
    }
    BatchVariant {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        JSONB attributes "NOT NULL"
        INTEGER quantity "NOT NULL; CHECK > 0"
    }
    Operation {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        TEXT description "NULL"
        VARCHAR status "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    OperationVariant {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL; composite integrity"
        UUID operation_id FK "NOT NULL"
        UUID batch_variant_id FK "NOT NULL"
        INTEGER target_quantity "NOT NULL; CHECK > 0"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Contribution {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID operation_variant_id FK "NOT NULL"
        UUID operator_id FK "NOT NULL"
        UUID terminal_id FK "NOT NULL"
        INTEGER quantity "NOT NULL; CHECK > 0"
        VARCHAR status "NOT NULL; CHECK IN (ACTIVE, WITHDRAWN) only"
        TIMESTAMPTZ registered_at "NOT NULL"
    }
    OperationNote {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID operation_id FK "NOT NULL"
        UUID user_id FK "NOT NULL"
        TEXT content "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    AuditLog {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID actor_user_id FK "NULL for system actor only"
        VARCHAR entity_type "NOT NULL"
        UUID entity_id "NOT NULL"
        VARCHAR action "NOT NULL"
        JSONB old_values "NULL"
        JSONB new_values "NULL"
        TEXT reason "NULL"
        UUID correlation_id "NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    CompensationRule {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID operation_id FK "NOT NULL"
        VARCHAR calculation_type "NOT NULL"
        DECIMAL rate "NOT NULL; CHECK > 0"
        TIMESTAMPTZ effective_from "NOT NULL"
        TIMESTAMPTZ effective_until "NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    CompensationStatement {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID operator_id FK "NOT NULL"
        TIMESTAMPTZ period_start "NOT NULL"
        TIMESTAMPTZ period_end "NOT NULL; CHECK > period_start"
        DECIMAL total_amount "NOT NULL; CHECK >= 0"
        VARCHAR status "NOT NULL"
        UUID generated_by_user_id FK "NULL only for automated generation"
        TIMESTAMPTZ generated_at "NOT NULL"
    }
    CompensationStatementItem {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID statement_id FK "NOT NULL"
        UUID contribution_id FK "NOT NULL; UQ"
        DECIMAL applied_rate "NOT NULL; CHECK > 0"
        INTEGER quantity "NOT NULL; CHECK > 0"
        DECIMAL amount "NOT NULL; CHECK > 0"
        CHAR currency "NULL; currency source unresolved"
    }
    CompensationAdjustment {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID statement_id FK "NOT NULL"
        DECIMAL amount "NOT NULL; signed; zero policy unresolved"
        TEXT reason "NOT NULL"
        UUID recorded_by_user_id FK "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Payment {
        UUID id PK
        UUID statement_id FK "NOT NULL; tenant and Operator derived here"
        DECIMAL amount "NOT NULL; CHECK > 0"
        VARCHAR status "NOT NULL; PENDING or COMPLETED"
        TIMESTAMPTZ paid_at "NULL iff PENDING; populated iff COMPLETED"
        UUID recorded_by_user_id FK "NOT NULL"
        TEXT notes "NULL"
    }
    Notification {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID recipient_user_id FK "NOT NULL; same-Factory Membership"
        VARCHAR type "NOT NULL"
        VARCHAR title "NOT NULL"
        TEXT message "NOT NULL"
        BOOLEAN is_read "NOT NULL; DEFAULT FALSE"
        TIMESTAMPTZ created_at "NOT NULL"
    }

    User ||--o{ Membership : has
    Factory ||--o{ Membership : includes
    Role ||--o{ Membership : assigned
    Factory ||--o{ Role : defines
    Role ||--o{ RolePermission : grants
    Permission ||--o{ RolePermission : assigned
    Factory ||--o{ Operator : registers
    Factory ||--o{ Terminal : provides
    Factory ||--o{ BatchTemplate : defines
    Factory ||--o{ Batch : owns
    BatchTemplate o|--o{ Batch : optional_source
    User ||--o{ Batch : creates
    Batch ||--|{ BatchVariant : contains
    Batch ||--o{ Operation : has
    Operation ||--o{ OperationVariant : targets
    BatchVariant ||--o{ OperationVariant : applies_to
    OperationVariant ||--o{ Contribution : receives
    Operator ||--o{ Contribution : records
    Terminal ||--o{ Contribution : originates
    Operation ||--o{ OperationNote : has
    User ||--o{ OperationNote : writes
    Factory ||--o{ AuditLog : records
    User o|--o{ AuditLog : acts
    Operation ||--o{ CompensationRule : uses
    Factory ||--o{ CompensationStatement : issues
    Operator ||--o{ CompensationStatement : receives
    User o|--o{ CompensationStatement : generates
    CompensationStatement ||--o{ CompensationStatementItem : contains
    Contribution ||--o| CompensationStatementItem : included_once
    CompensationStatement ||--o{ CompensationAdjustment : adjusts
    User ||--o{ CompensationAdjustment : records
    CompensationStatement ||--o{ Payment : supports
    User ||--o{ Payment : records
    Factory ||--o{ Notification : stores
    User ||--o{ Notification : receives
```

## Unique constraints and cross-row invariants

- `UNIQUE User(email)`; `UNIQUE Membership(user_id, factory_id)`.
- `UNIQUE Operator(factory_id, operator_code)`; `UNIQUE RolePermission(role_id, permission_id)`.
- `UNIQUE OperationVariant(operation_id, batch_variant_id)`.
- `UNIQUE CompensationStatementItem(contribution_id)`.
- `UNIQUE CompensationStatement(factory_id, operator_id, period_start, period_end)`. This period-based identity is the current design; exact period/calendar policy still needs approval.
- Batch internal-code uniqueness scope (global or per Factory) is not settled.
- Positive constraints apply to Batch/BatchVariant/OperationVariant/Contribution/statement-item quantities, compensation rates, statement-item amounts, and payment amounts. Statement totals must be nonnegative. Adjustment amount is signed; whether zero-valued adjustments are allowed remains unresolved.
- `Contribution.status` is restricted to `ACTIVE` or `WITHDRAWN` only.
- `SUM(BatchVariant.quantity) = Batch.total_quantity`.
- Only ACTIVE contributions consume capacity: `SUM(ACTIVE Contribution.quantity) <= OperationVariant.target_quantity`.
- Payment totals must not exceed statement outstanding balance. Both the capacity sum and payment balance require transactional validation/locking or equivalent serialization.
- `Payment.status` is restricted to `PENDING`/`COMPLETED`, with `paid_at IS NULL` iff PENDING and populated iff COMPLETED.
- Exact monetary precision, rounding, currency source, and whether zero-value statement items are valid remain unresolved.
- The suggested `NUMERIC(12,2)`/`NUMERIC(12,4)` scales are provisional design values pending approval of currency and rounding policy.

## Tenant-integrity implementation notes

Use composite unique keys such as `(id, factory_id)` and tenant-bearing foreign keys where needed. Membership role, Operator, Terminal, BatchTemplate, Batch, BatchVariant, Operation, OperationVariant, Contribution, statement, statement item, adjustment, Notification, and AuditLog must not form cross-Factory references. In particular, Operation and BatchVariant in an OperationVariant must share the same Batch. Notification recipient must reference a Membership for its `factory_id`. Actor Membership must be verified for Batch creation, statement generation, payment, adjustment, and audit events. Payment intentionally has no `factory_id` or `operator_id`; they derive through the statement. Use database-enforced composite constraints or triggers for constraints that ordinary FKs cannot express; backend tenant filtering alone is insufficient.

## Security and scope notes

- `Operator.pin_hash` contains only a secure Argon2id hash. Terminal credentials remain separate.
- RF-57/CON-27: five failed attempts within two minutes, then temporary lockout. CON-20 restricts Operator fields to identification code, full name, hashed PIN, active/inactive status, and creation timestamp, so the proposed counters `failed_attempt_count`, `attempt_window_started_at`, and `locked_until` are omitted pending a requirements decision. Rate-limited updates must be atomic. Lockout persistence/scope and duration remain unresolved.
- Contribution withdrawal is authorized, reasoned, retained, and audited with actor plus previous/new values. No `Discrepancy` or `ContributionCorrection` entity is introduced.
- CON-25 excludes `SpecialEvent` and participant entities. RF-33 corrections and RF-34 compensation adjustments do not inherently require a separate event workflow; see reconciliation report.
- Notifications are persisted in PostgreSQL and delivered in-app through Flutter/API. Push is excluded from initial scope, in conflict with current RF-41.
