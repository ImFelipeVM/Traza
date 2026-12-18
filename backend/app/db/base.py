from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base metadata for future SQLAlchemy models."""


# Keep metadata complete for Alembic autogeneration and model consumers.
import app.models  # noqa: E402,F401

from app.db.postgresql_integrity import register_postgresql_integrity  # noqa: E402

register_postgresql_integrity(Base.metadata)

