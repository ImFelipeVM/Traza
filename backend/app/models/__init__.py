"""SQLAlchemy model registry.

Importing this package registers every approved table on ``Base.metadata``.
"""

from app.models.audit import AuditLog
from app.models.auth import AuthSession, OperatorSession
from app.models.compensation import (
    CompensationAdjustment,
    CompensationRule,
    CompensationStatement,
    CompensationStatementItem,
    Payment,
)
from app.models.factory_creation import FactoryCreationRequest
from app.models.identity import (
    Factory,
    Membership,
    Permission,
    Role,
    RolePermission,
    User,
)
from app.models.invitations import FactoryInvitation
from app.models.notifications import Notification
from app.models.operator_auth import (
    OperatorActivation,
    OperatorAuthEvent,
    OperatorAuthThrottle,
    OperatorCode,
)
from app.models.production import (
    Batch,
    BatchCodeCounter,
    BatchTemplate,
    BatchVariant,
    Contribution,
    Operation,
    OperationNote,
    OperationVariant,
    Operator,
    Terminal,
)

__all__ = [
    "AuditLog",
    "AuthSession",
    "Batch",
    "BatchCodeCounter",
    "BatchTemplate",
    "BatchVariant",
    "CompensationAdjustment",
    "CompensationRule",
    "CompensationStatement",
    "CompensationStatementItem",
    "Contribution",
    "Factory",
    "FactoryCreationRequest",
    "FactoryInvitation",
    "Membership",
    "Notification",
    "OperatorActivation",
    "OperatorAuthEvent",
    "OperatorAuthThrottle",
    "OperatorCode",
    "OperatorSession",
    "Operation",
    "OperationNote",
    "OperationVariant",
    "Operator",
    "Payment",
    "Permission",
    "Role",
    "RolePermission",
    "Terminal",
    "User",
]
