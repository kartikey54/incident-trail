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
    def test_second_incident_reuses_approved_learning(self):
        agents.DATAPACK_NAME = "incident-trail-test"
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            ws = Workspace(home=Path(d))
            ws.reset()
            ws.seed()
            approve = lambda action: (True, "test")
            first = run_incident(ws, "INC-101", RuleReasoner(), approve)
            promoted = review_learnings(ws, "INC-101", True, "test")
            second = run_incident(ws, "INC-102", RuleReasoner(), approve)
            turns = load_trail(ws, "INC-102")
            checks = verify_evidence(ws, turns)
            chain = verify_chain(load_trail(ws, "INC-101"))
            review_text = explain(load_trail(ws, "INC-101"), first.seq + 1, {})
            plan_text = explain(turns, 5, checks)
            ws.reset()
        self.assertIsNone(first.known_pattern)
        self.assertEqual(len(promoted), 2)
        self.assertIsNotNone(second.known_pattern)
        self.assertLess(second.steps, first.steps)
        self.assertLess(second.tokens, first.tokens)
        self.assertEqual(len(turns), second.steps)
        self.assertTrue(checks and all(checks.values()))
        self.assertEqual(chain[0], chain[1])
        self.assertIn("approved team lesson", plan_text)  # remediation's plan rests on the INC-101 lesson
        self.assertIn("Reviewer:", review_text)  # the human lesson approval is an explainable decision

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
