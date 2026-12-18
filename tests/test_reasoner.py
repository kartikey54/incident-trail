import json
import unittest
from pathlib import Path

from incident_trail.agents import EVIDENCE_KEYS, HASHED_META, SEQUENCE, _covers, deref, turn_hash
from incident_trail.reasoner import (RuleReasoner, build_prompt, detect_signals, parse_db_activity, parse_metrics_text,
                                     signature_of)

DATA = Path(__file__).resolve().parent.parent / "data" / "incidents"


def payload(inc_id):
    inc = json.loads((DATA / f"{inc_id}.json").read_text())
    ev = {k: inc[k] for k in EVIDENCE_KEYS if k in inc}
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

    def test_new_incidents_from_raw_evidence(self):
        self.assertIn("pool_lowered_by_deploy", payload("INC-105")["signals"])  # Go pgxpool, Prometheus text only
        self.assertIn("pool_saturated", payload("INC-105")["signals"])
        drift = payload("INC-106")["signals"]
        self.assertIn("pool_lowered_outside_deploy", drift)  # a kubectl change, not a deploy
        self.assertIn("no_recent_deploy", drift)
        self.assertNotIn("pool_lowered_by_deploy", drift)
        self.assertIn("long_running_query", payload("INC-107")["signals"])  # from a pg_stat_activity table
        leak = payload("INC-108")["signals"]
        self.assertIn("connection_leak_suspected", leak)
        self.assertNotIn("pool_lowered_by_deploy", leak)

    def test_raw_parsers(self):
        m = parse_metrics_text('x_pool_acquired_conns{a="b"} 3\nx_pool_max_conns 3\npg_cpu_percent 12\n'
                               'x_acquire_duration_seconds{quantile="0.99"} 2.0\n# comment\n')
        self.assertEqual((m["pool_active"], m["pool_max"], m["db_cpu_percent"], m["pool_wait_p99_ms"]), (3, 3, 12, 2000))
        q = parse_db_activity(" pid | application_name | state | runtime_s | query\n---\n 7 | job | active | 900 | DELETE\n")
        self.assertEqual((q["pid"], q["app"], q["runtime_s"]), (7, "job", 900))

    def test_truth_labels_never_reach_the_agents(self):
        self.assertNotIn("truth", EVIDENCE_KEYS)
        for inc in SEQUENCE:
            self.assertNotIn("truth", payload(inc))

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


class LessonScoringTest(unittest.TestCase):
    """The whole sequence with the rule engine, no Meko: every lesson check against the ground truth."""

    def test_no_wrong_and_no_missed_reuse(self):
        r, lessons, wrong, missed, right = RuleReasoner(), [], 0, 0, 0
        for inc in SEQUENCE:
            p = payload(inc)
            truth = json.loads((DATA / f"{inc}.json").read_text())["truth"]["cause_type"]
            ctx = [dict(text=t, kind="learning", ref=f"K{i}") for i, (t, _) in enumerate(lessons)]
            checks = r.run("match_lessons", p, ctx)[0]["checks"] if ctx else []
            for c, (_, cause) in zip(checks, lessons):
                should = cause == truth
                wrong += c["match"] and not should
                missed += should and not c["match"]
                right += c["match"] == should
            if not any(c["match"] for c in checks):  # first of its kind: its lesson joins the team's memory
                diag = r.run("diagnose", p, [])[0]
                self.assertEqual(diag["cause_type"], truth, inc)
                pm = r.run("postmortem", {"id": inc, "title": "t", "service": p["service"], "hypothesis": diag["hypothesis"],
                                          "cause_type": diag["cause_type"], "fix": "f", "facts": p["facts"],
                                          "signature": p["signals"]}, [])[0]
                lessons.append((pm["learnings"][0] + " Signature: " + " + ".join(p["signals"]) + ".", truth))
        self.assertEqual((wrong, missed), (0, 0))
        self.assertGreaterEqual(right, 10)
        self.assertEqual(len(lessons), 4)  # pool cut by deploy, runaway query, pool cut by hand, connection leak

    def test_plans_for_new_causes(self):
        for inc, cmd in (("INC-106", "configctl revert shipping-api chg-5521"), ("INC-108", "deployctl rollback catalog-api --to v7.3.5")):
            p = payload(inc)
            diag = self.run_diag(p)
            res, _ = RuleReasoner().run("plan", {"service": p["service"], "hypothesis": diag["hypothesis"],
                                                 "cause_type": diag["cause_type"], "deploys": p["deploys"],
                                                 "facts": p["facts"]}, [])
            self.assertEqual(next(o for o in res["options"] if o["chosen"])["command"], cmd)

    @staticmethod
    def run_diag(p):
        return RuleReasoner().run("diagnose", p, [])[0]

    def test_model_refs_become_meko_ids(self):
        self.assertEqual(deref("L2 needs high CPU; see [K1]", {"L2": "learning:abcdef123456", "K1": "kb:99887766aa"}),
                         "learning:abcdef12 needs high CPU; see (kb:99887766)")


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


HELD_OUT = Path(__file__).resolve().parent.parent / "data" / "held-out"


def held_out(inc_id):
    inc = json.loads((HELD_OUT / f"{inc_id}.json").read_text())
    ev = {k: inc[k] for k in EVIDENCE_KEYS if k in inc}
    sig = detect_signals(ev)
    return dict(ev, signals=sig["signals"], facts=sig["facts"]), inc["truth"]["cause_type"]


class HeldOutTest(unittest.TestCase):
    """INC-109 and INC-110 were written after the detectors were frozen (commit 7104d96) and never tuned against."""

    def setUp(self):
        self.r = RuleReasoner()

    def test_held_out_repeat_reuses_the_lesson(self):
        p, truth = held_out("INC-109")  # Node.js, JSON logs, Helm values diff
        res, _ = self.r.run("match_lessons", p, [POOL_LESSON])
        self.assertTrue(res["checks"][0]["match"])
        self.assertEqual(self.r.run("diagnose", p, [])[0]["cause_type"], truth)

    def test_held_out_look_alike_is_rejected_and_escalated(self):
        p, truth = held_out("INC-110")  # Rust deadpool, logfmt; more replicas overload the database
        res, _ = self.r.run("match_lessons", p, [POOL_LESSON])
        self.assertFalse(res["checks"][0]["match"])
        self.assertIn("db_saturated", res["checks"][0]["reason"])
        self.assertEqual(truth, "other")
        self.assertEqual(self.r.run("diagnose", p, [])[0]["cause_type"], "unknown")  # escalates, no wrong fix
        for inc in ("INC-109", "INC-110"):
            self.assertNotIn("truth", held_out(inc)[0])


class BeyondPoolsTest(unittest.TestCase):
    """A second failure family (a service's own volume full) runs through the same lesson loop."""

    def setUp(self):
        self.r = RuleReasoner()

    def load(self, inc_id):
        inc = json.loads((DATA.parent / "beyond-pools" / f"{inc_id}.json").read_text())
        ev = {k: inc[k] for k in EVIDENCE_KEYS if k in inc}
        sig = detect_signals(ev)
        return dict(ev, signals=sig["signals"], facts=sig["facts"], id=inc_id, title=inc["title"]), inc["truth"]["cause_type"]

    def test_disk_lesson_learned_on_first_and_reused_on_repeat_only(self):
        first, truth = self.load("INC-111")
        d, _ = self.r.run("diagnose", first, [])
        self.assertEqual(d["cause_type"], truth)
        self.assertIn("/var/tmp/exports", d["hypothesis"])
        plan, _ = self.r.run("plan", dict(first, cause_type=d["cause_type"]), [])
        self.assertIn("free space", plan["options"][0]["action"])
        pm, _ = self.r.run("postmortem", dict(first, hypothesis=d["hypothesis"], cause_type=d["cause_type"],
                                               fix=plan["options"][0]["action"], signature=first["signals"]), [])
        lesson = {"ref": "D1", "kind": "learning", "text": pm["learnings"][0] + " Signature: "
                  + " + ".join(first["signals"]) + "."}
        repeat, truth2 = self.load("INC-112")  # Java, different error text and metric name
        self.assertTrue(self.r.run("match_lessons", repeat, [lesson])[0]["checks"][0]["match"])
        self.assertEqual(self.r.run("diagnose", repeat, [])[0]["cause_type"], truth2)
        # the disk lesson never fires on a pool incident, and the pool lesson never fires here
        self.assertFalse(self.r.run("match_lessons", payload("INC-101"), [lesson])[0]["checks"][0]["match"])
        self.assertFalse(self.r.run("match_lessons", repeat, [POOL_LESSON])[0]["checks"][0]["match"])


class PublicPostmortemTest(unittest.TestCase):
    """PUB-201..203 replay published postmortems (GitHub 2018-10-21, Cloudflare 2019-07-02 and 2025-11-18).
    None is a pool or disk incident: no team lesson may fire, and the rule engine must escalate, not guess."""

    def test_no_lesson_fires_and_the_rule_engine_escalates(self):
        r, folder = RuleReasoner(), DATA.parent / "public-postmortems"
        disk = {"ref": "D1", "kind": "learning", "text": "Pattern: volume full. "
                "Signature: disk_full_in_logs + no_recent_deploy + volume_nearly_full."}
        for f in sorted(folder.glob("PUB-*.json")):
            inc = json.loads(f.read_text())
            self.assertTrue(inc["source"]["url"].startswith("https://"), f.name)
            ev = {k: inc[k] for k in EVIDENCE_KEYS if k in inc}
            self.assertNotIn("source", ev)  # the agents never see which company or post it came from
            sig = detect_signals(ev)
            p = dict(ev, signals=sig["signals"], facts=sig["facts"])
            checks = r.run("match_lessons", p, [POOL_LESSON, disk])[0]["checks"]
            self.assertFalse(any(c["match"] for c in checks), f.name)
            self.assertEqual(r.run("diagnose", p, [])[0]["cause_type"], "unknown", f.name)
