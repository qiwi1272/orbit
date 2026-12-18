"""Headless tests for 7-day plan countdowns, quota bars, and table column sorting."""
import datetime
import unittest

import orbit
from orbit import desk


class UIPolishTests(unittest.TestCase):
    def test_seven_day_countdown_boundary(self):
        now = desk.local_stamp(datetime.date(2030, 5, 1), 12, 0)
        self.assertEqual(desk.plan_label({"event": "Renews", "plan_end": "2030-05-08"}, now), "Renews 08 May (7d left)")
        self.assertEqual(desk.plan_label({"event": "Renews", "plan_end": "2030-05-09"}, now), "Renews 09 May")
        self.assertEqual(desk.plan_label({"event": "Expires", "plan_end": "2030-05-01"}, now), "Expires today")

    def test_quota_fraction_and_bar_colors(self):
        self.assertAlmostEqual(orbit.quota_fraction("82.5%"), 0.825)
        self.assertAlmostEqual(orbit.quota_fraction("0.0%"), 0.0)
        self.assertIsNone(orbit.quota_fraction("1,200"))
        self.assertEqual(orbit.quota_bar_color(0.75), orbit.MINT)
        self.assertEqual(orbit.quota_bar_color(0.30), orbit.COLORS["soon"])
        self.assertEqual(orbit.quota_bar_color(0.10), orbit.COLORS["late"])
        self.assertEqual(orbit.quota_bar_color(0.90, stale=True), orbit.COLORS["soon"])

    def test_column_sort_keys(self):
        now = desk.local_stamp(datetime.date(2030, 5, 1), 12, 0)
        r1 = {"id": 1, "label": "Beta", "email": "b@example.org", "product": "AI Pro", "tier": None,
              "event": "Expires", "plan_end": "2030-06-01", "plan_renew": None, "quota_at": 200}
        r2 = {"id": 2, "label": "Alpha", "email": "a@example.org", "product": "Unspecified", "tier": "Free",
              "event": "Promotion", "plan_end": "2030-07-01", "plan_renew": "2030-05-10", "quota_at": 100}
        g1 = {"5-hour": ("20.0%", None), "Weekly": ("80.0%", None)}
        g2 = {"5-hour": ("90.0%", None)}
        self.assertLess(orbit.row_sort_key("Account", r2, g2, now), orbit.row_sort_key("Account", r1, g1, now))
        self.assertLess(orbit.row_sort_key("Plan date", r2, g2, now), orbit.row_sort_key("Plan date", r1, g1, now))
        self.assertLess(orbit.row_sort_key("5-hour", r1, g1, now), orbit.row_sort_key("5-hour", r2, g2, now))
        self.assertLess(orbit.row_sort_key("Weekly", r1, g1, now), orbit.row_sort_key("Weekly", r2, g2, now))
        self.assertLess(orbit.row_sort_key("Last reading", r2, g2, now), orbit.row_sort_key("Last reading", r1, g1, now))
