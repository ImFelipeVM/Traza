import unittest
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from app.api.errors import database_http_error


def database_error(kind, sqlstate: str, source_function: str, constraint: str | None = None):
    original = Exception(sqlstate)
    original.sqlstate = sqlstate
    original.diag = SimpleNamespace(source_function=source_function, constraint_name=constraint)
    return kind("statement", {}, original)


class DatabaseHttpErrorTests(unittest.TestCase):
    def translate(self, error):
        return database_http_error(error, forbidden="denied", conflict="conflict")

    def test_expected_rejections_become_controlled_responses(self) -> None:
        cases = (
            (database_error(ProgrammingError, "42501", "exec_stmt_raise"), 403),
            (database_error(ProgrammingError, "55000", "exec_stmt_raise"), 409),
            (database_error(IntegrityError, "23505", "_bt_check_unique", "uq_roles_factory_lower_name"), 409),
            (database_error(IntegrityError, "23505", "_bt_check_unique", "uq_role_permissions_pair"), 409),
            (database_error(IntegrityError, "23001", "ri_ReportViolation", "fk_memberships_role_factory"), 409),
            (database_error(IntegrityError, "23514", "exec_stmt_raise"), 409),
            (database_error(IntegrityError, "23503", "exec_stmt_raise"), 409),
        )
        for error, status in cases:
            with self.subTest(sqlstate=error.orig.sqlstate):
                self.assertEqual(self.translate(error).status_code, status)

    def test_unexpected_integrity_violations_are_not_conflicts(self) -> None:
        cases = (
            database_error(IntegrityError, "23505", "_bt_check_unique", "uq_users_email"),
            database_error(IntegrityError, "23505", "_bt_check_unique"),
            database_error(IntegrityError, "23502", "ExecConstraints"),
            database_error(IntegrityError, "23514", "ExecConstraints", "ck_factories_status"),
            database_error(IntegrityError, "23503", "ri_ReportViolation", "fk_roles_factory"),
        )
        for error in cases:
            with self.subTest(sqlstate=error.orig.sqlstate, constraint=error.orig.diag.constraint_name):
                with self.assertRaises(IntegrityError):
                    self.translate(error)

    def test_a_deadlock_or_serialization_failure_is_a_retryable_conflict_never_a_500(self) -> None:
        for sqlstate in ("40P01", "40001"):
            with self.subTest(sqlstate=sqlstate):
                error = self.translate(database_error(OperationalError, sqlstate, "DeadLockReport"))
                self.assertEqual(error.status_code, 409)
                self.assertIn("try again", error.detail)

    def test_infrastructure_errors_are_not_disguised(self) -> None:
        # A missing table GRANT shares SQLSTATE 42501 with the trigger rejection.
        error = database_error(ProgrammingError, "42501", "aclcheck_error")
        with self.assertRaises(ProgrammingError):
            self.translate(error)


if __name__ == "__main__":
    unittest.main()
