"""Steady traffic for exports-api: one export and three report reads per second."""

import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("TARGET", "http://exports-api:8080")


def hit(method: str, path: str) -> None:
    try:
        urllib.request.urlopen(urllib.request.Request(BASE + path, method=method, data=b"" if method == "POST" else None), timeout=5).read()
    except (urllib.error.URLError, OSError):
        pass  # a 500 is the point; the service logs it


while True:
    hit("POST", "/v1/exports")
    for n in range(3):
        hit("GET", f"/v1/reports/{n + 1}")
    time.sleep(1)
