"""Runs the whole story against a real Meko. Skipped when no Meko is reachable."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from incident_trail import agents
from incident_trail.agents import Workspace, review_learnings, run_incident
from incident_trail.meko import Meko, MekoError
from incident_trail.reasoner import RuleReasoner
from incident_trail.replay import explain, load_trail, track_records, verify_chain, verify_evidence


def meko_or_none():
    try:
        m = Meko(timeout=10)
        m.tools()
        return m
    except (MekoError, OSError):
        return None


@unittest.skipIf(os.environ.get("SKIP_MEKO") or meko_or_none() is None, "no Meko server reachable")
class EndToEndTest(unittest.TestCase):
    def test_lessons_are_reused_on_repeats_and_rejected_on_the_look_alike(self):
        agents.DATAPACK_NAME = "incident-trail-test"
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            ws = Workspace(home=Path(d))
            ws.reset()
            ws.seed()
            approve = lambda action: (True, "test")
            first = run_incident(ws, "INC-101", RuleReasoner(), approve)
            promoted = review_learnings(ws, "INC-101", True, "test")
            second = run_incident(ws, "INC-102", RuleReasoner(), approve)
            third = run_incident(ws, "INC-103", RuleReasoner(), approve)
            turns = load_trail(ws, "INC-102")
            checks = verify_evidence(ws, turns)
            chain = verify_chain(load_trail(ws, "INC-101"))
            review_text = explain(load_trail(ws, "INC-101"), first.seq + 1, {})
            plan_seq = next(t["metadata"]["seq"] for t in turns if t["metadata"]["step"] == "plan")
            plan_text = explain(turns, plan_seq, checks)
            look = load_trail(ws, "INC-103")
            match = next(t["metadata"] for t in look if t["metadata"]["step"] == "match_lessons")
            ws.reset()
        self.assertIsNone(first.known_pattern)
        self.assertEqual(len(promoted), 2)
        self.assertIsNotNone(second.known_pattern)
        self.assertLess(second.minutes_to_mitigate, first.minutes_to_mitigate)
        self.assertEqual(len(turns), second.steps)
        self.assertTrue(checks and all(checks.values()))
        self.assertEqual(chain[0], chain[1])
        self.assertIn("approved team lesson", plan_text)  # remediation's plan rests on the INC-101 lesson
        self.assertIn("Reviewer:", review_text)  # the human lesson approval is an explainable decision
        self.assertIsNone(third.known_pattern)  # the look-alike does not reuse the pool lesson...
        self.assertGreaterEqual(third.lessons_rejected, 1)
        self.assertTrue(all(not c["match"] for c in match["lesson_checks"]))  # ...and the trace says why
        self.assertTrue(any("db_healthy" in c["reason"] for c in match["lesson_checks"]))

    def test_track_record_history_and_ledger_in_meko(self):
        agents.DATAPACK_NAME = "incident-trail-test-history"
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            ws = Workspace(home=Path(d))
            ws.reset()
            ws.seed()
            approve = lambda action: (True, "test")
            run_incident(ws, "INC-101", RuleReasoner(), approve)
            review_learnings(ws, "INC-101", True, "test")
            run_incident(ws, "INC-102", RuleReasoner(), approve)
            run_incident(ws, "INC-103", RuleReasoner(), approve)
            turns = load_trail(ws, "INC-103")
            history = track_records(ws, turns)
            scores = ws.ledger.lesson_scores()
            conv = ws.boot_conversation()
            found = ws.meko.call("context_search", agent_id="auditor", datapack_id=ws.datapack_id, conversation_id=conv,
                                 query="incident ledger: how many incidents per cause", limit=8)
            ws.reset()
        pool = next(v for v in history.values() if len(v) == 2)  # the pattern lesson: checked on INC-102 and INC-103
        self.assertEqual([v["action"] for v in pool], ["ADD", "UPDATE"])
        self.assertIn("INC-102 (payments-api) held", pool[0]["new_value"])
        self.assertIn("INC-103 (orders-api) did not fit, lacks", pool[1]["new_value"])
        self.assertEqual((scores["wrong_accepts"], scores["missed_accepts"]), (0, 0))
        self.assertEqual(scores["correct_accepts"], 1)
        kb = [k["chunk_text"] for k in (found.get("results") or {}).get("knowledge_base") or []]
        self.assertTrue(any(t.startswith("Document: incident-ledger") for t in kb))  # SQL ledger blended into Meko

    def test_tampering_breaks_the_chain(self):
        agents.DATAPACK_NAME = "incident-trail-test-tamper"
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            ws = Workspace(home=Path(d))
            ws.reset()
            ws.seed()
            run_incident(ws, "INC-101", RuleReasoner(), lambda a: (True, "test"))
            turns = load_trail(ws, "INC-101")
            ws.reset()
        ok, total = verify_chain(turns)
        self.assertEqual(ok, total)
        turns[4]["metadata"]["cited"][0]["text"] = "edited after the fact"
        self.assertLess(verify_chain(turns)[0], total)
        turns[4]["metadata"]["cited"] = []
        turns[5]["plan"] = ["something else"]
        self.assertLess(verify_chain(turns)[0], total - 1)

    def test_reject_then_resume(self):
        agents.DATAPACK_NAME = "incident-trail-test-resume"
        answers = iter([(False, "tester"), (True, "tester")])
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            ws = Workspace(home=Path(d))
            ws.reset()
            ws.seed()
            with self.assertRaises(SystemExit):
                run_incident(ws, "INC-101", RuleReasoner(), lambda a: next(answers))
            run = run_incident(ws, "INC-101", RuleReasoner(), lambda a: next(answers), resume=True)
            turns = load_trail(ws, "INC-101")
            chain = verify_chain(turns)
            ws.reset()
        steps = [(t["metadata"]["agent"], t["metadata"]["step"]) for t in turns]
        self.assertEqual(steps.count(("triage", "diagnose")), 1)  # triage was not re-run
        self.assertEqual(steps.count(("remediation", "approval")), 2)  # rejected, then approved
        self.assertEqual(run.approved_by, "tester")
        self.assertEqual(chain[0], chain[1])


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.environ.get("SKIP_MEKO") or meko_or_none() is None, "no Meko server reachable")
class SharedAcrossTeamsTest(unittest.TestCase):
    def test_a_team_in_the_same_meko_project_reuses_another_teams_lesson_and_one_outside_does_not(self):
        agents.DATAPACK_NAME = "incident-trail-sharetest"
        approve = lambda action: (True, "test")
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            a, b, c = (Workspace(home=Path(d), arm=x) for x in ("a", "b", "c"))
            old = a.find_project("incident-trail-sharetest")
            if old:
                a.meko.call("project_delete", conversation_id=a.boot_conversation(), project_id=old["project_id"])
            for ws in (a, b, c):
                ws.reset(); ws.seed()
            a.join_project("incident-trail-sharetest"); b.join_project("incident-trail-sharetest")
            run_incident(a, "INC-101", RuleReasoner(), approve)
            review_learnings(a, "INC-101", True, "test")
            inside = run_incident(b, "INC-102", RuleReasoner(), approve)
            outside = run_incident(c, "INC-102", RuleReasoner(), approve)
            shared = [n for n, _ in b.shared_datapacks]
            home = dict(inside.lesson_home)
            proj = a.find_project("incident-trail-sharetest")
            a.meko.call("project_delete", conversation_id=a.boot_conversation(), project_id=proj["project_id"])
            for ws in (a, b, c):
                ws.reset()
        self.assertEqual(shared, ["a"])
        self.assertIsNotNone(inside.known_pattern)
        self.assertIn(inside.known_pattern, home)  # the reused lesson came from team a's datapack
        self.assertIsNone(outside.known_pattern)
