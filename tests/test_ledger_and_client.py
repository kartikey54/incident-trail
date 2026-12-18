import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from incident_trail.ledger import Ledger
from incident_trail.meko import Meko, MekoError


class LedgerTest(unittest.TestCase):
    def test_sqlite_roundtrip_and_audit_join(self):
        with tempfile.TemporaryDirectory() as d:
            led = Ledger(url="", home=Path(d), arm="t")
            for seq, step in ((1, "plan"), (2, "approval")):
                led.add_decision({"incident_id": "INC-1", "seq": seq, "agent": "remediation", "step": step, "summary": step,
                                  "meko_conversation_id": "c", "meko_message_id": f"m{seq}", "cites": "[]",
                                  "evidence": "[]", "tokens_sent": 10, "model_tokens_in": 100})
            led.add_incident({"incident_id": "INC-1", "service": "svc", "title": "t", "datapack_id": "dp",
                              "reasoner": "rules", "model": "rule engine", "known_pattern": None, "lessons_rejected": 0,
                              "agent_steps": 2, "model_calls": 1, "model_tokens_in": 100, "model_tokens_out": 10,
                              "tokens_measured": 0, "fallbacks": 0, "minutes_to_mitigate": 5, "approved_by": "me",
                              "status": "mitigated"})
            self.assertTrue(led.has_incident("INC-1"))
            self.assertEqual(led.report()[0][0], "INC-1")
            row = led.audit()[0]
            self.assertEqual((row[0], row[7], row[8]), ("INC-1", "m1", "m2"))  # plan and approval message ids
            other = Ledger(url="", home=Path(d), arm="other")
            self.assertFalse(other.has_incident("INC-1"))  # arms do not mix
            led.reset()
            self.assertFalse(led.has_incident("INC-1"))

    def test_lesson_scores_in_sql(self):
        with tempfile.TemporaryDirectory() as d:
            led = Ledger(url="", home=Path(d), arm="t")
            base = {"service": "s", "title": "t", "datapack_id": "dp", "reasoner": "rules", "model": "m",
                    "lessons_rejected": 0, "agent_steps": 1, "model_calls": 1, "model_tokens_in": 1, "model_tokens_out": 1,
                    "tokens_measured": 0, "fallbacks": 0, "minutes_to_mitigate": 1, "approved_by": "me", "status": "mitigated"}
            led.add_incident(dict(base, incident_id="INC-1", known_pattern=None, truth_cause="pool", cause_type="pool"))
            led.add_incident(dict(base, incident_id="INC-2", known_pattern="learning:L1", truth_cause="pool", cause_type="pool"))
            led.add_incident(dict(base, incident_id="INC-3", known_pattern=None, truth_cause="query", cause_type="query"))
            led.add_lesson("L1", "INC-1", "pool", False, "postmortem-agent")
            led.add_lesson("G1", "INC-1", "pool", True, "postmortem-agent")
            led.add_lesson_check("INC-2", "L1", True, "fits")
            led.add_lesson_check("INC-2", "G1", False, "guardrail")
            led.add_lesson_check("INC-3", "L1", False, "lacks db_healthy")
            sc = led.lesson_scores()
            self.assertEqual((sc["correct_accepts"], sc["correct_rejects"], sc["wrong_accepts"], sc["missed_accepts"]), (1, 2, 0, 0))
            self.assertEqual([r["outcome"] for r in sc["incidents"]], ["correctly not reused", "correct reuse", "correctly not reused"])
            from incident_trail.ledger import ledger_markdown
            md = ledger_markdown(led)
            self.assertIn("## pool: 2 incidents, a lesson reused in 1 of 2", md)
            self.assertNotIn("truth", md)  # the scoring labels never go to Meko


class DoctorHintTest(unittest.TestCase):
    def test_symlink_start_gets_the_real_fix(self):
        import os
        import stat
        from unittest import mock
        from incident_trail import __main__ as cli
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / "app" / "bin"
            real.mkdir(parents=True)
            exe = real / "meko"
            exe.write_text("#!/bin/sh\necho \"  ! Context engine  unavailable (the context engine isn't built in /x/.local/context_engine)\"\n")
            exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
            link = Path(d) / "meko"
            link.symlink_to(exe)
            with mock.patch.object(cli.shutil, "which", return_value=str(link)):
                hint = cli.context_engine_hint()
        self.assertIn("isn't built in", hint)
        self.assertIn(f"{os.path.realpath(exe)} start", hint)  # the real path, not the link


class FakeMcp(BaseHTTPRequestHandler):
    """Answers tools/call like Meko: JSON for most tools, an event stream for 'sse_tool'."""

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        name = req["params"].get("name")
        if name == "fails":
            payload = {"error": "not_found", "detail": "nope"}
        else:
            payload = {"echo": req["params"].get("arguments")}
        msg = {"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
        if name == "sse_tool":
            body, ctype = f"event: message\ndata: {json.dumps(msg)}\n\n".encode(), "text/event-stream"
        else:
            body, ctype = json.dumps(msg).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class ClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), FakeMcp)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.meko = Meko(url=f"http://127.0.0.1:{cls.srv.server_port}/mcp", token="t")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_json_reply_and_none_args_dropped(self):
        self.assertEqual(self.meko.call("x", a=1, b=None), {"echo": {"a": 1}})

    def test_event_stream_reply(self):
        self.assertEqual(self.meko.call("sse_tool", q="hi"), {"echo": {"q": "hi"}})

    def test_in_band_error_raises(self):
        with self.assertRaises(MekoError):
            self.meko.call("fails")


if __name__ == "__main__":
    unittest.main()


class PromotedLessonIndexingTest(unittest.TestCase):
    """INC-112 (Claude run): a lesson promoted seconds earlier was not yet searchable. memory_promote now
    waits (bounded) until knowledgebase_search returns each promoted lesson."""

    def test_waits_until_promoted_lesson_is_searchable(self):
        from incident_trail.agents import _wait_until_searchable

        class Stub:
            calls = 0

            def call(self, tool, **kw):
                self.calls += 1
                hit = {"metadata_filters": {"source": "memory", "memory_id": "m1"}, "id": "k1", "chunk_text": "x"}
                return {"results": [hit] if self.calls >= 3 else []}

        s = Stub()
        self.assertTrue(_wait_until_searchable(s, "dp", "c", ["m1"], ["lesson text"], timeout=10))
        self.assertEqual(s.calls, 3)

    def test_gives_up_after_timeout(self):
        from incident_trail.agents import _wait_until_searchable

        class Never:
            def call(self, tool, **kw):
                return {"results": []}

        self.assertFalse(_wait_until_searchable(Never(), "dp", "c", ["m1"], ["t"], timeout=1.5))
