"""The thinking part of each agent.

Two reasoners share one interface and one prompt builder:

* RuleReasoner (default) is a small, transparent rule engine. It makes the
  demo reproducible and runs with no model key.
* ClaudeReasoner sends the same prompt to Claude and expects the same JSON
  back. Set ANTHROPIC_API_KEY (and optionally ANTHROPIC_BASE_URL,
  INCIDENT_TRAIL_MODEL) and pass --model claude.

Every call returns (result, usage) where usage = {"tokens_in", "tokens_out"}.
For the rule reasoner tokens_in is the size of the prompt it would have sent
(characters / 4), so token numbers are comparable between modes.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")


SCHEMAS = {
    "rule_out": '{"verdicts": [{"alert": str, "related": bool, "reason": "one short sentence", "cites": [context ids]}]} '
                '(only the non-paging alerts)',
    "diagnose": '{"hypothesis": "one sentence", "confidence": float 0-1, "signals": ["short phrase", max 5], '
                '"cites": [context ids], "known_pattern": id of an approved learning that matches, or null}',
    "plan": '{"options": [{"action": str, "command": str, "chosen": bool, "why": "one sentence"}], "cites": [context ids]} '
            '(exactly one option chosen; prefer the runbooks and approved learnings)',
    "postmortem": '{"summary": "two sentences", "root_cause": "one sentence", '
                  '"learnings": ["1 or 2 short reusable rules: symptom pattern, root cause, fix"]}',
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

    def run(self, task: str, payload: dict, context: list[dict]) -> tuple[dict, dict]:
        prompt = build_prompt(task, payload, context)
        result = getattr(self, task)(payload, context)
        return result, {"tokens_in": est_tokens(prompt), "tokens_out": est_tokens(json.dumps(result))}

    # -- tasks -------------------------------------------------------------
    @staticmethod
    def _learning(context: list[dict]) -> dict | None:
        for c in context:
            t = c["text"].lower()
            if c["kind"] == "learning" and "pool" in t and ("roll back" in t or "rollback" in t or "fix" in t):
                return c
        return None

    def rule_out(self, p: dict, context: list[dict]) -> dict:
        verdicts = []
        for a in p["alerts"]:
            if a.get("severity") == "page":
                continue
            name = a["name"]
            unrelated_phrases = ("not a backend incident", "cannot cause user-facing", "not user-facing")
            hits = [c for c in context if c["kind"] == "runbook" and c.get("alert") == name]
            hit = next((c for c in hits if any(ph in c["text"].lower() for ph in unrelated_phrases)), None)
            unrelated = hit is not None
            hit = hit or (hits[0] if hits else None)
            verdicts.append({
                "alert": name,
                "related": not unrelated,
                "reason": ("runbook says it cannot explain API 5xx" if unrelated else "no runbook rules it out"),
                "cites": [hit["ref"]] if hit else [],
            })
        return {"verdicts": verdicts}

    def diagnose(self, p: dict, context: list[dict]) -> dict:
        m = p["metrics"]
        signals, cites = [], []
        if sum(1 for ln in p["logs"] if re.search(r"pool|connection is not available", ln, re.I)) >= 2:
            signals.append("repeated pool timeout errors in logs")
        if m["pool_active"] >= m["pool_max"]:
            signals.append(f"pool saturated ({m['pool_active']}/{m['pool_max']} active)")
        if m["db_cpu_percent"] < 50 and m["db_lock_waits"] == 0:
            signals.append(f"database healthy (cpu {m['db_cpu_percent']}%, no lock waits)")
        change = None
        for d in p["deploys"]:
            minutes = (_ts(p["opened_at"]) - _ts(d["at"])).total_seconds() / 60
            for key, (old, new) in d.get("config_diff", {}).items():
                if "pool" in key.lower() and int(new) < int(old) and minutes <= 30:
                    change = (d, key, old, new, int(minutes))
        if change:
            d, key, old, new, minutes = change
            signals.append(f"deploy {d['version']} {minutes} min before lowered {key} {old} -> {new}")
        runbook = next((c for c in context if c["kind"] == "runbook" and "pool exhaustion" in c["text"].lower()), None)
        if runbook:
            cites.append(runbook["ref"])
        learning = self._learning(context)
        if learning:
            cites.append(learning["ref"])
        if change:
            d, key, old, new, _ = change
            hyp = f"Connection pool exhausted: {d['version']} lowered {key} from {old} to {new}"
        else:
            hyp = "Unknown: no pool-size change found; escalate to a human"
        conf = round(min(0.97, 0.35 + 0.15 * len(signals) + (0.15 if learning else 0)), 2)
        return {"hypothesis": hyp, "confidence": conf, "signals": signals, "cites": cites,
                "known_pattern": learning["ref"] if learning else None}

    def plan(self, p: dict, context: list[dict]) -> dict:
        if "unknown" in p["hypothesis"].lower() or not p.get("deploys"):
            return {"options": [{"action": "escalate to a human", "command": "page secondary on-call", "chosen": True,
                                 "why": "no confident diagnosis; no runbook fix applies"}], "cites": []}
        d = p["deploys"][0]
        rollback = {"action": f"roll back {p['service']} to {d['previous']}",
                    "command": f"deployctl rollback {p['service']} --to {d['previous']}", "chosen": True,
                    "why": "a deploy in the last 30 minutes lowered the pool size; rollback restores code and config"}
        cites = [c["ref"] for c in context if c["kind"] in ("runbook", "learning")
                 and ("roll back" in c["text"].lower() or "rollback" in c["text"].lower())][:3]
        if self._learning(context):
            rollback["why"] += "; the same fix was approved as team knowledge after an earlier incident"
            return {"options": [rollback], "cites": cites}
        return {"options": [
            rollback,
            {"action": "raise the pool size by hand", "command": "kubectl set env ...", "chosen": False,
             "why": "runbook says not to: hides the real change and drifts from git"},
            {"action": "restart pods", "command": "kubectl rollout restart ...", "chosen": False,
             "why": "no leak suspected; the low pool size would come straight back"},
        ], "cites": cites}

    def postmortem(self, p: dict, context: list[dict]) -> dict:
        h = p["hypothesis"]
        return {
            "summary": f"{p['title']}. {p['service']} returned 5xx after {p['deploy']} until it was rolled back.",
            "root_cause": h,
            "learnings": [
                f"Pattern: API 5xx after a deploy, logs full of connection pool timeouts ('timeout acquiring "
                f"connection', 'Connection is not available'), pool saturated, database healthy. Root cause: the deploy "
                f"lowered the connection pool size. Fix: roll back the deploy first, do not raise the pool by hand. "
                f"Seen in {p['id']} ({p['service']} {p['deploy']}).",
                "Guardrail: CI should flag any config change that lowers a connection pool size by more than half.",
            ],
        }


class ClaudeReasoner(RuleReasoner):
    """Same tasks, answered by Claude. Falls back to the rules if a reply is not valid JSON."""

    name = "claude"

    def __init__(self) -> None:
        self.key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        if not self.key:
            raise RuntimeError("--model claude needs ANTHROPIC_API_KEY")
        self.base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        self.model = os.environ.get("INCIDENT_TRAIL_MODEL", "claude-sonnet-5-5")

    def run(self, task: str, payload: dict, context: list[dict]) -> tuple[dict, dict]:
        prompt = build_prompt(task, payload, context)
        body = json.dumps({"model": self.model, "max_tokens": 1200,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(f"{self.base}/v1/messages", data=body, headers={
            "x-api-key": self.key, "Authorization": f"Bearer {self.key}",
            "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Claude API {exc.code}: {exc.read()[:300]!r}") from exc
        text = "".join(b.get("text", "") for b in data.get("content", []))
        u = data.get("usage") or {}
        sent = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        usage = {"tokens_in": sent or est_tokens(prompt),
                 "tokens_out": data.get("usage", {}).get("output_tokens", est_tokens(text))}
        match = re.search(r"\{.*\}", text, re.S)
        try:
            result = json.loads(match.group(0)) if match else None
        except json.JSONDecodeError:
            result = None
        required = {"rule_out": ["verdicts"], "diagnose": ["hypothesis", "confidence", "signals"],
                    "plan": ["options"], "postmortem": ["summary", "root_cause", "learnings"]}[task]
        if isinstance(result, dict) and task == "plan" and not any(o.get("chosen") for o in result.get("options", [])):
            result = None
        if isinstance(result, dict) and task == "diagnose":
            result.setdefault("cites", []); result.setdefault("known_pattern", None)
        if not isinstance(result, dict) or any(k not in result for k in required):
            result, _ = super().run(task, payload, context)
            result["fallback"] = "model reply was not usable JSON; used rules"
        return result, usage


def make_reasoner(kind: str) -> RuleReasoner:
    return ClaudeReasoner() if kind == "claude" else RuleReasoner()
