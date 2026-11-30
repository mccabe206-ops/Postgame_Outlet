import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import injury_feed as F  # noqa: E402

# Trimmed copy of the nfl.com weekly-report markup (2026 Week 12 structure).
PAGE = """
<span class="nfl-c-matchup-strip__team-abbreviation"> CIN </span> <a class="nfl-c-matchup-strip__team-fullname" href="/teams/cincinnati-bengals/"> Bengals </a>
<span class="nfl-c-matchup-strip__team-abbreviation"> LA </span> <a class="nfl-c-matchup-strip__team-fullname" href="/teams/los-angeles-rams/"> Rams </a>
<div class="d3-o-section-sub-title"><span>Bengals</span></div><div><table class="d3-o-table"><thead><tr><th>Player</th></tr></thead><tbody>
<tr><td scope="row"><a href="/players/tee-higgins/"> Tee Higgins </a></td><td>WR</td><td>Hamstring</td><td>Did Not Participate In Practice</td><td>Questionable</td></tr>
<tr><td scope="row"><a href="/players/dalton-risner/"> Dalton Risner </a></td><td>G</td><td>Knee</td><td>Did Not Participate In Practice</td><td>Out</td></tr>
</tbody></table></div>
<div class="d3-o-section-sub-title"><span>Rams</span></div><div><table class="d3-o-table"><tbody>
<tr><td scope="row"><a href="/players/x/"> Kobie Turner </a></td><td>DT</td><td></td><td>Full Participation in Practice</td><td></td></tr>
</tbody></table></div>
"""

DEPTH = {
    "RWR": [{"name": "Tee Higgins"}, {"name": "Andrei Iosivas"}],
    "RG": [{"name": "Dalton Risner"}, {"name": "Cody Ford"}],
    "MLB": [{"name": "Logan Wilson"}, {"name": "Jake Hummel"}],
    "IR": [{"name": "Oren Burks"}],
}


class InjuryFeedTests(unittest.TestCase):
    def test_parse_nfl_maps_nicknames_and_abbrs(self):
        d = F.parse_nfl(PAGE)
        self.assertEqual(sorted(d), ["CIN", "LAR"])          # LA -> LAR
        hig = d["CIN"][0]
        self.assertEqual((hig["name"], hig["practice"], hig["game_status"]),
                         ("Tee Higgins", "Did Not Participate In Practice", "Questionable"))

    def test_depth_lookup_nicknames_but_never_guesses(self):
        idx = F.depth_index({"MLB": [{"name": "Jake Hummel"}], "RG": [{"name": "Vega Ioane"}],
                             "LT": [{"name": "Leonard Williams"}]})
        self.assertEqual(F.depth_lookup(idx, "Jacob Hummel"), ("MLB", 1))
        self.assertEqual(F.depth_lookup(idx, "Olaivavega Ioane"), ("RG", 1))
        self.assertIsNone(F.depth_lookup(idx, "Mike Williams"))   # different player
        self.assertNotIn("oren burks", idx)                        # reserve list ignored

    def test_merge_roles_effective_starter_and_flags(self):
        nfl = F.parse_nfl(PAGE)["CIN"]
        espn = [{"name": "Tee Higgins", "position": "WR", "status": "Out"}]
        recs = {r["name"]: r for r in F.merge_team("CIN", nfl, espn, [], DEPTH)}
        self.assertEqual(recs["Dalton Risner"]["role"], "STARTER")
        self.assertEqual(recs["Dalton Risner"]["depth"], {"pos": "RG", "string": 1, "source": "ourlads"})
        hig = recs["Tee Higgins"]
        self.assertEqual(hig["status"], "Questionable")           # nfl.com wins
        self.assertTrue(any(f.startswith("status differs") for f in hig["flags"]))
        self.assertIn("DNP on the latest practice report", hig["flags"])
        # Risner is Out at RG string 1, so Cody Ford (if listed) is an effective starter
        recs = {r["name"]: r for r in F.merge_team(
            "CIN", nfl + [{"name": "Cody Ford", "position": "G", "injury": "Ankle",
                           "practice": "Limited Participation in Practice",
                           "game_status": "Questionable"}], [], [], DEPTH)}
        self.assertEqual(recs["Cody Ford"]["role"], "EFFECTIVE")

    def test_diff_reports_status_changes_for_starters_only(self):
        a = {"records": [{"team": "CIN", "name": "Tee Higgins", "role": "STARTER",
                          "status": "Questionable", "practice": "Limited"}]}
        b = {"records": [{"team": "CIN", "name": "Tee Higgins", "role": "STARTER",
                          "status": "Out", "practice": "Did Not Participate"},
                         {"team": "CIN", "name": "Backup Guy", "role": "BACKUP",
                          "status": "Out", "practice": ""}]}
        ch = F.diff(a, b)
        self.assertEqual([(c["kind"], c["rec"]["name"]) for c in ch], [("changed", "Tee Higgins")])
        self.assertEqual(ch[0]["was"]["status"], "Questionable")


if __name__ == "__main__":
    unittest.main()
