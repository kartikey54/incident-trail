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
