import unittest

from pydantic import BaseModel, ValidationError

from app.api.types import Reason, ShortText


class Body(BaseModel):
    reason: Reason
    name: ShortText


class ReasonTypeTests(unittest.TestCase):
    def test_a_reason_is_trimmed(self) -> None:
        self.assertEqual(Body(reason="  Short batch  ", name=" N ").reason, "Short batch")

    def test_empty_blank_long_or_nul_values_are_refused(self) -> None:
        for bad in ("", "   ", "x" * 1001, "ab\x00cd"):
            with self.subTest(length=len(bad)):
                with self.assertRaises(ValidationError):
                    Body(reason=bad, name="N")
                with self.assertRaises(ValidationError):
                    Body(reason="ok", name=bad)

    def test_the_limits_themselves_are_accepted(self) -> None:
        self.assertEqual(len(Body(reason="x" * 1000, name="y" * 120).reason), 1000)


if __name__ == "__main__":
    unittest.main()
