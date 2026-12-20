"""Unit tests for calendar fortnights, the transition period and migration 0007."""

import importlib.util
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.services.cadence import (
    first_semi_month_start,
    period_for_date,
    transition_period,
    validate_cadence,
    validate_timezone_name,
)

SEMI = {"unit": "SEMI_MONTH"}
BOGOTA = "America/Bogota"


def dates(day: date, cadence=SEMI, zone: str = BOGOTA) -> tuple[str, str]:
    period = period_for_date(day, timezone_name=zone, cadence=cadence)
    return period.start.date().isoformat(), period.end.date().isoformat()


class TimezoneTests(unittest.TestCase):
    def test_only_exact_iana_keys_are_accepted(self) -> None:
        self.assertEqual(validate_timezone_name(BOGOTA).key, BOGOTA)
        for name in ("America\\Bogota", "America/Bogota.", "america/bogota", "Europe/Lon|don", "a<b",
                     "Factory", "localtime", "America", "UTC+0", "+05:00", "", "x" * 300, "a\x00"):
            with self.subTest(name=name[:20]), self.assertRaises(ValueError):
                validate_timezone_name(name)


class CalendarFortnightTests(unittest.TestCase):
    def test_boundaries_in_months_of_every_length(self) -> None:
        cases = (
            (2026, 2, 28), (2028, 2, 29), (2026, 4, 30), (2026, 1, 31),
        )
        for year, month, last in cases:
            following = date(year, month + 1, 1).isoformat()
            first_half = (date(year, month, 1).isoformat(), date(year, month, 16).isoformat())
            second_half = (date(year, month, 16).isoformat(), following)
            with self.subTest(month=f"{year}-{month}", last_day=last):
                for day, expected in ((1, first_half), (15, first_half), (16, second_half), (last, second_half)):
                    self.assertEqual(dates(date(year, month, day)), expected, day)

    def test_every_day_of_a_leap_year_is_in_exactly_one_period_without_gaps(self) -> None:
        day, previous_end, periods = date(2028, 1, 1), None, []
        while day.year == 2028:
            start, end = dates(day)
            self.assertTrue(start <= day.isoformat() < end)
            if not periods or periods[-1] != (start, end):
                self.assertIn(previous_end, (None, start))
                periods.append((start, end))
                previous_end = end
            day += timedelta(days=1)
        self.assertEqual(len(periods), 24)
        self.assertEqual(periods[-1], ("2028-12-16", "2029-01-01"))

    def test_the_factory_time_zone_decides_the_day(self) -> None:
        instant = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)  # the 15th in Bogota
        here = period_for_date(instant, timezone_name=BOGOTA, cadence=SEMI)
        self.assertEqual(here.start.isoformat(), "2026-12-01T00:00:00-05:00")
        self.assertEqual(here.end.isoformat(), "2026-12-16T00:00:00-05:00")
        there = period_for_date(instant, timezone_name="Europe/Madrid", cadence=SEMI)
        self.assertEqual(there.start.isoformat(), "2026-12-16T00:00:00+01:00")

    def test_daylight_saving_changes_keep_local_midnights(self) -> None:
        period = period_for_date(date(2026, 3, 1), timezone_name="America/New_York", cadence=SEMI)
        self.assertEqual(period.end.astimezone(timezone.utc) - period.start.astimezone(timezone.utc),
                         timedelta(days=15, hours=-1))

    def test_nothing_exists_before_the_first_period(self) -> None:
        cadence = {"unit": "SEMI_MONTH", "anchor_date": "2027-01-01"}
        with self.assertRaisesRegex(ValueError, "before the first period"):
            dates(date(2026, 12, 31), cadence)
        self.assertEqual(dates(date(2027, 1, 1), cadence), ("2027-01-01", "2027-01-16"))
        self.assertEqual(first_semi_month_start(date(2026, 12, 20)), date(2027, 1, 1))

    def test_validation(self) -> None:
        self.assertEqual(validate_cadence(SEMI), SEMI)
        self.assertEqual(validate_cadence({"unit": "SEMI_MONTH", "anchor_date": "2026-12-16"}),
                         {"unit": "SEMI_MONTH", "anchor_date": "2026-12-16"})
        for cadence in ({"unit": "SEMI_MONTH", "interval": 1}, {"unit": "SEMI_MONTH", "anchor_date": "2026-12-15"},
                        {"unit": "SEMI_MONTH", "anchor_date": "16/12/2026"}, {"unit": "FORTNIGHT"},
                        {"unit": "WEEK", "interval": 2}, {"unit": "WEEK", "anchor_date": "2026-12-14"}):
            with self.subTest(cadence=cadence), self.assertRaises(ValueError):
                validate_cadence(cadence)

    def test_every_14_days_is_unchanged(self) -> None:
        cadence = {"unit": "WEEK", "interval": 2, "anchor_date": "2026-12-14"}
        self.assertEqual(dates(date(2026, 12, 31), cadence), ("2026-12-28", "2027-01-11"))


class TransitionPeriodTests(unittest.TestCase):
    FOURTEEN = {"unit": "WEEK", "interval": 2, "anchor_date": "2026-12-07"}

    def cut_end(self, day: date, cadence) -> datetime:
        return period_for_date(day, timezone_name=BOGOTA, cadence=cadence).end

    def test_from_14_days_to_calendar_fortnights(self) -> None:
        last = self.cut_end(date(2026, 12, 8), self.FOURTEEN)  # ends the 21st, mid fortnight
        period = transition_period(last, timezone_name=BOGOTA, cadence=SEMI)
        self.assertEqual((period.start, period.end.date()), (last, date(2027, 1, 1)))
        self.assertEqual(period_for_date(period.end, timezone_name=BOGOTA, cadence=SEMI).start, period.end)

    def test_from_calendar_fortnights_to_14_days(self) -> None:
        last = self.cut_end(date(2026, 12, 1), SEMI)  # ends the 16th
        period = transition_period(last, timezone_name=BOGOTA, cadence=self.FOURTEEN)
        self.assertEqual((period.start, period.end.date()), (last, date(2026, 12, 21)))
        self.assertEqual(period_for_date(period.end, timezone_name=BOGOTA, cadence=self.FOURTEEN).start, period.end)

    def test_a_cut_ending_on_a_boundary_gives_a_full_period(self) -> None:
        last = self.cut_end(date(2026, 12, 20), SEMI)
        period = transition_period(last, timezone_name=BOGOTA, cadence=SEMI)
        self.assertEqual((period.start.date(), period.end.date()), (date(2027, 1, 1), date(2027, 1, 16)))

    def test_a_cut_ending_at_any_instant_leaves_no_gap(self) -> None:
        last = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
        period = transition_period(last, timezone_name=BOGOTA, cadence=SEMI)
        self.assertEqual(period.start, last)
        self.assertEqual(period.end.isoformat(), "2026-12-16T00:00:00-05:00")

    def test_it_needs_an_aware_instant(self) -> None:
        with self.assertRaises(ValueError):
            transition_period(datetime(2026, 12, 10), timezone_name=BOGOTA, cadence=SEMI)


class HardeningMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0007_hardening.py"
        spec = importlib.util.spec_from_file_location("m0007", path)
        self.revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.revision)

    def run_upgrade(self, invalid):
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        bind.exec_driver_sql.return_value.fetchall.return_value = invalid
        with patch.object(self.revision, "op") as op, patch.object(self.revision, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = list(self.revision.REQUIRED_TABLES)
            self.revision.upgrade()
        return [call.args[0] for call in bind.exec_driver_sql.call_args_list]

    def test_chain_and_no_destructive_statements(self) -> None:
        self.assertEqual((self.revision.revision, self.revision.down_revision),
                         ("0007_hardening", "0006_factory_creation"))
        for statement in self.revision.SCHEMA_DDL:
            for word in ("DROP", "DELETE FROM", "UPDATE ", "TRUNCATE"):
                self.assertNotIn(word, statement)
        with self.assertRaises(RuntimeError):
            self.revision.downgrade()

    def test_invalid_rows_stop_it_before_any_change(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no data was changed.*blank name: 2"):
            self.run_upgrade([("factories with a blank name", 2)])

    def test_the_check_runs_first_and_then_every_statement(self) -> None:
        executed = self.run_upgrade([])
        self.assertEqual(
            executed,
            [self.revision.INVALID_ROWS_SQL, *self.revision.SCHEMA_DDL, *self.revision.FUNCTION_DDL],
        )

    def test_metadata_has_the_same_capacity_function(self) -> None:
        from app.db import postgresql_integrity as integrity

        def normal(sql: str) -> str:
            return " ".join(sql.replace("%%", "%").split())

        self.assertEqual(len(self.revision.FUNCTION_DDL), 1)
        self.assertIn(normal(self.revision.FUNCTION_DDL[0]), {normal(sql) for sql in integrity._FUNCTIONS})
        self.assertIn(integrity.CAPACITY_CONSTRAINT, self.revision.FUNCTION_DDL[0])


if __name__ == "__main__":
    unittest.main()
