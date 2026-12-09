# Traza — Data Model Reconciliation Report

## Scope and sources reviewed

Reviewed repository `AGENTS.md`, `docs/requirements/requirements.md`, the current System Context Diagram, ERD PDF/SVG, and current backend database infrastructure. No AuditCodex report was present in the repository. Backend infrastructure contains only empty SQLAlchemy declarative metadata and session/configuration setup; no domain models or migrations were introduced.

`requirements.md` was reviewed read-only and was not modified. Current editable model is `Traza_ERD.md`; visual exports are `Traza_ERD.svg` and `Traza_ERD.pdf`. Architecture is in `Traza_System_Context_Diagram.md`.

## Reconciliation of approved decisions

| Topic | Updated model and result |
|---|---|
| Batch / ProductionOrder | Batch is the production lot and conceptual ProductionOrder. It directly stores generated `batch_code`, user-entered reference/product/customer names, positive total quantity, status, creator, and generated timestamp. No separate ProductionOrder, Customer, or Product catalog. Batch contains at least one BatchVariant. |
| BatchTemplate | Optional same-Factory source FK; Batch may be direct-created. Template configuration is copied at creation. Template edits cannot change Batch-owned data/history. |
| Operations | Operation belongs to Batch. OperationVariant links Operation and BatchVariant with positive target; pair is unique. Target quantity is not an Operation field. |
| Contributions | References OperationVariant, Operator, Terminal. Allowed states are exactly ACTIVE and WITHDRAWN; only ACTIVE consumes capacity. Withdrawal needs authorized actor and reason, preserves the row, and writes old/new values and actor to AuditLog. Capacity invariant uses `<=`. No Discrepancy or ContributionCorrection. |
| Operator PIN | `pin_hash` is Argon2id only and separate from Terminal credential hash. No plaintext PIN. |
| Lockout state | CON-20 restricts Operator attributes to code, name, hashed PIN, active state, and creation time. Per user clarification, no attempt counters/timestamps are added to Operator; RF-57/CON-27 lockout persistence remains unresolved. Updates must be atomic and rate-limited. |
| Compensation | CompensationStatement retains original values and nullable `generated_by_user_id` only for automated generation. StatementItem retains historical rate/amount. CompensationAdjustment is append-only, signed, reasoned, timestamped, and attributed to User. |
| Payment | Partial payments remain allowed. Payment has only statement relationship, with tenant/Operator derived. Status limited to PENDING/COMPLETED; paid_at null iff pending and present iff completed. Balance is transactional. |
| Notification | Persistent PostgreSQL record tied to Factory and recipient User through same-Factory membership. Flutter retrieves/displays it. Push excluded initially. |
| AuditLog | Append-only application data with actor, factory, entity/action, old/new values, reason, timestamp, optional correlation ID. System actor may be null; user actor must be a Factory member. |
| Special production events | No SpecialEvent or participant entity, consistent with CON-25. |

## Tenant integrity review

The ERD now proposes tenant-bearing composite foreign keys/unique keys for Membership, Operator, Terminal, Batch, Operation, OperationVariant, Contribution, CompensationStatement, CompensationStatementItem, CompensationAdjustment, Notification, and AuditLog. It requires Operation and BatchVariant to share a Batch; recipient and human actors to be members of the referenced Factory; and BatchTemplate provenance to be same-Factory. Payment intentionally derives Factory and Operator from CompensationStatement and has no duplicate tenant columns. User.email is globally unique.

Some tenant rules involve membership existence or sums across rows and cannot be expressed by a simple row CHECK. Database-level composite FKs and, where required, constraint triggers plus transactional locking/serialization are needed; application filters alone are insufficient.

## Requirement conflicts and impacts

### RF-33 and RF-34 versus CON-25

There is no direct conflict in the current requirement text. RF-33 concerns correction of individual production contributions; the model preserves Contribution and records authorized before/after changes in AuditLog without a separate correction entity. RF-34 concerns signed compensation adjustments; CompensationAdjustment covers it without a special-event workflow. CON-25 excludes only a distinct special production event workflow and participant model. If RF-34 was intended to apply only to special events, that interpretation would conflict with CON-25 and needs Product Owner clarification; the requirements currently describe adjustments for discrepancy resolution generally.

### RF-41 versus initial push exclusion

RF-41 requires in-app and push notifications. The approved initial scope excludes push. This is a direct unresolved conflict: documentation follows the new scope decision, but `requirements.md` remains unchanged. Product Owner must authorize changing RF-41 or state a formal scope exception before implementation.

### RF-57/CON-27 and CON-20

Requirements specify five failed PIN attempts in a two-minute window followed by temporary blocking. They do not define the block duration or count scope. CON-20 limits persisted Operator attributes, so lockout fields cannot be added to Operator without revising/clarifying that constraint. Select another approved persistence/rate-limiting location and define its scope, atomicity, and duration.

## Remaining missing decisions / attributes

1. **Batch internal code:** generation is approved, but format, uniqueness scope, and collision handling need specification. Product/reference/customer names are required; exact max lengths and whether blank values are allowed are not defined.
2. **Email uniqueness semantics:** `User.email` is globally unique. Define normalization/case-comparison behavior so equivalent account identifiers cannot bypass uniqueness.
3. **Statement period policy:** unique key is modeled by exact `(factory_id, operator_id, period_start, period_end)`. Confirm whether periods may overlap and what normalized time zone/boundary rules define identity. Manual/custom date ranges in requirements may not correspond to one fixed cadence.
4. **Statement generator nullability:** automated generation is contemplated by nullable `generated_by_user_id`; define how system identity/process and actor are represented in audit history.
5. **Financial values:** confirm currency source, precision/scale, rounding, whether zero-value statement items or zero-valued adjustments are permitted, adjustment reversal policy, and how adjustments affect outstanding payment balance and exports while preserving original statement values. Numeric scales shown in the visual ERD are provisional.
6. **Payment recorder tenancy:** because Payment has no `factory_id`, database enforcement of `recorded_by_user_id` membership in the statement's Factory needs a constraint-trigger design or another approved normalized link.
7. **Audit semantics:** define action catalog and stable `old_values`/`new_values` payload shape; retention/indexing for correlation groups and polymorphic entity IDs. Ordinary Contribution quantity/attribution correction flow should define whether the row is updated with audit history or withdrawn and replaced.
8. **Template lifecycle:** clarify whether source template may be deleted and how provenance FK behaves; copied Batch data/history must remain independent in either policy.
9. **Notification behavior:** define event type catalog, recipient selection and permissions, retention, unread pagination/indexing, and whether a read timestamp is needed beyond `is_read`.
10. **Tenant constraints:** some cited constraints depend on User-to-Factory membership and cross-row conditions. Confirm database mechanisms (composite FK/unique constraints and/or constraint triggers) before SQLAlchemy implementation.
11. **Statement schedules:** RF-22/RF-52 require configurable recurring periods and intended generation date/time, but the model has no schedule/configuration entity or approved storage location. Decide whether this belongs in Factory configuration or a separate persisted schedule before implementing recurring generation.
12. **Administrative sessions:** RF-48/RF-49 require logout-all-devices and expiry after 15 days of inactivity. No session/revocation model is shown. Decide on a persisted session/token-revocation design and define inactivity semantics before implementing these requirements.
13. **Eligible deletion requests:** RF-60 requires an Owner-requested deletion process while preserving legally or operationally retained history. The ERD has no deletion-request workflow. Decide what information may be deleted/anonymized, how requests are recorded, and which relationships/audit records must remain.
14. **Cross-row enforcement:** choose and document the database mechanism for `SUM(BatchVariant.quantity) = Batch.total_quantity`, ACTIVE contribution capacity, and outstanding payment balance. These cannot be secured by ordinary row CHECK constraints; enforce with transactional locks/serialization and/or database constraint triggers.

## Readiness

The ERD captures the approved decisions and is ready for an independent audit. It is not yet a closed implementation contract for the pending behaviors listed above. SQLAlchemy work may proceed only on settled portions, with open fields and constraints kept isolated; do not implement unresolved lockout persistence, push delivery, statement schedules, session revocation, or deletion workflows by assumption. Resolve tenant constraint mechanisms, cross-row enforcement, period identity, financial precision/currency, and Batch code policy before production migrations.
