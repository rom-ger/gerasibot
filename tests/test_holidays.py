import unittest
from datetime import date

from gerasibot.holidays import Holiday, parse_holiday


class HolidayDatesTests(unittest.TestCase):
    def test_numeric_and_russian_dates(self):
        today = date(2026, 12, 21)
        expected = date(2026, 12, 23)
        for text in (
            "23.12.2026",
            "23.12.26",
            "23/12",
            "23-12-2026",
            "23-12-26",
            "2026-12-23",
            "23  декабря  2026",
            "23 декабря",
            "Послезавтра",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_holiday(text, today), Holiday(expected, expected))
        self.assertEqual(parse_holiday("1.1", today).start, date(2027, 1, 1))

    def test_winter_break_across_years(self):
        expected = Holiday(date(2026, 12, 23), date(2027, 1, 10))
        for text in (
            "23.12.2026-10.01.2027",
            "23.12 — 10.1",
            "23.12–10.01.27",
            "с 23 декабря 2026 по 10 января",
            "с 23 дек. по 10 янв. включительно",
            "23 декабря до 10 января",
            "23/12/26 - 10/01/27",
            "2026-12-23..2027-01-10",
        ):
            for today in (date(2026, 12, 7), date(2026, 12, 29), date(2027, 1, 10)):
                with self.subTest(text=text, today=today):
                    self.assertEqual(parse_holiday(text, today), expected)

    def test_short_and_relative_ranges(self):
        today = date(2026, 12, 30)
        for text in ("30-31.12", "с 30 по 31 декабря", "сегодня–завтра"):
            with self.subTest(text=text):
                self.assertEqual(parse_holiday(text, today), Holiday(today, date(2026, 12, 31)))
        self.assertEqual(parse_holiday("29.02.28", today).start, date(2028, 2, 29))

    def test_invalid_input(self):
        for text in (
            "",
            "23",
            "23.12-",
            "31.11.2026",
            "29.02.27",
            "1.13",
            "завтра утром",
            "23.12.2026-10.01.2026",
            "31–23 декабря",
            "25.12-24.12",
            "23.12, 24.12",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_holiday(text, date(2026, 12, 22))
