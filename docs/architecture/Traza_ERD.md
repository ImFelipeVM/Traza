# Traza ERD — Approved Logical Model

This Mermaid file is the editable logical ERD source. `Traza_ERD.svg` and `Traza_ERD.pdf` are visual exports. Regenerate both from the repository root with `python -B docs/architecture/render_erd.py`. The standard-library renderer reads the Mermaid entities and relationships in this file. The ERD describes PostgreSQL design; it is not the ORM implementation or a migration.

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
    AuthSession {
        UUID id PK
        UUID user_id FK "NOT NULL"
        CHAR token_hash UK "NOT NULL; SHA-256 of opaque bearer token"
        TIMESTAMPTZ created_at "NOT NULL"
        TIMESTAMPTZ last_seen_at "NOT NULL"
        TIMESTAMPTZ expires_at "NOT NULL; 15-day idle expiry"
        TIMESTAMPTZ revoked_at "NULL"
    }
    OperatorSession {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        UUID operator_id FK "NOT NULL; same Factory"
        UUID terminal_id FK "NOT NULL; same Factory"
        VARCHAR token_hash UK "NOT NULL; SHA-256 opaque token"
        TIMESTAMPTZ created_at "NOT NULL"
        TIMESTAMPTZ last_seen_at "NOT NULL"
        TIMESTAMPTZ expires_at "NOT NULL; Factory idle setting"
        TIMESTAMPTZ revoked_at "NULL; consumed after one contribution"
    }
    Factory {
        UUID id PK "NOT NULL"
        VARCHAR name "NOT NULL"
        VARCHAR status "NOT NULL"
        VARCHAR timezone_name "NOT NULL; IANA time zone"
        JSONB production_cut_cadence "NOT NULL; unit, interval, anchor_date"
        JSONB payment_cadence "NOT NULL; independent unit, interval, anchor_date"
        INTEGER operator_session_idle_seconds "NOT NULL; CHECK > 0"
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
        VARCHAR system_key "NULL"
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
    OperatorAuthThrottle {
        UUID factory_id PK, FK
        CHAR credential_fingerprint PK "SHA-256; no plaintext code"
        UUID operator_id FK "NULL for unknown codes"
        TIMESTAMPTZ[] recent_failed_at "NOT NULL; rolling 2-minute window"
        TIMESTAMPTZ locked_until "NULL; 30-minute lockout"
        TIMESTAMPTZ updated_at "NOT NULL"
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
        VARCHAR name "NOT NULL; unique per Factory ignoring case"
        VARCHAR reference_code "NOT NULL; not blank"
        JSONB default_configuration "NOT NULL; JSON object with schema_version 1; max 384 KB as text"
        INTEGER revision "NOT NULL; CHECK >= 1; optimistic concurrency"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    BatchCodeCounter {
        UUID factory_id PK, FK
        BIGINT last_value "NOT NULL; CHECK >= 0"
    }
    Batch {
        UUID id PK
        UUID factory_id FK "NOT NULL"
        VARCHAR batch_code "UQ per Factory; generated as LOT-000001 from BatchCodeCounter"
        UUID template_id FK "NULL; provenance only"
        VARCHAR reference_code "NOT NULL; user input"
        VARCHAR product_name "NOT NULL; user input"
        VARCHAR customer_name "NULL; optional; not blank when present"
        BIGINT total_quantity "NOT NULL; CHECK > 0"
        VARCHAR status "NOT NULL; CHECK IN (OPEN, CLOSED, CANCELLED)"
        UUID created_by FK "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL; generated"
    }
    BatchVariant {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        JSONB attributes "NOT NULL"
        BIGINT quantity "NOT NULL; CHECK > 0"
    }
    Operation {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL"
        VARCHAR name "NOT NULL"
        TEXT description "NULL"
        VARCHAR status "NOT NULL; CHECK IN (OPEN, CLOSED, CANCELLED)"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    OperationVariant {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID batch_id FK "NOT NULL; composite integrity"
        UUID operation_id FK "NOT NULL"
        UUID batch_variant_id FK "NOT NULL"
        BIGINT target_quantity "NOT NULL; CHECK > 0"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Contribution {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID client_request_id "NOT NULL; client idempotency key; UNIQUE per Factory"
        UUID operation_variant_id FK "NOT NULL"
        UUID operator_id FK "NOT NULL"
        UUID terminal_id FK "NOT NULL"
        BIGINT quantity "NOT NULL; CHECK > 0 and <= 1,000,000"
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
        UUID operator_id FK "NOT NULL; statement Operator snapshot"
        UUID contribution_id FK "NOT NULL; UQ"
        DECIMAL applied_rate "NOT NULL; CHECK > 0"
        BIGINT quantity "NOT NULL; CHECK > 0"
        DECIMAL amount "NOT NULL; CHECK > 0"
        CHAR currency "NULL; currency source unresolved"
    }
    CompensationAdjustment {
        UUID id PK
        UUID factory_id FK "NOT NULL; tenant key"
        UUID statement_id FK "NOT NULL"
        UUID contribution_id FK "NULL; optional context"
        DECIMAL amount "NOT NULL; signed; zero policy unresolved"
        TEXT reason "NOT NULL"
        UUID recorded_by_user_id FK "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL"
    }
    Payment {
        UUID id PK
        UUID statement_id FK "NOT NULL; tenant and Operator derived here"
        DECIMAL amount "NOT NULL; CHECK > 0"
        VARCHAR status "NOT NULL; PENDING, COMPLETED, or CANCELLED; all transitions allowed by authorization"
        TIMESTAMPTZ paid_at "NULL unless COMPLETED; cleared when leaving COMPLETED"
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
    User ||--o{ AuthSession : authenticates
    Factory ||--o{ OperatorSession : scopes
    Operator ||--o{ OperatorSession : authenticates
    Terminal ||--o{ OperatorSession : binds
    Factory ||--o{ Membership : includes
    Role ||--o{ Membership : assigned
    Factory ||--o{ Role : defines
    Role ||--o{ RolePermission : grants
    Permission ||--o{ RolePermission : assigned
    Factory ||--o{ Operator : registers
    Factory ||--o{ OperatorAuthThrottle : rate_limits
    Operator o|--o| OperatorAuthThrottle : may_have_throttle
    Factory ||--o{ Terminal : provides
    Factory ||--o{ BatchTemplate : defines
    Factory ||--o| BatchCodeCounter : numbers_batches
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
    Operator ||--o{ CompensationStatementItem : snapshot_owner
    Contribution ||--o| CompensationStatementItem : included_once
    CompensationStatement ||--o{ CompensationAdjustment : adjusts
    Contribution o|--o{ CompensationAdjustment : optional_context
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
- `UNIQUE CompensationStatement(factory_id, operator_id, period_start, period_end)`. The cadence determines half-open instants for configured periods; overlap rules for manually selected ranges remain open.
- `UNIQUE Batch(factory_id, batch_code)`; the Factory scope was explicitly approved by the Product Owner. The code is `LOT-` plus a six-digit number from `BatchCodeCounter`, incremented in the same transaction that creates the Batch (a failed creation gives its number back; two creations never share one).
- `UNIQUE Contribution(factory_id, client_request_id)`: the client's idempotency key. The server's own `Contribution.id` is distinct.
- `UNIQUE BatchTemplate(factory_id, lower(name))`; `BatchTemplate.revision >= 1`; `default_configuration` must be a JSON object with a positive integer `schema_version` (currently 1) and at most 393,216 bytes as text. `Batch.template_id` is a same-Factory FK with `ON DELETE RESTRICT`, so a used template cannot be deleted; `BatchTemplate.id` and `factory_id` are immutable.
- Positive constraints apply to all production/statement-item quantities, compensation rates, statement-item amounts, and payment amounts. The original `CompensationStatement.total_amount` is independently constrained to `>= 0`. Separately, `total_amount + SUM(CompensationAdjustment.amount)` must remain `>= 0`; reject an adjustment that would make the adjusted net negative. Adjustment amounts remain signed; whether zero-valued adjustments are allowed remains unresolved.
- `Contribution.status` is restricted to `ACTIVE` or `WITHDRAWN` only.
- `SUM(BatchVariant.quantity) = Batch.total_quantity`, with at least one BatchVariant per Batch.
- Only ACTIVE contributions consume capacity: `SUM(ACTIVE Contribution.quantity) <= OperationVariant.target_quantity`.
- `OperationVariant.target_quantity <= BatchVariant.quantity`, and a BatchVariant cannot be reduced below the largest target set on it. A general operation covers every variant of the Batch; a specific one lists variants with their targets.
- Batch and Operation status are `OPEN`, `CLOSED` or `CANCELLED`. Allowed changes: OPEN to CLOSED, OPEN to CANCELLED, CLOSED to OPEN; CANCELLED is final. Cancelling requires no ACTIVE contribution. An Operation is created OPEN, only in an OPEN Batch, and reopened only while its Batch is OPEN. Closing a Batch never changes its Operations.
- Per Batch: at most 100 Operations and 5,000 OperationVariant rows, counting Operations of every status. Statement-level PostgreSQL triggers on insert enforce this under a per-Batch advisory lock; an excess is a 409.
- A Production Cut is represented by CompensationStatement with actual, half-open `period_start`/`period_end` instants. Factory stores IANA `timezone_name` and independent JSONB `production_cut_cadence` / `payment_cadence` objects shaped as `{unit, interval, anchor_date}`; e.g. WEEK interval 1 or 2. Period boundaries are derived in the Factory time zone. Changing configuration never rewrites existing statement periods. No automatic scheduler is implied. Payroll is future low-priority scope and is not modeled.
- Batch variant totals and active contribution capacity are guarded with PostgreSQL triggers and parent-row locks so concurrent writes serialize. Payments are administrative tracking records: no balance is reserved and payment totals never block a write. The service may return a warning when cumulative COMPLETED payments exceed original statement total plus signed adjustments; PENDING and CANCELLED are excluded.
- Payment status is PENDING, COMPLETED, or CANCELLED; no status is terminal. Authorized actions may transition between states, including COMPLETED back to PENDING. Each transition requires responsible user, reason, timestamp, and AuditLog old/new status. `paid_at` is set only while COMPLETED. For warnings, compare SUM(COMPLETED Payment.amount) to original statement total plus signed adjustments; warn when the completed sum exceeds net compensation, but never block or reserve a balance. PENDING/CANCELLED are excluded; recompute after a COMPLETED payment leaves that state.
- A Production Cut's historical calculation basis and actual period remain stable. Payroll calculations are future low-priority scope and have no entities in this ERD. Currency, precision, rounding, zero-valued item/adjustment semantics, and the encoding of additional calendar units remain unresolved.
- The suggested `NUMERIC(12,2)`/`NUMERIC(12,4)` scales are provisional design values pending approval of currency and rounding policy.

## Tenant-integrity implementation notes

Use composite unique keys such as `(id, factory_id)` and tenant-bearing foreign keys where needed. Membership role, Operator, Terminal, BatchTemplate, Batch, BatchVariant, Operation, OperationVariant, Contribution, statement, statement item, adjustment, Notification, and AuditLog must not form cross-Factory references. In particular, Operation and BatchVariant in an OperationVariant must share the same Batch. A StatementItem snapshots `operator_id`; a trigger checks that the contribution belonged to this Operator when the item was created. An optional adjustment contribution must be in the same Factory and belong to the statement Operator. Notification recipients and financial actors must be active members with the required RBAC permission. Payment intentionally has no `factory_id` or `operator_id`; they derive through the statement. PostgreSQL triggers enforce membership, financial, and cross-row rules that ordinary FKs cannot express.

## Security and scope notes

- `Operator.pin_hash` contains only a secure Argon2id hash. Terminal credentials remain separate.
- Opaque administrative sessions store only SHA-256 token digests, refresh expiry to 15 days after activity, and support individual and account-wide revocation. The authenticated actor is derived from the bearer session, never a request field.
- Operator sessions store only opaque-token digests and bind an active Operator to one same-Factory Terminal; they are not linked to a specific Operation. They refresh a Factory-configured idle timeout and are revoked only when one Contribution successfully commits; a failed submission leaves the session usable. The session row remains locked from authentication through the contribution commit to prevent concurrent reuse. After success, the shared screen returns to identification. A new contribution always requires new Operator code/PIN identification.
- RF-57/CON-27: five failed PIN attempts in any rolling two-minute interval cause a 30-minute lockout. PostgreSQL stores recent attempt timestamps outside Operator; a locked row serializes each check/update. Notify active Owner memberships of the Factory when a known Operator is locked. CON-20 continues to limit Operator attributes to code, name, Argon2id PIN hash, status, and creation date.
- Contribution withdrawal is authorized, reasoned, retained, and audited with actor plus previous/new values. No `Discrepancy` or `ContributionCorrection` entity is introduced.
- Contribution corrections, payment status transitions, and Factory setting changes use transaction-local audit context (`traza.actor_user_id`, `traza.reason`). For every payment status transition, `payment.status_changed` stores `{"status": old}` and `{"status": new}` with a required responsible user, reason, and timestamp. The initial schema seeds the approved permission catalog: `contributions.correct`, `payments.manage`, `compensation.adjust`, `factory.settings.manage`, and `operations.manage`. Default RolePermission grants still require a Product Owner-approved matrix.
- New or reactivated ACTIVE Contribution records are accepted only while the Operation is `OPEN`; a PostgreSQL trigger checks this independently of the API service. Existing contribution corrections and withdrawals may proceed after the Operation closes.
- RBAC (migration 0003): the Owner is the one special role, identified by `Role.system_key = 'OWNER'` (never by name; at most one per Factory, any number of Owner memberships). The Owner holds every permission implicitly, including future ones, so it has no RolePermission rows; Supervisor, Accountant and every other role are ordinary customizable roles. Role names are unique per Factory ignoring case. Only Owners administer roles and memberships, with a mandatory reason, and each change is audited (`role.created/updated/deleted`, `role.permission_granted/revoked`, `membership.role_changed`). PostgreSQL rejects modifying or deleting the Owner role and leaving a Factory without an active Owner, serializing concurrent attempts on the Owner role row. Foreign or nonexistent Factory resources answer 404 with the same message; a member who is not an Owner gets 403.
- PostgreSQL guards reject UPDATE/DELETE of CompensationStatement, StatementItem, CompensationAdjustment, Payment, Contribution, and AuditLog history rows; a TRUNCATE trigger protects AuditLog. Application database roles must not own these tables or have privileges to disable/drop triggers. A database owner/superuser can still alter or disable the guards.
- Metadata `create_all()` installs PostgreSQL guards for isolated tests. The review-only Alembic initial schema revision creates tables and constraints without trigger side effects; a second explicit revision installs trigger functions and triggers. Neither revision has been applied.
- CON-25 excludes `SpecialEvent` and participant entities. RF-33 corrections and RF-34 compensation adjustments do not inherently require a separate event workflow; see reconciliation report.
- Notifications are persisted in PostgreSQL and delivered in-app through Flutter/API. Push is excluded from initial scope, in conflict with current RF-41. No discrepancy-case notification workflow is in scope; independent production, statement, payment, and administrative notifications remain.
- Payroll and labor-obligation management is future, low-priority scope only. It has no entity or implementation in this ERD.
