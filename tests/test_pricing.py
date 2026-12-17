import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import availability as A  # noqa: E402
import previews  # noqa: E402
import pricing  # noqa: E402

VALUES = """kind,key,value,note
default,WR1,0.3,
default,WR2,0.2,
default,OL,0.1,
default,LT,0.2,
default,CB,0.1,
rule,cluster,0.1,
player,CIN|Tee Higgins,0.3,
"""


def rec(name, pos, status="", practice="", role="STARTER", string=1, position=None, body=""):
    return {"team": "CIN", "name": name, "position": position or pos, "role": role,
            "depth": {"pos": pos, "string": string, "source": "ourlads"},
            "status": status, "practice": practice, "body_part": body}


def model():
    rows = ([(2023, "WR", "Questionable", "DNP", "hamstring", i < 30) for i in range(60)]
            + [(2023, "OL", "Out", "DNP", "knee", False) for _ in range(40)]
            + [(2023, "DB", "Out", "DNP", "knee", False) for _ in range(40)])
    return A.Model(rows)


class PricingTests(unittest.TestCase):
    def setUp(self):
        fd, self.vpath = tempfile.mkstemp(suffix=".csv")
        os.write(fd, VALUES.encode())
        os.close(fd)
        self.addCleanup(os.remove, self.vpath)
        self.values = pricing.load_values(self.vpath)

    def test_p_out_value_and_override(self):
        team = [rec("Tee Higgins", "RWR", "Questionable", "Did Not Participate In Practice",
                    position="WR", body="Hamstring")]
        t = pricing.price_team(team, model(), self.values, {}, [])
        it = t["items"][0]
        self.assertEqual((it["value"], it["override"], it["p_out"]), (0.3, True, 0.5))
        self.assertAlmostEqual(t["total"], 0.15)

    def test_baked_call_is_netted_not_double_counted(self):
        team = [rec("Dalton Risner", "RG", "Out", "Did Not Participate In Practice", position="G")]
        baked = [{"player": "Dalton Risner", "priced": "OUT", "impact": "in CIN Off"}]
        self.assertEqual(pricing.price_team(team, model(), self.values, {}, baked)["total"], 0.0)
        not_yet = [{"player": "Dalton Risner", "priced": "OUT", "impact": "not yet; about Off -0.1"}]
        self.assertAlmostEqual(pricing.price_team(team, model(), self.values, {}, not_yet)["total"], 0.1)

    def test_cluster_bonus_for_two_likely_out_in_a_unit(self):
        team = [rec("A Guard", "RG", "Out", "Did Not Participate In Practice", position="G"),
                rec("B Tackle", "LT", "Out", "Did Not Participate In Practice", position="T")]
        t = pricing.price_team(team, model(), self.values, {}, [])
        self.assertEqual([c["unit"] for c in t["clusters"]], ["OL"])
        self.assertAlmostEqual(t["total"], 0.1 + 0.2 + 0.1)

    def test_healthy_and_backups_are_ignored(self):
        team = [rec("Healthy", "RG", "", "Full Participation in Practice", position="G"),
                rec("Backup", "RG", "Out", "Did Not Participate In Practice", role="BACKUP",
                    string=2, position="G")]
        self.assertEqual(pricing.price_team(team, model(), self.values, {}, [])["items"], [])


class StarListPolicyTests(unittest.TestCase):
    """Sean 12/17: only QBs, the star list and clusters move the line. Role defaults are
    awareness only; clusters are flagged for Sean's call (value 0) instead of auto-priced."""
    POLICY = """kind,key,value,note
default,OL,0,
default,LT,0,
default,CB,0,
rule,cluster,0,
player,CIN|Ja'Marr Chase,0.5,
"""

    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.write(fd, self.POLICY.encode())
        os.close(fd)
        self.addCleanup(os.remove, path)
        self.values = pricing.load_values(path)

    def test_non_star_is_awareness_only(self):
        team = [rec("Some Corner", "RCB", "Out", "Did Not Participate In Practice", position="CB")]
        t = pricing.price_team(team, model(), self.values, {}, [])
        self.assertEqual((len(t["items"]), t["items"][0]["value"], t["total"]), (1, 0.0, 0.0))

    def test_star_is_priced(self):
        team = [rec("Ja'Marr Chase", "RWR", "Out", "Did Not Participate In Practice", position="WR")]
        self.assertAlmostEqual(pricing.price_team(team, model(), self.values, {}, [])["total"], 0.5)

    def test_cluster_is_flagged_for_seans_call_not_priced(self):
        team = [rec("A Guard", "RG", "Out", "Did Not Participate In Practice", position="G"),
                rec("B Tackle", "LT", "Out", "Did Not Participate In Practice", position="T")]
        t = pricing.price_team(team, model(), self.values, {}, [])
        self.assertEqual([(c["unit"], c["call"]) for c in t["clusters"]], [("OL", True)])
        self.assertEqual(t["total"], 0.0)

    def test_hand_back_uses_the_earlier_calls_value(self):
        team = [rec("Old Call", "RCB", "Questionable", "Full Participation in Practice", position="CB")]
        baked = [{"player": "Old Call", "priced": "OUT", "impact": "in CIN Def", "value": "0.2"}]
        it = pricing.price_team(team, model(), self.values, {}, baked)["items"][0]
        self.assertEqual(it["value"], 0.2)
        self.assertLess(it["adjust"], 0)     # likely plays now: hands value back


class GapCheckTests(unittest.TestCase):
    """The things price_team can't see: healed players still out of a rating, IR
    starters nobody priced, and the ratings' QB being on the report."""

    def carried(self, player, impact="in CIN Def", week="12"):
        return {"player": player, "priced": "OUT", "impact": impact, "week": week, "carried": week}

    def test_healed_player_off_the_report_is_flagged_for_restore(self):
        out = pricing.restore_checks([self.carried("Danielle Hunter")], [])
        self.assertEqual([(x["player"], x["why"]) for x in out],
                         [("Danielle Hunter", "not on this week's report (likely healthy)")])

    def test_full_practice_no_designation_is_flagged(self):
        team = [rec("Cor'Dale Flott", "RCB", "", "Full Participation in Practice", position="CB")]
        out = pricing.restore_checks([self.carried("Cor'Dale Flott")], team)
        self.assertIn("no game designation", out[0]["why"])

    def test_still_hurt_is_left_to_price_team(self):
        team = [rec("Hurt Guy", "RCB", "Questionable", "Limited Participation in Practice", position="CB")]
        self.assertEqual(pricing.restore_checks([self.carried("Hurt Guy")], team), [])

    def test_restore_already_recorded_is_not_flagged(self):
        playing = [{"player": "Danielle Hunter", "priced": "PLAYING"}]
        self.assertEqual(pricing.restore_checks([self.carried("Danielle Hunter")], [], playing), [])
        notes = "Def held: DE Danielle Hunter (hamstring) DNP. Wk14: Def +0.3 Danielle Hunter (hamstring) restored."
        self.assertEqual(pricing.restore_checks([self.carried("Danielle Hunter")], [], (), notes), [])
        still_out = "Def held 0.1: 1st string DE Danielle Hunter (hamstring) DNP, -0.3 pricing stands."
        self.assertEqual(len(pricing.restore_checks([self.carried("Danielle Hunter")], [], (), still_out)), 1)

    def test_nickname_matches_but_never_guesses(self):
        team = [rec("Julius Brents", "LCB", "", "Limited Participation in Practice", position="CB")]
        # JuJu = Julius (same last name + initial, one candidate): he's on the report, limited -> not a restore
        self.assertEqual(pricing.restore_checks([self.carried("JuJu Brents")], team), [])
        self.assertEqual(pricing.baked_fraction([self.carried("JuJu Brents")], team[0]), 1.0)
        two = team + [rec("Jalen Brents", "RCB", "", "", position="CB")]
        self.assertIsNone(pricing._find_rec({}, two, "JuJu Brents"))

    def test_unpriced_ir_starter_is_flagged_unless_a_call_or_note_covers_him(self):
        team = [rec("Michael Penix Jr.", "QB", "Injured Reserve", position="QB"),
                rec("Da'Shawn Hand", "LDE", "IR", position="DT"),
                rec("Zack Baun", "LILB", "IR", position="LB")]
        rows = [{"player": "Michael Penix Jr."},
                {"player": "Da'Shawn Hand", "p_out": "1.00", "value": "0.1"}]   # layer row: not in the rating
        out = pricing.unpriced_long_term(team, rows, "Def -0.2: 1st string LB Zack Baun IR")
        self.assertEqual([r["name"] for r in out], ["Da'Shawn Hand"])

    def test_qb_in_ratings_on_the_report(self):
        team = [rec("Michael Penix Jr.", "QB", "Injured Reserve", position="QB"),
                rec("Andy Dalton", "QB", "", string=2, role="BACKUP", position="QB")]
        self.assertEqual(pricing.qb_check(team, "Michael Penix Jr.")["name"], "Michael Penix Jr.")
        self.assertIsNone(pricing.qb_check(team, "Andy Dalton"))

    def test_stored_rows_read_back_with_hand_back_convention(self):
        rows = [{"player": "Brock Bowers", "p_out": "-0.75", "value": "0.5"},
                {"player": "Hand Call", "p_out": "", "value": ""}]
        sp = pricing.stored_rows_by_player(rows)
        self.assertEqual(list(sp), [pricing.F.norm("Brock Bowers")])


class PreviewLayerTests(unittest.TestCase):
    L = {"home_abbr": "CIN", "away_abbr": "NO", "market": -9.5, "my_spread": -9.0}

    def snap(self):
        return {"home_total": 5.2, "away_total": -2.3, "hfa": 1.5}

    def test_layer_moves_our_line_and_edge(self):
        priced = {"CIN": [{"priced": "UNCERTAIN", "p_out": "0.54", "value": "0.3"}]}
        snap = self.snap()
        L = previews.apply_injury_layer(dict(self.L), snap, priced)
        self.assertAlmostEqual(snap["home_injury_layer"], 0.16)
        self.assertEqual(L["my_spread"], -9.0)          # -(5.04 + 2.3 + 1.5) = -8.84 -> -9
        priced["CIN"].append({"priced": "OUT", "p_out": "1.0", "value": "0.2"})
        snap = self.snap()
        L = previews.apply_injury_layer(dict(self.L), snap, priced)
        self.assertEqual(L["my_spread"], -8.5)          # -(4.84 + 2.3 + 1.5) = -8.64
        self.assertEqual(L["edge"], -1.0)

    def test_no_layer_leaves_line_alone(self):
        L = previews.apply_injury_layer(dict(self.L), self.snap(), {"CIN": [{"priced": "OUT", "impact": "in CIN Off"}]})
        self.assertEqual(L["my_spread"], -9.0)

    def test_uncertain_wording(self):
        row = {"player": "Tee Higgins", "position": "WR", "string": "1st", "priced": "UNCERTAIN",
               "impact": "", "note": "Hamstring; Questionable; DNP", "p_out": "0.54", "value": "0.3"}
        snap = self.snap()
        snap["home_total"] = round(snap["home_total"] - 0.16, 2)
        out = previews.assumptions_for(dict(self.L), snap, {"CIN": [row]}, {})
        self.assertIn("Priced at 54% to miss: CIN 1st string WR Tee Higgins", out[0])
        self.assertIn("0.16 of his 0.3 is in our number", out[0])
        self.assertIn("If he sits: CIN -8.5. If he plays: CIN -9", out[0])


if __name__ == "__main__":
    unittest.main()


class FinalRefreshTests(unittest.TestCase):
    HEADER = "season,week,team,player,position,string,priced,impact,swing_if_wrong,note,sleeper_ack,p_out,value\n"
    GAMES = [{"L": {"away_abbr": "NO", "home_abbr": "CIN", "kickoff_iso": "2026-12-15T01:15Z"}}]

    def run_refresh(self, body, records, pulled="2026-12-13T12:00Z"):
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.write(fd, (self.HEADER + body).encode())
        os.close(fd)
        self.addCleanup(os.remove, path)
        feed = {"pulled_at": pulled, "records": records}
        changes, _ = pricing.refresh_final(self.GAMES, feed, 2026, 14, path=path, model=model())
        with open(path, newline="") as f:
            rows = {r["player"]: r for r in pricing.csv.DictReader(f)}
        return changes, rows

    def nfl(self, name, status, practice="Full Participation in Practice", pos="WR"):
        r = rec(name, "RWR", status, practice, position=pos)
        r["nfl"] = {"game_status": status, "practice": practice}
        return r

    def test_cleared_on_final_report_goes_to_zero(self):
        body = '2026,14,CIN,Ja Chase,RWR,1st,UNCERTAIN,"WR1 0.3; Q",,x,Y,0.21,0.3\n'
        recs = [self.nfl("Ja Chase", ""), self.nfl("Other Guy", "Out")]
        changes, rows = self.run_refresh(body, recs)
        self.assertEqual(rows["Ja Chase"]["p_out"], "0.00")
        self.assertEqual(rows["Ja Chase"]["priced"], "IN")
        self.assertTrue(rows["Ja Chase"]["impact"].startswith("FINAL 2026-12-13"))
        self.assertEqual(len(changes), 1)

    def test_off_the_report_entirely_goes_to_zero(self):
        body = '2026,14,CIN,Gone Guy,LT,1st,UNCERTAIN,"LT 0.2; Q",,x,Y,0.27,0.2\n'
        _, rows = self.run_refresh(body, [self.nfl("Other Guy", "Out")])
        self.assertEqual(rows["Gone Guy"]["p_out"], "0.00")

    def test_sean_call_kept_unless_officially_out(self):
        body = '2026,14,CIN,Ja Chase,RWR,1st,IN,"WR1 0.3; Sean call 12/14: priced IN",,x,Y,0.00,0.3\n'
        recs = [self.nfl("Ja Chase", "Questionable", "Did Not Participate In Practice")]
        changes, rows = self.run_refresh(body, recs)
        self.assertEqual((changes, rows["Ja Chase"]["p_out"]), ([], "0.00"))
        recs = [self.nfl("Ja Chase", "Out", "Did Not Participate In Practice")]
        _, rows = self.run_refresh(body, recs)
        self.assertEqual(rows["Ja Chase"]["p_out"], "1.00")

    def test_baked_hand_back_zeroed_when_ruled_out(self):
        body = ('2026,12,CIN,Ja Chase,SWR,1st,OUT,in CIN Off (-0.5),0.5,x,,,\n'
                '2026,14,CIN,Ja Chase,SWR,1st,UNCERTAIN,"already OUT in CIN rating; hands back",,x,Y,-0.75,0.5\n')
        recs = [self.nfl("Ja Chase", "Out", "Limited Participation in Practice")]
        changes, rows = self.run_refresh(body, recs)
        self.assertEqual(rows["Ja Chase"]["p_out"], "0.00")
        self.assertAlmostEqual(changes[0]["points"], 0.375)

    def test_not_final_yet_is_left_alone(self):
        body = '2026,14,CIN,Ja Chase,RWR,1st,UNCERTAIN,"WR1 0.3; Q",,x,Y,0.21,0.3\n'
        recs = [self.nfl("Ja Chase", "")]
        changes, rows = self.run_refresh(body, recs, pulled="2026-12-11T12:00Z")
        self.assertEqual((changes, rows["Ja Chase"]["p_out"]), ([], "0.21"))
        changes, rows = self.run_refresh(body, recs, pulled="2026-12-14T08:00Z")   # inside 40h of kickoff
        self.assertEqual(rows["Ja Chase"]["p_out"], "0.00")

    def test_hand_rating_calls_never_touched(self):
        body = '2026,14,CIN,Hand Call,RG,1st,OUT,in CIN Off (-0.1),0.1,x,,,\n'
        changes, rows = self.run_refresh(body, [self.nfl("Hand Call", ""), self.nfl("X", "Out")])
        self.assertEqual((changes, rows["Hand Call"]["priced"]), ([], "OUT"))
