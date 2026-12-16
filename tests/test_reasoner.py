import json
import unittest
from pathlib import Path

from incident_trail.reasoner import RuleReasoner, build_prompt

DATA = Path(__file__).resolve().parent.parent / "data" / "incidents"


def payload(inc_id):
    inc = json.loads((DATA / f"{inc_id}.json").read_text())
    return {k: inc[k] for k in ("service", "opened_at", "alerts", "deploys", "logs", "metrics")}


class RuleReasonerTest(unittest.TestCase):
    def setUp(self):
        self.r = RuleReasoner()

    def test_diagnose_finds_pool_change(self):
        res, usage = self.r.run("diagnose", payload("INC-101"), [])
        self.assertIn("DB_POOL_MAX from 50 to 5", res["hypothesis"])
        self.assertIsNone(res["known_pattern"])
        self.assertGreater(usage["tokens_in"], 100)

    def test_known_pattern_raises_confidence_and_is_cited(self):
        learning = {"ref": "K1", "kind": "learning", "text": "Pattern: pool timeouts after deploy. Fix: roll back the deploy first."}
        base, _ = self.r.run("diagnose", payload("INC-102"), [])
        known, _ = self.r.run("diagnose", payload("INC-102"), [learning])
        self.assertEqual(known["known_pattern"], "K1")
        self.assertIn("K1", known["cites"])
        self.assertGreater(known["confidence"], base["confidence"])

    def test_rule_out_uses_runbook_text(self):
        ctx = [{"ref": "R1", "kind": "runbook", "alert": "cdn_edge_latency_p95",
                "text": "If only one POP is slow, this is an edge issue, not a backend incident."}]
        res, _ = self.r.run("rule_out", payload("INC-101"), ctx)
        by = {v["alert"]: v for v in res["verdicts"]}
        self.assertFalse(by["cdn_edge_latency_p95"]["related"])
        self.assertEqual(by["cdn_edge_latency_p95"]["cites"], ["R1"])
        self.assertTrue(by["node_disk_used_percent"]["related"])  # no runbook given: not ruled out
        self.assertNotIn("http_5xx_rate", by)  # the page itself is never ruled out

    def test_plan_prefers_rollback_and_shrinks_with_learning(self):
        p = {"service": "checkout-api", "hypothesis": "pool", "deploys": payload("INC-101")["deploys"]}
        full, _ = self.r.run("plan", p, [])
        learned, _ = self.r.run("plan", p, [{"ref": "K1", "kind": "learning", "text": "pool exhausted: roll back"}])
        self.assertEqual([o["chosen"] for o in full["options"]].count(True), 1)
        self.assertIn("rollback checkout-api --to v2.13.2", full["options"][0]["command"])
        self.assertEqual(len(learned["options"]), 1)

    def test_prompt_cites_context_ids(self):
        prompt = build_prompt("diagnose", {"a": 1}, [{"ref": "K1", "kind": "runbook", "text": "hello"}])
        self.assertIn("[K1] (runbook) hello", prompt)


if __name__ == "__main__":
    unittest.main()
