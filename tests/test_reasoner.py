import json
import unittest
from pathlib import Path

from incident_trail.agents import HASHED_META, _covers, turn_hash
from incident_trail.reasoner import RuleReasoner, build_prompt, detect_signals, signature_of

DATA = Path(__file__).resolve().parent.parent / "data" / "incidents"


def payload(inc_id):
    inc = json.loads((DATA / f"{inc_id}.json").read_text())
    ev = {k: inc[k] for k in ("service", "opened_at", "alerts", "deploys", "logs", "metrics")}
    sig = detect_signals(ev)
    return dict(ev, signals=sig["signals"], facts=sig["facts"])


POOL_LESSON = {"ref": "K1", "kind": "learning", "text": "Pattern: HTTP 5xx with pool timeouts. Fix: roll back. "
               "Signature: db_healthy + pool_lowered_by_deploy + pool_saturated + pool_timeouts_in_logs + recent_deploy."}


class SignalsTest(unittest.TestCase):
    def test_signals_come_from_evidence_not_from_names(self):
        self.assertIn("pool_lowered_by_deploy", payload("INC-101")["signals"])  # DB_POOL_MAX
        self.assertIn("pool_lowered_by_deploy", payload("INC-102")["signals"])  # hikari maximumPoolSize
        self.assertIn("pool_lowered_by_deploy", payload("INC-104")["signals"])  # SQLALCHEMY_POOL_SIZE
        look_alike = payload("INC-103")["signals"]
        self.assertIn("pool_timeouts_in_logs", look_alike)  # same symptom...
        self.assertNotIn("pool_lowered_by_deploy", look_alike)  # ...different cause
        self.assertIn("long_running_query", look_alike)

    def test_signature_parsing(self):
        self.assertEqual(signature_of("x. Signature: a_b + c."), ["a_b", "c"])
        self.assertIsNone(signature_of("Guardrail: add a CI check."))


class RuleReasonerTest(unittest.TestCase):
    def setUp(self):
        self.r = RuleReasoner()

    def test_lesson_matches_repeat_and_rejects_look_alike(self):
        for inc in ("INC-102", "INC-104"):
            res, _ = self.r.run("match_lessons", payload(inc), [POOL_LESSON])
            self.assertTrue(res["checks"][0]["match"], inc)
        res, _ = self.r.run("match_lessons", payload("INC-103"), [POOL_LESSON])
        self.assertFalse(res["checks"][0]["match"])
        self.assertIn("db_healthy", res["checks"][0]["reason"])  # says what is missing

    def test_guardrail_lesson_is_never_a_match(self):
        res, _ = self.r.run("match_lessons", payload("INC-102"), [{"ref": "G", "kind": "learning", "text": "Guardrail: CI."}])
        self.assertFalse(res["checks"][0]["match"])

    def test_diagnose_by_cause(self):
        res, usage = self.r.run("diagnose", payload("INC-101"), [])
        self.assertIn("DB_POOL_MAX from 50 to 5", res["hypothesis"])
        self.assertEqual(res["cause_type"], "pool_lowered_by_deploy")
        self.assertGreater(usage["tokens_in"], 100)
        self.assertFalse(usage["measured"])
        res, _ = self.r.run("diagnose", payload("INC-103"), [])
        self.assertEqual(res["cause_type"], "runaway_query")
        self.assertIn("48121", res["hypothesis"])

    def test_rule_out_uses_runbook_text_and_admits_gaps(self):
        ctx = [{"ref": "R1", "kind": "runbook", "alert": "cdn_edge_latency_p95",
                "text": "If only one POP is slow, this is an edge issue, not a backend incident."}]
        res, _ = self.r.run("rule_out", payload("INC-101"), ctx)
        by = {v["alert"]: v for v in res["verdicts"]}
        self.assertFalse(by["cdn_edge_latency_p95"]["related"])
        self.assertEqual(by["cdn_edge_latency_p95"]["cites"], ["R1"])
        self.assertIsNone(by["node_disk_used_percent"]["related"])  # no runbook given: says so
        self.assertNotIn("http_5xx_rate", by)  # the page itself is never ruled out

    def test_plan_follows_cause_and_shrinks_with_lesson(self):
        p = {"service": "checkout-api", "hypothesis": "pool", "cause_type": "pool_lowered_by_deploy",
             "deploys": payload("INC-101")["deploys"]}
        full, _ = self.r.run("plan", p, [])
        learned, _ = self.r.run("plan", p, [dict(POOL_LESSON, matched=True)])
        self.assertEqual([o["chosen"] for o in full["options"]].count(True), 1)
        self.assertIn("rollback checkout-api --to v2.13.2", full["options"][0]["command"])
        self.assertEqual(len(learned["options"]), 1)
        q = {"service": "orders-api", "hypothesis": "locks", "cause_type": "runaway_query", "deploys": [],
             "facts": payload("INC-103")["facts"]}
        res, _ = self.r.run("plan", q, [])
        chosen = next(o for o in res["options"] if o["chosen"])
        self.assertIn("pg_terminate_backend(48121)", chosen["command"])

    def test_postmortem_lesson_is_built_from_the_incident(self):
        p = {"id": "INC-103", "title": "t", "service": "orders-api", "hypothesis": "h", "cause_type": "runaway_query",
             "fix": "terminate pid 48121", "facts": payload("INC-103")["facts"], "signature": payload("INC-103")["signals"]}
        res, _ = self.r.run("postmortem", p, [])
        self.assertIn("one database session running", res["learnings"][0])
        self.assertIn("nightly-reconcile", res["learnings"][1])

    def test_prompt_cites_context_ids(self):
        prompt = build_prompt("diagnose", {"a": 1}, [{"ref": "K1", "kind": "runbook", "text": "hello"}])
        self.assertIn("[K1] (runbook) hello", prompt)


class TraceTest(unittest.TestCase):
    def test_hash_covers_plan_and_cited_text(self):
        meta = {"incident": "I", "seq": 1, "cited": [{"id": "kb:1", "text": "roll back"}], "confidence": 0.9}
        h = turn_hash("", "in", "out", "why", meta, ["a"])
        self.assertNotEqual(h, turn_hash("", "in", "out", "why", meta, ["b"]))  # plan
        tampered = dict(meta, cited=[{"id": "kb:1", "text": "raise the pool"}])
        self.assertNotEqual(h, turn_hash("", "in", "out", "why", tampered, ["a"]))  # cited text
        self.assertNotEqual(h, turn_hash("", "in", "out", "why", dict(meta, confidence=0.5), ["a"]))
        for key in ("plan_text_never_hashed",):
            self.assertNotIn(key, HASHED_META)

    def test_runbook_chunk_belongs_to_alert(self):
        self.assertTrue(_covers("Document: kafka-consumer-lag Section: Triage - lag is common", "kafka_consumer_lag"))
        self.assertTrue(_covers("Document: disk-pressure Section: x", "node_disk_used_percent"))
        self.assertFalse(_covers("Document: disk-pressure Section: x", "kafka_consumer_lag"))


if __name__ == "__main__":
    unittest.main()
