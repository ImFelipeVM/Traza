"""Translation of deliberate PostgreSQL trigger rejections into HTTP errors."""

from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError, IntegrityError

# PostgreSQL reports this routine for errors raised by a PL/pgSQL RAISE, as
# opposed to, for example, a missing table GRANT, which must stay a 500.
_RAISED_BY_TRIGGER = "exec_stmt_raise"


def database_http_error(exc: DBAPIError, *, forbidden: str, conflict: str) -> HTTPException:
    """Return the HTTP error for an expected rejection; re-raise anything else."""
    diag = getattr(exc.orig, "diag", None)
    raised = getattr(diag, "source_function", None) == _RAISED_BY_TRIGGER
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if raised and sqlstate == "42501":
        return HTTPException(status_code=403, detail=forbidden)
    if isinstance(exc, IntegrityError) or (raised and sqlstate == "55000"):
        return HTTPException(status_code=409, detail=conflict)
    raise exc
