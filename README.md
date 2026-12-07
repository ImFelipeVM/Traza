# Traza backend

The backend reads `DATABASE_URL` from the process environment or `backend/.env`.
Copy `.env.example` to `.env` and set a PostgreSQL connection URL. Do not commit
`.env`.

Run the API from this directory with `..\venv\Scripts\python.exe -m uvicorn app.main:app --reload`.
The `GET /health` endpoint returns HTTP 200 when PostgreSQL answers `SELECT 1`,
and HTTP 503 when the database is unavailable.

Alembic is configured to use the same database URL and `app.db.base.Base` metadata.
Create and apply migrations from this directory with `alembic revision --autogenerate`
and `alembic upgrade head`. No application models or migration revisions are
included yet.

Run the infrastructure tests with `..\venv\Scripts\python.exe -m unittest discover -s tests`.
