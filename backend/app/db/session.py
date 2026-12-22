from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings


def build_engine(url: str, **options):
    """The application's engine. ``hide_parameters`` keeps values (codes, hashes) out of the
    text of database errors, which end up in logs."""
    return create_engine(url, pool_pre_ping=True, hide_parameters=True, **options)


engine = build_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
