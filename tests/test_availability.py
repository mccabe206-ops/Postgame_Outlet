import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import availability as A  # noqa: E402


def rows(n, played, season=2023, group="WR", status="Questionable", practice="DNP", body="hamstring"):
    return [(season, group, status, practice, body, i < played) for i in range(n)]


class AvailabilityTests(unittest.TestCase):
    def test_eras_exclude_2020_and_split(self):
        self.assertEqual(A.era_of(2022), "2021+")
        self.assertEqual(A.era_of(2015), "2013-19")
        self.assertIsNone(A.era_of(2020))

    def test_specific_cell_wins_when_sample_is_big_enough(self):
        m = A.Model(rows(40, 10))
        p, why = m.p_plays("Questionable", "DNP", "WR", "Hamstring strain")
        self.assertAlmostEqual(p, 0.25)
        self.assertIn("n=40", why)

    def test_thin_position_body_cell_blends_group_and_body(self):
        data = (rows(20, 2)                                     # WR hamstring: thin
                + rows(60, 36, body="knee")                      # WR knee
                + rows(60, 12, group="DB"))                      # DB hamstring
        p, why = A.Model(data).p_plays("Questionable", "DNP", "WR", "hamstring")
        # WR group: 38/80; hamstring: 14/80 -> blended 52/160
        self.assertAlmostEqual(p, 52 / 160)
        self.assertIn("blended", why)

    def test_thin_samples_are_never_used(self):
        p, why = A.Model(rows(10, 9)).p_plays("Questionable", "DNP", "WR", "hamstring")
        self.assertIsNone(p)
        self.assertIn("no base rate", why)

    def test_out_uses_status_rate(self):
        p, _ = A.Model(rows(50, 0, status="Out")).p_plays("Out", "DNP", "QB")
        self.assertEqual(p, 0.0)

    def test_body_buckets(self):
        self.assertEqual(A.body_bucket("Right Hamstring"), "hamstring")
        self.assertEqual(A.body_bucket("Achilles"), "other")
        self.assertEqual(A.body_bucket(""), "none")


if __name__ == "__main__":
    unittest.main()
