"""`ingest`: Alertmanager webhook payloads become incident files the agents can run. No Meko needed."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from incident_trail import agents
from incident_trail.__main__ import main
from incident_trail.agents import EVIDENCE_KEYS
from incident_trail.ingest import IngestError, incident_from_alertmanager
from incident_trail.reasoner import detect_signals

EXAMPLE = Path(__file__).resolve().parent.parent / "data" / "alertmanager" / "example-webhook.json"


def example():
    return json.loads(EXAMPLE.read_text())


class IngestTest(unittest.TestCase):
    def test_firing_alerts_become_an_incident(self):
        inc = incident_from_alertmanager(example())
        self.assertEqual(inc["service"], "checkout-api")
        self.assertEqual([a["name"] for a in inc["alerts"]], ["PoolNearlyExhausted", "HighErrorRate"])  # resolved one dropped
        self.assertEqual([a["severity"] for a in inc["alerts"]], ["warn", "page"])
        self.assertEqual(inc["opened_at"], "2027-01-20T14:39:20Z")  # the page, nanoseconds trimmed
        self.assertIn("2027-01-20T14:39:20Z ALERT HighErrorRate checkout-api 5xx rate is 6.1% (threshold 2%)", inc["logs"])
        self.assertTrue(inc["id"].startswith("AM-"))
        self.assertEqual(inc["id"], incident_from_alertmanager(example())["id"])  # same payload, same id

    def test_attached_evidence_reaches_the_detectors(self):
        logs = ["2027-01-20T14:39:01Z ERROR checkout-api HikariPool-1 - Connection is not available, request timed out after 30000ms"] * 2
        metrics = "hikaricp_connections_active{pool=\"main\"} 4\nhikaricp_connections_max{pool=\"main\"} 4\npg_cpu_percent 20\npg_locks_waiting 0\n"
        deploys = [{"service": "checkout-api", "version": "v2", "previous": "v1", "at": "2027-01-20T14:22:00Z",
                    "config_diff": {"DB_POOL_MAX": ["24", "4"]}}]
        inc = incident_from_alertmanager(example(), incident_id="INC-2041", logs=logs, metrics_text=metrics, deploys=deploys)
        sig = detect_signals({k: inc[k] for k in EVIDENCE_KEYS if k in inc})["signals"]
        for s in ("pool_timeouts_in_logs", "pool_saturated", "db_healthy", "recent_deploy", "pool_lowered_by_deploy"):
            self.assertIn(s, sig)
        self.assertNotIn("truth", inc)

    def test_bad_payloads_are_refused_in_one_sentence(self):
        resolved = example()
        for a in resolved["alerts"]:
            a["status"] = "resolved"
        no_service = {"alerts": [{"status": "firing", "labels": {"alertname": "X"}, "startsAt": "2027-01-01T00:00:00Z"}]}
        for bad, words in (({"foo": 1}, "no 'alerts'"), (resolved, "no firing"), (no_service, "no service")):
            with self.assertRaises(IngestError) as ctx:
                incident_from_alertmanager(bad)
            self.assertIn(words, str(ctx.exception))
        self.assertEqual(incident_from_alertmanager(no_service, service="api")["alerts"][0]["severity"], "page")

    def test_cli_writes_a_file_the_loader_finds(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"INCIDENT_TRAIL_INCIDENTS": ""}):
            main(["ingest", str(EXAMPLE), "--id", "AM-TEST", "--out", d])
            inc = json.loads((Path(d) / "AM-TEST.json").read_text())
            self.assertEqual(inc["source"]["kind"], "alertmanager-webhook")
            with mock.patch.dict(os.environ, {"INCIDENT_TRAIL_INCIDENTS": d}):
                self.assertEqual(agents.load_incident("AM-TEST")["service"], "checkout-api")


if __name__ == "__main__":
    unittest.main()
