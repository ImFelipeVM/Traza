"""Request dependencies for database access and authenticated identities."""

from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.authentication import AuthenticatedPrincipal, load_and_touch_session
from app.services.operator_authentication import OperatorPrincipal, load_and_touch_operator_session

_bearer = HTTPBearer(auto_error=False)


def get_current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> AuthenticatedPrincipal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Authentication required")
    principal = load_and_touch_session(db, token=credentials.credentials)
    if principal is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    db.commit()
    return principal


def get_operator_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    terminal_credential: str | None = Header(default=None, alias="X-Terminal-Credential"),
    db: Session = Depends(get_db),
) -> OperatorPrincipal:
    if credentials is None or credentials.scheme.lower() != "bearer" or terminal_credential is None:
        raise HTTPException(status_code=401, detail="Operator authentication required")
    principal = load_and_touch_operator_session(
        db, token=credentials.credentials, terminal_credential=terminal_credential
    )
    if principal is None:
        raise HTTPException(status_code=401, detail="Invalid or expired Operator session")
    # Keep the OperatorSession row lock until the contribution route commits or
    # rolls back. Otherwise two concurrent requests could both pass auth before
    # either one consumes this one-contribution session.
    return principal
