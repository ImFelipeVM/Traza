from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base metadata for future SQLAlchemy models."""


# Keep metadata complete for Alembic autogeneration and model consumers.
import app.models  # noqa: E402,F401

