import unittest
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.api.errors import database_http_error


def database_error(kind, sqlstate: str, source_function: str):
    original = Exception(sqlstate)
    original.sqlstate = sqlstate
    original.diag = SimpleNamespace(source_function=source_function)
    return kind("statement", {}, original)


class DatabaseHttpErrorTests(unittest.TestCase):
    def translate(self, error):
        return database_http_error(error, forbidden="denied", conflict="conflict")

    def test_expected_rejections_become_controlled_responses(self) -> None:
        cases = (
            (database_error(ProgrammingError, "42501", "exec_stmt_raise"), 403),
            (database_error(ProgrammingError, "55000", "exec_stmt_raise"), 409),
            (database_error(IntegrityError, "23505", "_bt_check_unique"), 409),
        )
        for error, status in cases:
            with self.subTest(sqlstate=error.orig.sqlstate):
                self.assertEqual(self.translate(error).status_code, status)

    def test_infrastructure_errors_are_not_disguised(self) -> None:
        # A missing table GRANT shares SQLSTATE 42501 with the trigger rejection.
        error = database_error(ProgrammingError, "42501", "aclcheck_error")
        with self.assertRaises(ProgrammingError):
            self.translate(error)


if __name__ == "__main__":
    unittest.main()
