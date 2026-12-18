import unittest
from datetime import date, timedelta, timezone
from unittest.mock import Mock

from app.services.cadence import (
    period_for_date,
    set_operator_session_idle_timeout,
    validate_cadence,
    validate_timezone_name,
)


class FactoryCadenceTests(unittest.TestCase):
    def test_biweekly_periods_are_half_open_and_anchor_based(self) -> None:
        cadence = {"unit": "WEEK", "interval": 2, "anchor_date": "2024-01-01"}
        period = period_for_date(date(2024, 1, 18), timezone_name="America/Bogota", cadence=cadence)
        self.assertEqual(period.start.isoformat(), "2024-01-15T00:00:00-05:00")
        self.assertEqual(period.end.isoformat(), "2024-01-29T00:00:00-05:00")
        self.assertLess(period.start, period.end)

    def test_period_boundaries_follow_factory_dst(self) -> None:
        cadence = {"unit": "WEEK", "interval": 1, "anchor_date": "2024-03-10"}
        period = period_for_date(date(2024, 3, 12), timezone_name="America/New_York", cadence=cadence)
        self.assertEqual(period.start.isoformat(), "2024-03-10T00:00:00-05:00")
        self.assertEqual(period.end.isoformat(), "2024-03-17T00:00:00-04:00")
        self.assertEqual(
            period.end.astimezone(timezone.utc) - period.start.astimezone(timezone.utc),
            timedelta(days=7, hours=-1),
        )

    def test_invalid_timezone_and_cadence_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            validate_timezone_name("UTC+03:00")
        with self.assertRaises(ValueError):
            validate_cadence({"unit": "WEEK", "interval": True, "anchor_date": "2024-01-01"})
        with self.assertRaises(ValueError):
            validate_cadence({"unit": "WEEK", "interval": 2, "anchor_date": "01/01/2024"})

    def test_unrepresentable_cadence_period_returns_controlled_validation_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "supported date range"):
            period_for_date(
                date(2026, 1, 1),
                timezone_name="America/Bogota",
                cadence={
                    "unit": "DAY",
                    "interval": 10**100,
                    "anchor_date": "2024-01-01",
                },
            )

    def test_operator_idle_timeout_must_fit_postgresql_integer(self) -> None:
        for invalid_timeout in (0, -1, 2_147_483_648, True):
            with self.subTest(timeout=invalid_timeout), self.assertRaises(ValueError):
                set_operator_session_idle_timeout(
                    Mock(),
                    factory_id="factory",
                    actor_user_id="actor",
                    timeout_seconds=invalid_timeout,
                )


if __name__ == "__main__":
    unittest.main()
