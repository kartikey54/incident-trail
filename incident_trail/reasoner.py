"""The thinking part of each agent.

Evidence extraction is plain code: `detect_signals` turns logs, metrics and
deploys into named signals (for example `pool_lowered_by_deploy`). Every
reasoner gets the raw evidence and those signals.

Two reasoners share one interface and one prompt builder:

* ClaudeReasoner sends the prompt to Claude and expects JSON back. Set
  ANTHROPIC_API_KEY (and optionally ANTHROPIC_BASE_URL, INCIDENT_TRAIL_MODEL)
  and pass --model claude. Token numbers are the API's own usage counts.
* RuleReasoner is a small, transparent rule engine with no model key. It makes
  CI and offline runs reproducible. Its token numbers are prompt size / 4.

Every call returns (result, usage) with usage = {"tokens_in", "tokens_out",
"measured"}.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Evidence -> named signals (deterministic, shared by every reasoner)
# --------------------------------------------------------------------------- #
POOL_LOG = re.compile(r"timeout acquiring connection|connection is not available|queuepool limit|pool_timeout", re.I)
SIGNAL_TEXT = {
    "pool_timeouts_in_logs": "repeated connection-pool timeouts in the logs",
    "pool_saturated": "pool saturated (active connections at the maximum)",
    "db_healthy": "database healthy (CPU under 50%, no lock waits)",
    "db_saturated": "database saturated (CPU over 80% or lock waits)",
    "recent_deploy": "a deploy in the 30 minutes before the page",
    "no_recent_deploy": "no deploy in the 30 minutes before the page",
    "pool_lowered_by_deploy": "that deploy lowered a connection pool size",
    "long_running_query": "one database session running for more than 5 minutes",
}


def detect_signals(p: dict) -> dict:
    """Return {"signals": [names], "facts": {...}} from the incident evidence."""
    m, sig, facts = p.get("metrics") or {}, [], {}
    if sum(1 for ln in p.get("logs", []) if POOL_LOG.search(ln)) >= 2:
        sig.append("pool_timeouts_in_logs")
    if m.get("pool_max") and m.get("pool_active", 0) >= m["pool_max"]:
        sig.append("pool_saturated")
    cpu, locks = m.get("db_cpu_percent", 0), m.get("db_lock_waits", 0)
    if cpu < 50 and locks == 0:
        sig.append("db_healthy")
    if cpu >= 80 or locks > 0:
        sig.append("db_saturated")
    recent = []
    for d in p.get("deploys", []):
        minutes = (_ts(p["opened_at"]) - _ts(d["at"])).total_seconds() / 60
        if 0 <= minutes <= 30:
            recent.append((d, int(minutes)))
    sig.append("recent_deploy" if recent else "no_recent_deploy")
    for d, minutes in recent:
        facts["deploy"] = {"version": d["version"], "previous": d["previous"], "minutes_before": minutes}
        for key, (old, new) in (d.get("config_diff") or {}).items():
            if "pool" in key.lower() and str(old).isdigit() and str(new).isdigit() and int(new) < int(old):
                sig.append("pool_lowered_by_deploy")
                facts["config_change"] = {"key": key, "old": old, "new": new}
    q = m.get("top_query") or {}
    if q.get("runtime_s", 0) > 300:
        sig.append("long_running_query")
        facts["top_query"] = q
    return {"signals": sorted(set(sig)), "facts": facts}


def signature_of(text: str) -> list[str] | None:
    """Lessons carry 'Signature: a + b + c'. None when a lesson has no signature (a guardrail)."""
    mt = re.search(r"Signature:\s*([a-z_ +]+)", text)
    return [s.strip() for s in mt.group(1).split("+") if s.strip()] if mt else None


SCHEMAS = {
    "match_lessons": '{"checks": [{"lesson": context id, "match": bool, "reason": "one sentence naming the signals that '
                     'agree or differ"}]} (one check per approved learning in the context; match only when every part '
                     'of the lesson\'s pattern is present in this incident)',
    "rule_out": '{"verdicts": [{"alert": str, "related": true | false | null, "reason": "one short sentence", '
                '"cites": [context ids]}]} (only the non-paging alerts; null when no runbook covers the alert)',
    "diagnose": '{"hypothesis": "one sentence", "cause_type": "short snake_case label", "confidence": float 0-1, '
                '"signals": ["short phrase", max 5], "cites": [context ids]}',
    "plan": '{"options": [{"action": str, "command": str, "chosen": bool, "why": "one sentence"}], "cites": [context ids]} '
            '(exactly one option chosen; prefer the runbooks and approved learnings; if an approved learning already '
            'covers this cause, give only the option it prescribes)',
    "postmortem": '{"summary": "two sentences", "root_cause": "one sentence", '
                  '"learnings": ["first: the symptom pattern, root cause and fix, as one reusable rule", '
                  '"optional second: one guardrail that would prevent it"]}',
}


def build_prompt(task: str, payload: dict, context: list[dict]) -> str:
    ctx = "\n".join(f"[{c['ref']}] ({c['kind']}) {c['text']}" for c in context)
    return (
        f"You are an SRE agent. Task: {task}.\n"
        f"Answer with JSON only, shaped like {SCHEMAS[task]}.\n"
        f"Cite context by the id in square brackets.\n\n"
        f"## Incident data\n{json.dumps(payload, indent=1)}\n\n## Retrieved context\n{ctx or '(none)'}\n"
    )


class RuleReasoner:
    name = "rules"
    model = "rule engine"

    def run(self, task: str, payload: dict, context: list[dict]) -> tuple[dict, dict]:
        prompt = build_prompt(task, payload, context)
        result = getattr(self, task)(payload, context)
        return result, {"tokens_in": est_tokens(prompt), "tokens_out": est_tokens(json.dumps(result)), "measured": False}

    # -- tasks -------------------------------------------------------------
    def match_lessons(self, p: dict, context: list[dict]) -> dict:
        have = set(p["signals"])
        checks = []
        for c in context:
            if c["kind"] != "learning":
                continue
            sig = signature_of(c["text"])
            if sig is None:
                checks.append({"lesson": c["ref"], "match": False, "reason": "no symptom signature: a guardrail, not a diagnosis"})
                continue
            missing = [s for s in sig if s not in have]
            if missing:
                reason = "differs: this incident lacks " + ", ".join(missing)
                extra = [s for s in ("db_saturated", "no_recent_deploy", "long_running_query") if s in have and s not in sig]
                if extra:
                    reason += "; it shows " + ", ".join(extra)
            else:
                reason = "every signal in the lesson is present: " + ", ".join(sig)
            checks.append({"lesson": c["ref"], "match": not missing, "reason": reason})
        return {"checks": checks}

    def rule_out(self, p: dict, context: list[dict]) -> dict:
        verdicts = []
        unrelated_phrases = ("not a backend incident", "cannot cause user-facing", "not user-facing", "does not fail api")
        for a in p["alerts"]:
            if a.get("severity") == "page":
                continue
            hits = [c for c in context if c.get("alert") == a["name"]]
            if not hits:
                verdicts.append({"alert": a["name"], "related": None, "reason": "no runbook found; left for a human", "cites": []})
                continue
            hit = next((c for c in hits if any(ph in c["text"].lower() for ph in unrelated_phrases)), None)
            verdicts.append({
                "alert": a["name"], "related": hit is None,
                "reason": "runbook says it cannot explain API 5xx" if hit else "its runbook does not rule it out",
                "cites": [(hit or hits[0])["ref"]],
            })
        return {"verdicts": verdicts}

    def diagnose(self, p: dict, context: list[dict]) -> dict:
        have, facts = set(p["signals"]), p.get("facts") or {}
        signals = [SIGNAL_TEXT[s] for s in p["signals"] if s in SIGNAL_TEXT][:5]
        runbooks = [c for c in context if c["kind"] == "runbook"]
        lessons = [c for c in context if c["kind"] == "learning"]
        if {"pool_lowered_by_deploy", "pool_timeouts_in_logs"} <= have:
            cc, d = facts["config_change"], facts["deploy"]
            hyp = f"Connection pool exhausted: {d['version']} lowered {cc['key']} from {cc['old']} to {cc['new']}"
            cause, words = "pool_lowered_by_deploy", ("pool",)
        elif {"long_running_query", "db_saturated"} <= have:
            q = facts["top_query"]
            hyp = (f"Database saturated by a long-running {q.get('app', 'batch')} query (pid {q.get('pid')}, "
                   f"{q.get('runtime_s')} s) holding locks; requests queue for connections behind it")
            cause, words = "runaway_query", ("slow quer", "lock")
        else:
            return {"hypothesis": "Unknown: the signals match no runbook; escalate to a human", "cause_type": "unknown",
                    "confidence": 0.3, "signals": signals, "cites": []}
        cites = [c["ref"] for c in runbooks + lessons if any(w in c["text"].lower() for w in words)][:3]
        conf = round(min(0.97, 0.35 + 0.12 * len(signals) + (0.15 if p.get("matched_lesson") else 0)), 2)
        return {"hypothesis": hyp, "cause_type": cause, "confidence": conf, "signals": signals, "cites": cites}

    def plan(self, p: dict, context: list[dict]) -> dict:
        cause, svc, facts = p.get("cause_type"), p["service"], p.get("facts") or {}
        lesson = next((c for c in context if c["kind"] == "learning" and c.get("matched")), None)
        cites = [c["ref"] for c in context if c["kind"] in ("runbook", "learning")
                 and any(w in c["text"].lower() for w in ("roll back", "rollback", "terminate", "kill"))][:3]
        if cause == "pool_lowered_by_deploy" and p.get("deploys"):
            d = p["deploys"][0]
            best = {"action": f"roll back {svc} to {d['previous']}", "command": f"deployctl rollback {svc} --to {d['previous']}",
                    "chosen": True, "why": "a deploy in the last 30 minutes lowered the pool size; rollback restores code and config"}
            others = [
                {"action": "raise the pool size by hand", "command": f"kubectl set env deploy/{svc} ...", "chosen": False,
                 "why": "the runbook says not to: it hides the real change and drifts from git"},
                {"action": "restart pods", "command": f"kubectl rollout restart deploy/{svc}", "chosen": False,
                 "why": "no leak suspected; the low pool size would come straight back"}]
        elif cause == "runaway_query":
            q = facts.get("top_query") or {}
            best = {"action": f"terminate the runaway {q.get('app', 'batch')} session (pid {q.get('pid')})",
                    "command": f"psql -c 'SELECT pg_terminate_backend({q.get('pid')})'", "chosen": True,
                    "why": "the slow-queries runbook says to kill the runaway session first; it holds the locks everyone waits on"}
            others = [
                {"action": f"roll back {svc}", "command": f"deployctl rollback {svc}", "chosen": False,
                 "why": "no deploy in the last 30 minutes; a rollback would not release the locks"},
                {"action": "raise the pool size", "command": "kubectl set env ...", "chosen": False,
                 "why": "more connections would pile more queries onto a saturated database"}]
        else:
            return {"options": [{"action": "escalate to a human", "command": "page secondary on-call", "chosen": True,
                                 "why": "no confident diagnosis; no runbook fix applies"}], "cites": []}
        if lesson:
            best["why"] += "; an approved team lesson prescribes the same fix"
            return {"options": [best], "cites": [lesson["ref"]] + [c for c in cites if c != lesson["ref"]]}
        return {"options": [best] + others, "cites": cites}

    def postmortem(self, p: dict, context: list[dict]) -> dict:
        facts, cause = p.get("facts") or {}, p.get("cause_type")
        example = f" Example log: \"{p['example_log']}\"." if p.get("example_log") else ""
        learnings = [f"Pattern: HTTP 5xx with {', '.join(SIGNAL_TEXT[s] for s in p['signature'] if s in SIGNAL_TEXT)}."
                     f"{example} Root cause: {p['hypothesis']}. Fix: {p['fix']}; it worked in {p['id']} ({p['service']})."]
        if cause == "pool_lowered_by_deploy" and facts.get("config_change"):
            learnings.append(f"Guardrail: CI should flag any change to {facts['config_change']['key']} or another "
                             f"pool size that lowers it by more than half.")
        elif cause == "runaway_query" and facts.get("top_query"):
            q = facts["top_query"]
            learnings.append(f"Guardrail: give {q.get('app', 'batch jobs')} a statement timeout so one run cannot "
                             f"hold locks for {q.get('runtime_s')} s again.")
        return {"summary": f"{p['title']}. {p['service']} returned 5xx until: {p['fix']}.",
                "root_cause": p["hypothesis"], "learnings": learnings}


class ClaudeReasoner(RuleReasoner):
    """Same tasks, answered by Claude. A reply that is not usable JSON falls back to the rules and is marked."""

    name = "claude"

    def __init__(self) -> None:
        self.key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        if not self.key:
            raise RuntimeError("--model claude needs ANTHROPIC_API_KEY (and ANTHROPIC_BASE_URL for a proxy)")
        self.base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        self.model = os.environ.get("INCIDENT_TRAIL_MODEL", "claude-sonnet-5-5")

    def _call(self, prompt: str) -> dict:
        body = json.dumps({"model": self.model, "max_tokens": 1500, "temperature": 0,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        last = None
        for attempt in range(3):
            req = urllib.request.Request(f"{self.base}/v1/messages", data=body, headers={
                "x-api-key": self.key, "Authorization": f"Bearer {self.key}",
                "anthropic-version": "2023-06-01", "content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                last = RuntimeError(f"Claude API {exc.code}: {exc.read()[:300]!r}")
                if exc.code not in (429, 500, 502, 503, 529):
                    raise last from exc
            except urllib.error.URLError as exc:
                last = RuntimeError(f"Cannot reach the model at {self.base}: {exc.reason}")
            time.sleep(2 * (attempt + 1))
        raise last  # type: ignore[misc]

    def run(self, task: str, payload: dict, context: list[dict]) -> tuple[dict, dict]:
        prompt = build_prompt(task, payload, context)
        data = self._call(prompt)
        text = "".join(b.get("text", "") for b in data.get("content", []))
        u = data.get("usage") or {}
        sent = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        usage = {"tokens_in": sent or est_tokens(prompt), "tokens_out": int(u.get("output_tokens") or est_tokens(text)),
                 "measured": bool(sent)}
        match = re.search(r"\{.*\}", text, re.S)
        try:
            result = json.loads(match.group(0)) if match else None
        except json.JSONDecodeError:
            result = None
        required = {"match_lessons": ["checks"], "rule_out": ["verdicts"],
                    "diagnose": ["hypothesis", "confidence", "signals"],
                    "plan": ["options"], "postmortem": ["summary", "root_cause", "learnings"]}[task]
        if isinstance(result, dict) and task == "plan" and not any(o.get("chosen") for o in result.get("options", [])):
            result = None
        if isinstance(result, dict) and task == "diagnose":
            result.setdefault("cites", [])
            result.setdefault("cause_type", "unknown")
        if not isinstance(result, dict) or any(k not in result for k in required):
            result, _ = super().run(task, payload, context)
            result["fallback"] = "model reply was not usable JSON; used rules"
        return result, usage


def make_reasoner(kind: str) -> RuleReasoner:
    return ClaudeReasoner() if kind == "claude" else RuleReasoner()
