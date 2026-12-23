"""Translation of deliberate PostgreSQL trigger rejections into HTTP errors."""

from fastapi import HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import DBAPIError, IntegrityError

# PostgreSQL reports this routine for errors raised by a PL/pgSQL RAISE, as
# opposed to, for example, a missing table GRANT, which must stay a 500.
_RAISED_BY_TRIGGER = "exec_stmt_raise"
# What our triggers raise on purpose: a broken rule, a missing reference or a
# record that may no longer change.
_TRIGGER_CONFLICTS = {"23514", "23503", "55000"}
# Constraints a legitimate request can run into, for example by losing a race.
# Any other violation is a defect and must surface as a server error.
EXPECTED_CONFLICT_CONSTRAINTS = frozenset({
    "uq_roles_factory_lower_name",
    "uq_role_permissions_pair",
    "fk_memberships_role_factory",
    "uq_factory_invitations_pending",
    "uq_terminals_factory_name",
    "uq_operation_variants_operation_variant",
    # Production templates: two creations of one name, or a deletion that loses a race with a batch
    # created from the template (the services check first; these are the last safety net).
    "uq_batch_templates_factory_name",
    "fk_batches_template_factory",
    "batches_template_id_fkey",
})


# PostgreSQL gave up one of two transactions that were waiting for each other, or could
# not serialize them. Nothing was written and trying again is safe.
_RETRY_SQLSTATES = {"40P01", "40001"}
RETRY_DETAIL = "The request collided with another change; try again"


def database_http_error(exc: DBAPIError, *, forbidden: str, conflict: str) -> HTTPException:
    """Return the HTTP error for an expected rejection; re-raise anything else."""
    diag = getattr(exc.orig, "diag", None)
    if getattr(exc.orig, "sqlstate", None) in _RETRY_SQLSTATES:
        return HTTPException(status_code=409, detail=RETRY_DETAIL)
    raised = getattr(diag, "source_function", None) == _RAISED_BY_TRIGGER
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if raised and sqlstate == "42501":
        return HTTPException(status_code=403, detail=forbidden)
    expected = (
        isinstance(exc, IntegrityError)
        and getattr(diag, "constraint_name", None) in EXPECTED_CONFLICT_CONSTRAINTS
    )
    if expected or (raised and sqlstate in _TRIGGER_CONFLICTS):
        return HTTPException(status_code=409, detail=conflict)
    raise exc


class RedactedValidationRoute(APIRoute):
    """Route class whose 422 answers never repeat what the client sent.

    FastAPI's default validation error carries the offending ``input``; on the
    sign-in and registration routes that can be the password in clear text.
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as error:
                safe = [
                    {key: value for key, value in item.items() if key not in ("input", "ctx", "url")}
                    for item in error.errors()
                ]
                return JSONResponse(status_code=422, content={"detail": jsonable_encoder(safe)})

        return handler
