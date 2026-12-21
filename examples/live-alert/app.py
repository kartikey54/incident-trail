"""exports-api: a small service with a real bug, for the live alert example.

POST /v1/exports writes a report file to its scratch volume and never deletes it (no retention). The volume is a
small tmpfs, so under steady load it fills, writes fail with ENOSPC and the service returns 500s. GET /v1/reports/N
reads only and keeps working. /metrics is Prometheus text. Standard library only.
"""

import collections
import errno
import itertools
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRATCH = os.environ.get("SCRATCH_DIR", "/var/tmp/exports")
EXPORT_BYTES = int(os.environ.get("EXPORT_BYTES", str(512 * 1024)))
WINDOW_S = 60
seq = itertools.count(1)
lock = threading.Lock()
codes = collections.Counter()
recent = collections.deque()  # (time, status) for the 5xx percentage over the last minute


def log(level: str, msg: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{now} {level:<5} exports-api {msg}", flush=True)


def record(status: int) -> None:
    now = time.time()
    with lock:
        codes[status] += 1
        recent.append((now, status))
        while recent and recent[0][0] < now - WINDOW_S:
            recent.popleft()


def metrics() -> str:
    st = os.statvfs(SCRATCH)
    size, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    with lock:
        total = len(recent)
        bad = sum(1 for _, s in recent if s >= 500)
        counts = dict(codes)
    out = ["# HELP exports_http_5xx_percent share of requests in the last 60 s that returned 5xx",
           "# TYPE exports_http_5xx_percent gauge",
           f'exports_http_5xx_percent{{service="exports-api"}} {100 * bad / total if total else 0:.1f}',
           "# TYPE exports_volume_used_percent gauge",
           f'exports_volume_used_percent{{service="exports-api",mount="{SCRATCH}"}} {100 * (size - free) / size:.1f}',
           f'exports_volume_size_bytes{{service="exports-api",mount="{SCRATCH}"}} {size}',
           "# TYPE exports_http_requests_total counter"]
    out += [f'exports_http_requests_total{{service="exports-api",code="{c}"}} {n}' for c, n in sorted(counts.items())]
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # our own log lines only
        pass

    def reply(self, status: int, body: str, ctype: str = "text/plain") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/metrics":
            return self.reply(200, metrics(), "text/plain; version=0.0.4")
        if self.path == "/healthz" or self.path.startswith("/v1/reports/"):
            record(200)
            return self.reply(200, "ok\n")
        self.reply(404, "not found\n")

    def do_POST(self):
        if self.path != "/v1/exports":
            return self.reply(404, "not found\n")
        path = f"{SCRATCH}/export-{next(seq)}.csv"
        try:
            with open(path, "wb") as f:
                f.write(os.urandom(EXPORT_BYTES))
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            try:
                os.remove(path)  # a partial file would hide how full the volume is
            except OSError:
                pass
            log("ERROR", f"OSError: [Errno 28] No space left on device: '{path}'")
            log("ERROR", "POST /v1/exports 500")
            record(500)
            return self.reply(500, "export failed\n")
        log("INFO", "POST /v1/exports 201")
        record(201)
        self.reply(201, path + "\n")


if __name__ == "__main__":
    os.makedirs(SCRATCH, exist_ok=True)
    log("INFO", f"listening on :8080, scratch {SCRATCH}")
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
