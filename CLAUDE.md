# Traza

@AGENTS.md

Roles, the mandatory workflow, and the rules for Martín, Arjun and Ernesto are in `AGENTS.md` section 3.

## Safety rules that override convenience

- Never run migrations against any database without Felipe's explicit approval.
- Integration tests use only `TRAZA_TEST_DATABASE_URL`, after confirming it points to `traza_test`. Never fall back to the development database.
- Never delete, reset or overwrite database data without explicit approval.
- Report skipped tests as skipped, not passed.
