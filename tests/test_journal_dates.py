"""Crossref 日期解析回归检查；只使用固定元数据，不抓取或访问数据库。"""
import unittest

from newsagg.journals import parse_date, resolve_date


class ParseDateTests(unittest.TestCase):
    def test_valid_month_ends_are_preserved(self):
        for parts in ([2026, 8, 28], [2026, 8, 29], [2026, 8, 30],
                      [2026, 8, 31], [2026, 4, 30], [2026, 2, 28],
                      [2026, 12, 31]):
            with self.subTest(parts=parts):
                expected = f"{parts[0]:04d}-{parts[1]:02d}-{parts[2]:02d}T00:00:00+00:00"
                self.assertEqual(parse_date([parts]), expected)

    def test_leap_days_follow_gregorian_calendar(self):
        for year in (2000, 2024, 2400):
            with self.subTest(year=year):
                self.assertEqual(parse_date([[year, 2, 29]]),
                                 f"{year}-02-29T00:00:00+00:00")
        for year in (1900, 2026, 2100):
            with self.subTest(year=year):
                self.assertIsNone(parse_date([[year, 2, 29]]))

    def test_missing_month_and_day_default_to_one(self):
        for parts, expected in (
            ([2026], "2026-01-01T00:00:00+00:00"),
            ([2026, 8], "2026-08-01T00:00:00+00:00"),
            ([2026, None, None], "2026-01-01T00:00:00+00:00"),
            ([2026, 8, None], "2026-08-01T00:00:00+00:00"),
        ):
            with self.subTest(parts=parts):
                self.assertEqual(parse_date(parts), expected)
                self.assertEqual(parse_date([parts]), expected)

    def test_missing_interior_components_do_not_shift(self):
        for parts in ([2026, None, 8], [None, 8, 31], [None, None, 31]):
            with self.subTest(parts=parts):
                self.assertIsNone(parse_date([parts]))

    def test_invalid_calendar_components_are_rejected(self):
        for parts in ([2026, 0, 1], [2026, 13, 1], [2026, -1, 1],
                      [2026, 8, 0], [2026, 8, -1], [2026, 8, 32],
                      [2026, 4, 31], [2026, 2, 30], [0, 1, 1],
                      [-1, 1, 1], [10000, 1, 1], [10 ** 50, 1, 1]):
            with self.subTest(parts=parts):
                self.assertIsNone(parse_date([parts]))

    def test_malformed_or_empty_parts_are_rejected_without_raising(self):
        for parts in (None, [], [[]], [[None]], "2026-08-31", 2026,
                      {"year": 2026}, [[2026, "August", 31]],
                      [[2026, 8.5, 31]], [[True, 8, 31]],
                      [[2026, 8, {}]], [[2026, 8, 31, 12]]):
            with self.subTest(parts=parts):
                self.assertIsNone(parse_date(parts))

    def test_integer_strings_remain_supported(self):
        self.assertEqual(parse_date([["2026", "08", "31"]]),
                         "2026-08-31T00:00:00+00:00")


class ResolveDateTests(unittest.TestCase):
    def test_valid_publication_date_takes_priority(self):
        self.assertEqual(resolve_date({
            "published": {"date-parts": [[2026, 8, 31]]},
            "created": {"date-parts": [[2026, 8, 29]]},
        }), ("2026-08-31T00:00:00+00:00", False))

    def test_month_precision_publication_date_takes_priority(self):
        self.assertEqual(resolve_date({
            "published": {"date-parts": [[2026, 8]]},
            "created": {"date-parts": [[2026, 8, 31]]},
        }), ("2026-08-01T00:00:00+00:00", False))

    def test_year_only_publication_uses_created(self):
        self.assertEqual(resolve_date({
            "published": {"date-parts": [[2026]]},
            "created": {"date-parts": [[2026, 8, 31]]},
        }), ("2026-08-31T00:00:00+00:00", True))

    def test_invalid_or_missing_publication_uses_valid_created(self):
        for published in (None, {}, {"date-parts": [[2026, 2, 30]]},
                          {"date-parts": [[2026, None, 8]]},
                          {"date-parts": [[2026, "August", 31]]}):
            with self.subTest(published=published):
                self.assertEqual(resolve_date({
                    "published": published,
                    "created": {"date-parts": [[2024, 2, 29]]},
                }), ("2024-02-29T00:00:00+00:00", True))

    def test_invalid_created_does_not_discard_valid_publication_year(self):
        for created in (None, {}, {"date-parts": [[2026, 2, 30]]},
                        {"date-parts": [["unknown"]]}):
            with self.subTest(created=created):
                self.assertEqual(resolve_date({
                    "published": {"date-parts": [[2026]]}, "created": created,
                }), ("2026-01-01T00:00:00+00:00", False))

    def test_no_usable_date_returns_none_without_claiming_fallback(self):
        for item in ({}, {"published": None, "created": None},
                     {"published": {"date-parts": [[2026, 2, 30]]},
                      "created": {"date-parts": [[2026, 4, 31]]}}):
            with self.subTest(item=item):
                self.assertEqual(resolve_date(item), (None, False))


if __name__ == "__main__":
    unittest.main()
