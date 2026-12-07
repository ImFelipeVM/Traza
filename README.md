# Traza

Traza is a modular application for managing operations in manufacturing
companies. The repository contains the Python backend, project requirements,
and product and architecture documentation.

## Repository layout

- `backend/`: FastAPI backend, PostgreSQL configuration, SQLAlchemy session
  management, Alembic setup, and infrastructure tests.
- `docs/requirements/`: product requirements.
- `docs/architecture/`: system context and architecture documentation.

## Backend setup

The backend reads `DATABASE_URL` from the process environment or
`backend/.env`. Copy the example file and set the PostgreSQL connection URL:

```powershell
Copy-Item backend/.env.example backend/.env
```

The `.env` file and other local secret files are ignored by Git. Keep real
credentials out of `.env.example` and committed files.

Run the following commands from the `backend/` directory. The API command uses
the repository's root `venv`:

```powershell
..\venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

`GET /health` returns HTTP 200 when PostgreSQL answers `SELECT 1`, and HTTP 503
when the database is unavailable.

## Migrations and tests

Alembic uses the same database URL as the application and
`app.db.base.Base` metadata. No application models or migration revisions are
included yet. After adding models, create and apply migrations from `backend/`:

```powershell
alembic revision --autogenerate -m "describe schema change"
alembic upgrade head
```

Run the backend infrastructure tests from `backend/`:

```powershell
..\venv\Scripts\python.exe -m unittest discover -s tests -v
```
