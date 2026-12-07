import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes.health import health_check
from app.core.config import Settings
from app.db import session as db_session
from app.main import app


class SettingsTests(unittest.TestCase):
    def test_database_url_is_required(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
            Settings.from_environment({})

    def test_database_url_is_loaded_from_environment(self) -> None:
        settings = Settings.from_environment({"DATABASE_URL": "postgresql+psycopg://example"})
        self.assertEqual(settings.database_url, "postgresql+psycopg://example")


class DatabaseDependencyTests(unittest.TestCase):
    def test_session_is_closed_after_dependency_finishes(self) -> None:
        mocked_session = Mock()
        with patch.object(db_session, "SessionLocal", return_value=mocked_session):
            dependency = db_session.get_db()
            self.assertIs(next(dependency), mocked_session)
            with self.assertRaises(StopIteration):
                next(dependency)
        mocked_session.close.assert_called_once_with()


class HealthCheckTests(unittest.TestCase):
    def test_health_endpoint_is_registered(self) -> None:
        paths = set(app.openapi()["paths"])
        self.assertIn("/health", paths)

    def test_health_check_reports_database_available(self) -> None:
        db = Mock()
        self.assertEqual(health_check(db), {"status": "ok", "database": "ok"})
        db.execute.assert_called_once()

    def test_health_check_returns_503_when_database_fails(self) -> None:
        db = Mock()
        db.execute.side_effect = SQLAlchemyError("database unavailable")
        with self.assertRaises(HTTPException) as raised:
            health_check(db)
        self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
