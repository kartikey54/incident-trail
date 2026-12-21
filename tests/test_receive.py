"""`receive`: the live Alertmanager webhook receiver, with the payload, scrape and logs recorded from
examples/live-alert. No Meko or Docker needed."""

import json
import queue
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from incident_trail.receive import collect, handle, make_server
from incident_trail.reasoner import detect_signals

REC = Path(__file__).resolve().parent.parent / "examples" / "live-alert" / "recorded"


def post(url: str, body: bytes) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read().decode()


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.inbox: queue.Queue = queue.Queue()
        self.srv = make_server("127.0.0.1", 0, self.inbox, log=lambda m: None)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/alertmanager"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_firing_webhook_is_accepted(self):
        status, text = post(self.url, (REC / "webhook.json").read_bytes())
        self.assertEqual((status, text.strip()), (200, "accepted"))
        item = self.inbox.get(timeout=2)
        self.assertEqual(sorted(a["labels"]["alertname"] for a in item["payload"]["alerts"]), ["HighErrorRate", "VolumeAlmostFull"])

    def test_resolved_only_is_ignored_and_junk_refused(self):
        resolved = json.loads((REC / "webhook.json").read_text())
        resolved["status"] = "resolved"
        for a in resolved["alerts"]:
            a["status"] = "resolved"
        self.assertEqual(post(self.url, json.dumps(resolved).encode())[0], 200)
        self.assertEqual(post(self.url, b"not json")[0], 400)
        self.assertEqual(post(self.url, b'{"hello": 1}')[0], 400)
        self.assertTrue(self.inbox.empty())


class _Metrics(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = (REC / "scrape.prom").read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HandleTest(unittest.TestCase):
    def test_recorded_live_alert_becomes_a_disk_full_incident(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Metrics)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                item = {"payload": json.loads((REC / "webhook.json").read_text()), "received_at": "2026-12-21T10:47:57Z"}
                dest = handle(item, Path(tmp), [f"http://127.0.0.1:{srv.server_address[1]}/metrics"],
                              f"{sys.executable} -c \"import sys; sys.stdout.write(open(sys.argv[1]).read())\" {REC / 'logs.txt'}", 120)
                inc = json.loads(dest.read_text())
                saved = sorted(p.name.split("-")[0] for p in Path(tmp).iterdir())
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(saved, ["AM", "logs", "scrape", "webhook"])  # the evidence is kept next to the incident
        self.assertEqual(inc["service"], "exports-api")
        self.assertEqual(inc["opened_at"], "2026-12-21T10:47:52Z")  # the critical alert, not the earlier warning
        self.assertIn("exports_volume_used_percent", inc["metrics_text"])
        self.assertTrue(any("No space left on device" in ln for ln in inc["logs"]))
        sig = detect_signals(inc)["signals"]
        self.assertIn("disk_full_in_logs", sig)
        self.assertIn("volume_nearly_full", sig)

    def test_failed_scrape_and_logs_are_written_into_the_evidence(self):
        text, lines = collect(["http://127.0.0.1:9/metrics"], f"{sys.executable} -c \"import sys; sys.exit(3)\"", 10, timeout=2)
        self.assertIn("scrape of http://127.0.0.1:9/metrics failed", text)
        self.assertEqual(lines, ["# logs command exited 3"])


if __name__ == "__main__":
    unittest.main()
