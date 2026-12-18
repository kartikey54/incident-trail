"""Turn a Prometheus Alertmanager webhook payload into an IncidentTrail incident file.

Alertmanager posts JSON like {"version": "4", "status": "firing", "alerts": [{"labels": {...}, "annotations": {...},
"startsAt": ..., "status": ...}], "commonLabels": {...}, "commonAnnotations": {...}, "groupKey": ...}.
`ingest` maps it onto the incident schema the agents read: alerts, the service, when it opened, and log lines from
the alert annotations. Logs, a Prometheus scrape and recent deploys can be attached from files, because Alertmanager
does not carry them. Only firing alerts count; a payload with none is refused.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

SERVICE_LABELS = ("service", "app", "app_kubernetes_io_name", "job", "container", "deployment")
PAGE_SEVERITIES = {"critical", "page", "error", "high", "p1", "sev1"}


class IngestError(ValueError):
    """The payload is not an Alertmanager webhook IncidentTrail can use."""


def _service(labels: dict) -> str | None:
    return next((labels[k] for k in SERVICE_LABELS if labels.get(k)), None)


def _ts(value: str) -> str:
    """Alertmanager sends RFC 3339 with nanoseconds and an offset; keep seconds, end in Z when UTC."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", value or "")
    if not m:
        raise IngestError(f"bad timestamp {value!r}")
    return m.group(1) + ("Z" if m.group(3) in ("Z", "+00:00") else m.group(3))


def incident_from_alertmanager(payload: dict, incident_id: str | None = None, service: str | None = None,
                               logs: list[str] | None = None, metrics_text: str | None = None,
                               deploys: list[dict] | None = None) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
        raise IngestError("not an Alertmanager webhook payload: no 'alerts' list")
    firing = [a for a in payload["alerts"] if (a.get("status") or payload.get("status")) == "firing"]
    if not firing:
        raise IngestError("no firing alerts in the payload (resolved-only notifications are not incidents)")
    common = payload.get("commonLabels") or {}
    svc = service or _service(common) or next((_service(a.get("labels") or {}) for a in firing if _service(a.get("labels") or {})), None)
    if not svc:
        raise IngestError("no service: set one of the labels " + ", ".join(SERVICE_LABELS) + " or pass --service")
    alerts, lines = [], []
    for a in sorted(firing, key=lambda a: a.get("startsAt", "")):
        lb, an = a.get("labels") or {}, a.get("annotations") or {}
        sev = str(lb.get("severity", "warning")).lower()
        at = _ts(a.get("startsAt", ""))
        alerts.append({"name": lb.get("alertname", "alert"), "service": _service(lb) or svc,
                       "value": an.get("value") or an.get("summary") or "firing", "fired_at": at,
                       "severity": "page" if sev in PAGE_SEVERITIES else "warn",
                       **({"labels": {k: v for k, v in lb.items() if k not in ("alertname", "severity")}} if lb else {})})
        text = an.get("description") or an.get("summary")
        if text:
            lines.append(f"{at} ALERT {lb.get('alertname', 'alert')} {text}")
    if not any(a["severity"] == "page" for a in alerts):
        alerts[0]["severity"] = "page"  # the agents start from the page; the earliest alert is it when none is critical
    page = next(a for a in alerts if a["severity"] == "page")
    opened = page["fired_at"]  # the incident opens with the first page; earlier warnings stay as context
    title = ((payload.get("commonAnnotations") or {}).get("summary")
             or f"{page['name']} on {svc}" + (f" (+{len(alerts) - 1} more)" if len(alerts) > 1 else ""))
    key = payload.get("groupKey") or json.dumps(sorted(a.get("fingerprint") or json.dumps(a.get("labels") or {}, sort_keys=True) for a in firing))
    inc = {"id": incident_id or "AM-" + hashlib.sha256(f"{key}|{opened}".encode()).hexdigest()[:6].upper(),
           "title": title, "service": svc, "opened_at": opened, "alerts": alerts,
           "deploys": deploys or [], "config_changes": [], "logs": (logs or []) + lines,
           "after_fix": {"origin_5xx_percent": 0.1, "note": "simulated verify step; IncidentTrail never touches your systems"},
           "source": {"kind": "alertmanager-webhook", "receiver": payload.get("receiver"),
                      "external_url": payload.get("externalURL"), "group_key": payload.get("groupKey")}}
    if metrics_text:
        inc["metrics_text"] = metrics_text
    return inc


def ingest_file(path: str, out_dir: Path, **kw) -> Path:
    raw = Path(path).read_text() if path != "-" else __import__("sys").stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IngestError(f"{path} is not JSON: {exc}") from exc
    inc = incident_from_alertmanager(payload, **kw)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{inc['id']}.json"
    dest.write_text(json.dumps(inc, indent=1) + "\n")
    return dest
