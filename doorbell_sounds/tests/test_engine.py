import unittest
from datetime import datetime

import engine


def cfg(**kw):
    base = {"automation": True, "presets": {"halloween": {"sound": "boo", "volume": 80},
                                            "xmas": {"sound": "bells", "volume": ""},
                                            "normal": {"sound": "ding", "volume": ""}},
            "schedules": [{"preset": "halloween", "start": "10-20", "end": "11-01"},
                          {"preset": "xmas", "start": "12-01", "end": "01-02"}],
            "default_preset": "normal", "volume": "", "quiet_enabled": False,
            "quiet_start": "22:00", "quiet_end": "07:00", "quiet_volume": 30}
    base.update(kw)
    return base


class Engine(unittest.TestCase):
    def test_off_returns_none(self):
        self.assertIsNone(engine.desired(cfg(automation=False), datetime(2026, 10, 25, 12, 0)))

    def test_date_range(self):
        self.assertEqual(engine.desired(cfg(), datetime(2026, 10, 25, 12, 0))["sound"], "boo")
        self.assertEqual(engine.desired(cfg(), datetime(2026, 10, 25, 12, 0))["volume"], 80)

    def test_year_wrap(self):
        for d in (datetime(2026, 12, 25, 9, 0), datetime(2027, 1, 2, 9, 0), datetime(2027, 12, 1, 9, 0)):
            self.assertEqual(engine.desired(cfg(), d)["sound"], "bells")
        self.assertEqual(engine.desired(cfg(), datetime(2027, 1, 3, 9, 0))["sound"], "ding")

    def test_default_when_nothing_matches(self):
        r = engine.desired(cfg(), datetime(2026, 6, 1, 12, 0))
        self.assertEqual((r["sound"], r["volume"]), ("ding", None))

    def test_no_default_keeps_current(self):
        r = engine.desired(cfg(default_preset=""), datetime(2026, 6, 1, 12, 0))
        self.assertIsNone(r["sound"])

    def test_quiet_hours_cross_midnight(self):
        c = cfg(quiet_enabled=True)
        self.assertEqual(engine.desired(c, datetime(2026, 6, 1, 23, 30))["volume"], 30)
        self.assertEqual(engine.desired(c, datetime(2026, 6, 1, 6, 59))["volume"], 30)
        self.assertIsNone(engine.desired(c, datetime(2026, 6, 1, 7, 1))["volume"])
        self.assertIsNone(engine.desired(c, datetime(2026, 6, 1, 12, 0))["volume"])

    def test_quiet_overrides_preset_volume(self):
        r = engine.desired(cfg(quiet_enabled=True), datetime(2026, 10, 25, 23, 0))
        self.assertEqual((r["sound"], r["volume"]), ("boo", 30))
        self.assertIn("quiet", r["reason"])

    def test_global_volume_fallback(self):
        r = engine.desired(cfg(volume="60"), datetime(2026, 6, 1, 12, 0))
        self.assertEqual(r["volume"], 60)

    def test_preset_image_and_blank_values(self):
        c = cfg()
        c["presets"]["halloween"]["image"] = "pumpkin"
        c["presets"]["xmas"]["sound"] = ""
        r = engine.desired(c, datetime(2026, 10, 25, 12, 0))
        self.assertEqual((r["sound"], r["image"]), ("boo", "pumpkin"))
        r = engine.desired(c, datetime(2026, 12, 25, 12, 0))
        self.assertEqual((r["sound"], r["image"]), (None, None))   # blank means "leave as it is"

    def test_volume_value(self):
        self.assertEqual(engine.volume_value("150"), 100)
        self.assertEqual(engine.volume_value(-5), 0)
        self.assertIsNone(engine.volume_value(""))
        self.assertIsNone(engine.volume_value("abc"))


if __name__ == "__main__":
    unittest.main()
