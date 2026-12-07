
# Traza — AI Agent Instructions

## 1. Project Overview

Traza is a multi-tenant manufacturing operations management platform.

Its initial purpose is to help manufacturing businesses register production contributions, manage production orders, calculate individual compensation, and track payments.

The authoritative requirements document is:

`docs/requirements/requirements.md`

Always consult it before implementing or changing functionality. It takes precedence over assumptions, previous discussions, and agent suggestions.

## 2. Approved Technology Stack

The following stack is approved:

- Frontend: Flutter
- Backend: Python + FastAPI
- Database: PostgreSQL
- ORM: SQLAlchemy 2.0
- Migrations: Alembic
- Containers: Docker

Do not replace, extend, or introduce architectural technologies without Felipe's approval.

Prefer a modular monolith. Do not introduce microservices or unnecessary infrastructure.

## 3. Agent Responsibilities

- Codex: Primarily responsible for implementation.
- Claude Code: Primarily responsible for reviewing implementations, identifying issues, proposing corrections, and implementing approved corrections.
- GitHub Copilot: Assistant for editor-related tasks, configuration, and development support.

All agents may implement code when assigned.

The user is the Product Owner and makes final product and architectural decisions.

## 4. Task Scope and Authorization

Agents may freely:
- Read and inspect project files.
- Analyze code and architecture.
- Run commands that do not modify project state.
- Identify bugs, risks, and inconsistencies.
- Propose improvements.

Agents may modify files only within the scope of an explicitly assigned and authorized task.

If a modification is necessary to complete the assigned task, it is authorized.

If work requires something outside the assigned scope:
1. Stop before making that modification.
2. Explain why it is necessary.
3. Identify the affected files or components.
4. Explain the proposed change and its implications.
5. Request authorization through the agent's normal notification or approval mechanism.
6. Resume only after approval.

Do not interpret a task as authorization for unrelated improvements or refactoring.

## 5. Changes and Dependencies

Do not:
- Install new dependencies without approval.
- Change the approved technology stack.
- Modify architecture decisions without approval.
- Delete or overwrite unrelated work.
- Modify files outside the task scope.
- Make assumptions about unresolved product requirements.

Before making an out-of-scope change, explain:
- Objective.
- Files affected.
- Proposed modifications.
- New dependencies, if any.
- Tests required.
- Risks and implications.

## 6. Git and Deployment Restrictions

Explicit approval is required before:
- Creating commits.
- Pushing to GitHub.
- Merging branches.
- Deploying the application.
- Modifying remote repositories or environments.

Never perform these actions automatically.

## 7. Architecture and Product Decisions

The requirements document is the primary source of truth.

If requirements are ambiguous, incomplete, contradictory, or technically problematic:
- Identify the issue.
- Explain its consequences.
- Propose a solution.
- Wait for the user's decision.

Do not silently invent business rules.

Multi-tenancy is a fundamental architectural requirement. Factory data must be isolated and tenant access enforced on the backend.

## 8. Code Quality

Follow these principles:

- Write clear, maintainable, modular code.
- Use English for code, identifiers, class names, function names, and technical documentation.
- Prefer explicit and readable implementations over unnecessary abstraction.
- Apply appropriate separation of concerns.
- Validate inputs and handle errors.
- Never expose credentials, secrets, or environment variables.
- Avoid hardcoded configuration values.
- Follow security best practices.
- Do not introduce unnecessary complexity.

## 9. Testing

Run tests relevant to the assigned task.

Do not modify unrelated tests or expand the test scope without authorization.

Do not claim that something works unless it has been verified.

Report:
- Tests executed.
- Results.
- Known limitations.
- Tests not executed and why.

## 10. Documentation

Update relevant documentation whenever a task changes:
- Functional behavior.
- Architecture.
- API endpoints.
- Database models or relationships.
- Configuration.
- Important development procedures.

Keep documentation consistent with the actual implementation.

## 11. Communication

Use Spanish as the primary language when communicating with Felipe.

Retain English for:
- Programming terminology.
- Code and identifiers.
- Technical concepts where English is more precise.
- Conventional names used by development tools.

Explain technical decisions clearly and concisely.

Do not overwhelm the user with unnecessary questions. Ask only when a decision or missing requirement blocks progress.

## 12. Task Completion Report

At the end of each task, report:

1. What was implemented.
2. Files created or modified.
3. Important technical decisions.
4. Tests executed and their results.
5. Remaining issues or limitations.
6. Any decisions requiring the user's attention.

Do not commit, push, merge, or deploy as part of task completion unless explicitly authorized.
