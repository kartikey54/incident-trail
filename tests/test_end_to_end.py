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
from incident_trail.replay import explain, load_trail, verify_chain, verify_evidence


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
