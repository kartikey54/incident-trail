"""A webhook receiver for Prometheus Alertmanager: point a webhook_config at it and each firing notification becomes
an incident, with the service's scrape and logs taken at the moment the alert arrived.

Alertmanager carries labels and annotations, not evidence. So on each firing payload the receiver also
  - fetches each --metrics-url (a Prometheus text endpoint, usually the service's own /metrics), and
  - runs --logs-cmd (any command that prints the service's recent log lines, e.g. `kubectl logs --since=15m ...`
    or `docker compose logs ...`), keeping the last --log-lines lines.
It saves the raw payload, the scrape and the logs next to the incident file, so the run can be audited later, and
answers Alertmanager with 200 before the agents start (Alertmanager retries on a slow or failed reply).
Standard library only. Binds 127.0.0.1 unless told otherwise.
"""

from __future__ import annotations

import json
import queue
import shlex
import subprocess
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .ingest import IngestError, ingest_file


def _firing(payload: dict) -> bool:
    return isinstance(payload, dict) and any(
        (a.get("status") or payload.get("status")) == "firing" for a in payload.get("alerts") or [] if isinstance(a, dict))


def make_server(host: str, port: int, inbox: "queue.Queue[dict]", log=print) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, status: int, text: str) -> None:
            body = (text + "\n").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._reply(200, "incident-trail receiver: POST Alertmanager webhooks here")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 5_000_000:
                return self._reply(400, "empty or too large")
            try:
                payload = json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                return self._reply(400, "not JSON")
            if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
                return self._reply(400, "not an Alertmanager webhook payload")
            if not _firing(payload):
                log(f"ignored a notification with no firing alerts ({payload.get('status')})")
                return self._reply(200, "ignored: nothing firing")
            inbox.put({"payload": payload, "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            self._reply(200, "accepted")

    return ThreadingHTTPServer((host, port), Handler)


def collect(metrics_urls: list[str], logs_cmd: str | None, log_lines: int, timeout: float = 10) -> tuple[str, list[str]]:
    """Scrape each metrics URL and run the logs command now. A failure is written into the evidence, not hidden."""
    scrapes = []
    for url in metrics_urls:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                text = r.read().decode("utf-8", "replace")
            scrapes.append(f"# scraped {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} from {url}\n{text}")
        except OSError as exc:
            scrapes.append(f"# scrape of {url} failed: {exc}\n")
    lines: list[str] = []
    if logs_cmd:
        try:
            out = subprocess.run(shlex.split(logs_cmd), capture_output=True, text=True, timeout=timeout * 3)
            lines = [ln for ln in (out.stdout + out.stderr).splitlines() if ln.strip()][-log_lines:]
            if out.returncode != 0:
                lines.append(f"# logs command exited {out.returncode}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            lines = [f"# logs command failed: {exc}"]
    return "".join(scrapes), lines


def handle(item: dict, out_dir: Path, metrics_urls: list[str], logs_cmd: str | None, log_lines: int,
           service: str | None = None) -> Path:
    """Save the evidence and write the incident file; returns its path."""
    metrics_text, lines = collect(metrics_urls, logs_cmd, log_lines)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = item["received_at"].replace(":", "").replace("-", "")
    raw = out_dir / f"webhook-{stamp}.json"
    raw.write_text(json.dumps(item["payload"], indent=1) + "\n")
    if metrics_text:
        (out_dir / f"scrape-{stamp}.prom").write_text(metrics_text)
    if lines:
        (out_dir / f"logs-{stamp}.txt").write_text("\n".join(lines) + "\n")
    return ingest_file(str(raw), out_dir, service=service, logs=lines or None, metrics_text=metrics_text or None)


__all__ = ["IngestError", "collect", "handle", "make_server"]
