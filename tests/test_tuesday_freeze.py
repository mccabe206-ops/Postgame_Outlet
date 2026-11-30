import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import picks  # noqa: E402


def _line(final=False, mine=-3.5, market=-6.5):
    return {"final": final, "my_spread": mine, "market": market}


class TuesdayFreezeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "line_overrides.json")
        for target, val in (("LINE_OVERRIDES", self.path),):
            p = mock.patch.object(picks, target, val)
            p.start()
            self.addCleanup(p.stop)
        for name, ret in (("load_ratings", {}), ("load_hfa", ({}, 1.5)),
                          ("fetch_json", {"events": [{"id": "1"}, {"id": "2"}]})):
            p = mock.patch.object(picks, name, return_value=ret)
            p.start()
            self.addCleanup(p.stop)

    def test_freezes_open_games_once_and_skips_finals(self):
        lines = {"1": _line(), "2": _line(final=True)}
        with mock.patch.object(picks, "_line_for_event", side_effect=lambda e, *a: lines[e["id"]]):
            self.assertEqual(picks.freeze_tuesday(13, 2026), 1)
            raw = json.load(open(self.path))
            self.assertEqual(raw["1"]["tuesday_spread"], -3.5)
            self.assertEqual(raw["1"]["tuesday_market"], -6.5)
            self.assertNotIn("2", raw)
            lines["1"] = _line(mine=-1.0)          # later rating change
            self.assertEqual(picks.freeze_tuesday(13, 2026), 0)
            self.assertEqual(json.load(open(self.path))["1"]["tuesday_spread"], -3.5)


if __name__ == "__main__":
    unittest.main()
