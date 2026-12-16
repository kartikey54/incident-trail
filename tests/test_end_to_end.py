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
from incident_trail.replay import load_trail, verify_evidence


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
            ws.reset()
        self.assertIsNone(first.known_pattern)
        self.assertEqual(len(promoted), 2)
        self.assertIsNotNone(second.known_pattern)
        self.assertLess(second.steps, first.steps)
        self.assertLess(second.tokens, first.tokens)
        self.assertEqual(len(turns), second.steps)
        self.assertTrue(checks and all(checks.values()))


if __name__ == "__main__":
    unittest.main()
