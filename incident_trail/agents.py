"""Three SRE agents that share one Meko datapack.

triage      -> stores evidence as artifacts, searches runbooks and past learnings,
               rules out noise, writes a hypothesis to shared memory
remediation -> reads the hypothesis from shared memory, plans a fix, asks a human,
               runs it (simulated), verifies it
postmortem  -> rebuilds the story from shared memory, writes the postmortem
               artifact and proposes learnings for a human to approve

Every step is one Meko conversation turn carrying input, output, reasoning,
plan and metadata (citations, evidence hashes, tokens). That is the decision log.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .ledger import Ledger
from .meko import Meko
from .reasoner import RuleReasoner, est_tokens

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATAPACK_NAME = os.environ.get("INCIDENT_TRAIL_DATAPACK", "incident-trail")

# Simulated minutes an on-call human would spend on each kind of step. Used only
# for the "time to mitigate" column, and labelled as simulated everywhere.
SIM_MINUTES = {"observe": 3, "recall": 1, "rule_out": 9, "diagnose": 7, "diagnose_known": 1,
               "plan": 6, "plan_known": 1, "approval": 2, "execute": 3, "verify": 10}

COLORS = {"triage": "36", "remediation": "33", "postmortem": "35", "human": "32", "meko": "34", "dim": "2"}


def paint(text: str, who: str) -> str:
    if os.environ.get("NO_COLOR") or not (sys.stdout.isatty() or os.environ.get("FORCE_COLOR")):
        return text
    return f"\033[{COLORS.get(who, '0')}m{text}\033[0m"


def say(who: str, text: str) -> None:
    print(f"{paint(f'[{who:>11}]', who)} {text}", flush=True)


def load_incident(incident_id: str) -> dict:
    return json.loads((DATA / "incidents" / f"{incident_id}.json").read_text())


# --------------------------------------------------------------------------- #
# Workspace: the datapack and the local state file
# --------------------------------------------------------------------------- #
class Workspace:
    def __init__(self, meko: Meko | None = None, home: Path | None = None):
        self.meko = meko or Meko()
        self.home = home or Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail"))
        self.home.mkdir(exist_ok=True)
        self.state_file = self.home / "state.json"
        self.ledger = Ledger(home=self.home)

    @property
    def datapack_id(self) -> str:
        if self.state_file.exists():
            return json.loads(self.state_file.read_text())["datapack_id"]
        for dp in self.meko.call("datapack_list", query=DATAPACK_NAME, conversation_id=self.boot_conversation()):
            if dp.get("datapack_name") == DATAPACK_NAME:  # no local state needed: find it in Meko
                return dp["datapack_id"]
        raise SystemExit("No datapack yet. Run `python -m incident_trail seed` first.")

    def boot_conversation(self) -> str:
        return "0" * 31 + "1"  # a fixed id for datapack-level calls that Meko wants one for

    def reset(self) -> None:
        for dp in self.meko.call("datapack_list", query=DATAPACK_NAME, conversation_id=self.boot_conversation()):
            if dp.get("datapack_name") == DATAPACK_NAME:
                self.meko.call("datapack_delete", datapack_id=dp["datapack_id"], conversation_id=self.boot_conversation())
                say("meko", f"deleted datapack {DATAPACK_NAME} ({dp['datapack_id']})")
        self.state_file.unlink(missing_ok=True)
        self.ledger.reset()

    def seed(self) -> str:
        boot = self.boot_conversation()
        dp = self.meko.call("datapack_create", name=DATAPACK_NAME, conversation_id=boot)
        self.state_file.write_text(json.dumps({"datapack_id": dp["datapack_id"]}))
        self.meko.call("datapack_update", datapack_id=dp["datapack_id"], conversation_id=boot,
                       description="IncidentTrail: shared SRE context (runbooks, evidence, decisions, learnings)")
        say("meko", f"created datapack {DATAPACK_NAME} ({dp['datapack_id']})")
        keys = []
        for rb in sorted((DATA / "runbooks").glob("*.md")):
            rep = self.meko.call("knowledgebase_upload_file", datapack_id=dp["datapack_id"], conversation_id=boot,
                                 agent_id="seed", path=str(rb))
            keys.append((rb.name, rep["document_key"]))
        for name, key in keys:
            for _ in range(120):
                st = self.meko.call("knowledgebase_document_status", datapack_id=dp["datapack_id"],
                                    conversation_id=boot, document_key=key)
                status = (st.get("document") or {}).get("status") or st.get("state", "")
                if str(status).upper() in ("COMPLETED", "INDEXED", "READY", "DONE"):
                    break
                if str(status).upper() == "FAILED":
                    raise RuntimeError(f"indexing {name} failed: {st}")
                time.sleep(0.5)
            say("meko", f"knowledge base <- {name} (indexed)")
        return dp["datapack_id"]


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #
@dataclass
class RunState:
    incident: dict
    datapack_id: str
    reasoner: RuleReasoner
    approver: Callable[[str], tuple[bool, str]]
    seq: int = 0
    steps: int = 0
    tokens: int = 0
    baseline: int = 0
    minutes: int = 0
    minutes_to_mitigate: int = 0
    approved_by: str | None = None
    known_pattern: str | None = None
    evidence: dict = field(default_factory=dict)  # filename -> sha256
    chain: str = ""  # hash of the previous turn, so the decision log is tamper-evident
    ws: Workspace | None = None


class Agent:
    role = "agent"

    def __init__(self, ws: Workspace, run: RunState):
        self.ws, self.meko, self.run = ws, ws.meko, run
        inc = run.incident["id"]
        self.agent_id = f"{self.role}-agent"
        conv = self.meko.call(
            "conversation_create", agent_id=self.agent_id, datapack_id=run.datapack_id,
            title=f"{inc} {self.role}", session_id=f"{inc}:{self.role}",
            metadata=json.dumps({"incident": inc, "agent": self.role}))
        self.conversation_id = conv["id"]
        self.seen: dict[str, str] = {}  # context id -> text, so each trace turn carries what it cited
        self._t = time.monotonic()
        self._think_tokens = 0
        self._baseline = 0

    def _args(self) -> dict:
        return {"agent_id": self.agent_id, "datapack_id": self.run.datapack_id, "conversation_id": self.conversation_id}

    def search(self, query: str, limit: int = 6) -> list[dict]:
        """context_search across knowledge, every agent's memory and past conversations."""
        rep = self.meko.call("context_search", query=query, limit=limit, **self._args())
        res = rep.get("results", {})
        out: list[dict] = []
        for kb in res.get("knowledge_base") or []:
            meta = kb.get("metadata_filters") or {}
            if meta.get("source") == "memory":
                out.append({"kind": "learning", "id": f"learning:{meta.get('memory_id', kb['id'])}", "text": kb["chunk_text"]})
            else:
                out.append({"kind": "runbook", "id": f"kb:{kb['id']}", "text": kb["chunk_text"]})
        for m in res.get("memory") or []:
            src = (m.get("metadata") or {}).get("meko_agent_id", m.get("agent_id"))
            out.append({"kind": "memory", "id": f"memory:{m['id']}", "text": f"({src}) {m['memory']}"})
        for c in ((res.get("conversation") or {}).get("hits") or [])[:3]:
            out.append({"kind": "conversation", "id": f"msg:{c['message_id']}", "text": c["content"][:400]})
        for i, c in enumerate(out, 1):
            c["ref"] = f"{c['kind'][0].upper()}{i}"
            self.seen[c["id"]] = c["text"]
        return out

    def remember(self, text: str, kind: str, **meta) -> str:
        md = {"incident": self.run.incident["id"], "kind": kind, "agent": self.role, **meta}
        rep = self.meko.call("memory_add", text=text, metadata=json.dumps(md), **self._args())
        mid = rep["results"][0]["id"]
        self.seen[f"memory:{mid}"] = text
        return mid

    def think(self, task: str, payload: dict, context: list[dict]) -> dict:
        result, usage = self.run.reasoner.run(task, payload, context)
        self.run.tokens += usage["tokens_in"]
        self._baseline = self.ws_baseline_tokens(payload)
        self.run.baseline += self._baseline
        result["_tokens_in"] = usage["tokens_in"]
        self._think_tokens = usage["tokens_in"]
        return result

    def ws_baseline_tokens(self, payload: dict) -> int:
        """What a no-memory agent would send: every runbook + all incident data + every past trace."""
        runbooks = sum(est_tokens(p.read_text()) for p in (DATA / "runbooks").glob("*.md"))
        past = sum(r[0] for r in self.ws.ledger.execute("SELECT COALESCE(SUM(tokens_sent),0) FROM decisions"))
        return runbooks + est_tokens(json.dumps(payload)) + int(past or 0)

    def step(self, name: str, *, input: str, output: str, reasoning: str, plan: list[str],
             cites: list[str] = (), evidence: list[str] = (), tokens: int = 0, sim: str | None = None,
             extra: dict | None = None) -> str:
        r = self.run
        r.seq += 1
        r.steps += 1
        r.minutes += SIM_MINUTES[sim or name]
        meta = {"incident": r.incident["id"], "agent": self.role, "step": name, "seq": r.seq,
                "cites": list(cites), "evidence": list(evidence), "tokens_sent": tokens,
                "sim_minute": r.minutes, "reasoner": r.reasoner.name,
                "elapsed_ms": int((time.monotonic() - self._t) * 1000), "think_tokens": self._think_tokens,
                "baseline_tokens": self._baseline,
                "cited": [{"id": c, "text": self.seen.get(c, "")[:280]} for c in cites], **(extra or {})}
        meta["prev_hash"] = r.chain
        meta["turn_hash"] = r.chain = turn_hash(r.chain, input, output, reasoning, meta)
        self._think_tokens = self._baseline = 0
        rep = self.meko.call("conversation_add_message", input=input, output=output, reasoning=reasoning,
                             plan=json.dumps(plan), metadata=json.dumps(meta), **self._args())
        self.ws.ledger.add_decision({
            "incident_id": r.incident["id"], "seq": r.seq, "agent": self.role, "step": name,
            "summary": output[:500], "meko_conversation_id": self.conversation_id,
            "meko_message_id": rep["message_id"], "cites": json.dumps(list(cites)),
            "evidence": json.dumps(list(evidence)), "tokens_sent": tokens})
        self._t = time.monotonic()
        return rep["message_id"]


HASHED_META = ("incident", "agent", "step", "seq", "cites", "evidence", "approved", "approver", "reviewer", "promoted")


def turn_hash(prev: str, input: str, output: str, reasoning: str, meta: dict | None = None) -> str:
    """Hash of a turn's content, the decision-relevant metadata and the previous turn's hash."""
    core = json.dumps({k: (meta or {}).get(k) for k in HASHED_META}, sort_keys=True)
    return hashlib.sha256("\x1f".join([prev, input, output, reasoning, core]).encode()).hexdigest()


def _ctx_line(ctx: list[dict]) -> str:
    kinds: dict[str, int] = {}
    for c in ctx:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    return ", ".join(f"{v} {k}" for k, v in kinds.items()) or "nothing"


class Triage(Agent):
    role = "triage"

    def work(self) -> dict:
        inc, r = self.run.incident, self.run
        # 1. observe: store raw evidence as content-addressed artifacts
        files = {
            "alerts.json": json.dumps(inc["alerts"], indent=1),
            "app.log": "\n".join(inc["logs"]) + "\n",
            "deploys.json": json.dumps(inc["deploys"], indent=1),
            "metrics.json": json.dumps(inc["metrics"], indent=1),
        }
        for fname, body in files.items():
            rep = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-{fname}", body.encode(),
                                         "application/json" if fname.endswith(".json") else "text/plain",
                                         agent_id=self.agent_id, datapack_id=r.datapack_id)
            r.evidence[fname] = rep["content_hash"]
        self.step("observe", input=f"page: {inc['title']}",
                  output=f"stored {len(files)} evidence artifacts: " + ", ".join(f"{k}={v[:10]}" for k, v in r.evidence.items()),
                  reasoning="Keep the raw evidence before any model call, so every later decision can be checked against it.",
                  plan=["store evidence", "search runbooks and past learnings", "rule out noise", "diagnose"],
                  evidence=list(r.evidence.values()), extra={"evidence_files": dict(r.evidence)})
        say("triage", f"stored {len(files)} evidence artifacts in Meko (sha256 {', '.join(v[:8] for v in r.evidence.values())})")

        # 2. recall: one context_search over runbooks, learnings, memory, conversations
        page = next(a for a in inc["alerts"] if a["severity"] == "page")
        first_error = inc["logs"][0].split(" ", 3)[-1]
        query = f"{inc['service']} {page['name']} {page['value']} after deploy. Log: {first_error}"
        ctx = self.search(query, limit=8)
        learning = RuleReasoner._learning(ctx)
        self.step("recall", input=query, output=f"context_search returned {_ctx_line(ctx)}",
                  reasoning="Look for a runbook or an approved learning before investigating from scratch.",
                  plan=["use a known pattern if one matches"] if learning else ["no known pattern: investigate"],
                  cites=[c["id"] for c in ctx], tokens=sum(est_tokens(c["text"]) for c in ctx))
        say("triage", f"context_search -> {_ctx_line(ctx)}")
        if learning:
            say("triage", paint(f"known pattern found: approved learning {learning['id'][:21]}", "human"))

        payload = {k: inc[k] for k in ("service", "opened_at", "alerts", "deploys", "logs", "metrics")}
        # 3. rule out noise (skipped when an approved learning already explains the page)
        if not learning:
            rb_ctx: list[dict] = []
            for a in inc["alerts"]:
                if a["severity"] != "page":
                    rb_ctx += [dict(c, alert=a["name"]) for c in self.search(f"{a['name']} triage: can it cause user-facing API 5xx", limit=4)
                               if c["kind"] == "runbook"][:3]
            for i, c in enumerate(rb_ctx, 1):
                c["ref"] = f"R{i}"
            res = self.think("rule_out", payload, rb_ctx)
            res["verdicts"] = [v for v in res.get("verdicts", []) if v.get("alert") != page["name"]]
            idmap = {c["ref"]: c["id"] for c in rb_ctx}
            cites = [idmap.get(x, x) for v in res["verdicts"] for x in v.get("cites", [])]
            text = "; ".join(f"{v['alert']}: {'related' if v['related'] else 'unrelated'} ({v['reason']})" for v in res["verdicts"])
            self.step("rule_out", input="non-paging alerts", output=text,
                      reasoning=f"{len(res['verdicts'])} non-paging alerts fired near the page. Check each against its runbook before chasing it.",
                      plan=["ignore alerts the runbooks rule out"], cites=cites, tokens=res["_tokens_in"])
            for v in res["verdicts"]:
                say("triage", f"rule out {v['alert']}: {'RELATED' if v['related'] else 'unrelated'} ({v['reason']})")

        # 4. diagnose
        res = self.think("diagnose", payload, ctx)
        idmap = {c["ref"]: c["id"] for c in ctx}
        cites = [idmap.get(x, x) for x in res.get("cites", [])]
        r.known_pattern = idmap.get(res.get("known_pattern") or "", None)
        known = {"known_pattern": r.known_pattern,
                 "known_pattern_text": self.seen.get(r.known_pattern, "")[:600]} if r.known_pattern else {}
        mem = self.remember(f"{inc['id']} hypothesis ({res['confidence']:.0%}): {res['hypothesis']}. "
                            f"Signals: {'; '.join(res['signals'])}", "hypothesis", confidence=res["confidence"], **known)
        self.step("diagnose", input="evidence + retrieved context",
                  output=f"{res['hypothesis']} (confidence {res['confidence']:.0%})",
                  reasoning="Signals: " + "; ".join(res["signals"]),
                  plan=["hand the hypothesis to remediation via shared memory"],
                  cites=cites + [f"memory:{mem}"], evidence=list(r.evidence.values()),
                  tokens=res["_tokens_in"], sim="diagnose_known" if r.known_pattern else "diagnose",
                  extra={"known_pattern": r.known_pattern, "confidence": res["confidence"]})
        say("triage", f"hypothesis: {res['hypothesis']} ({res['confidence']:.0%})")
        for s in res["signals"]:
            say("triage", paint(f"  - {s}", "dim"))
        return res


class Remediation(Agent):
    role = "remediation"

    def work(self) -> None:
        inc, r = self.run.incident, self.run
        # 1. recall: read triage's hypothesis from shared memory, plus runbooks/learnings
        hits = self.meko.call("memory_search", query=f"{inc['id']} hypothesis: {inc['title']} root cause",
                              filters=json.dumps({"incident": inc["id"], "kind": "hypothesis"}), limit=3,
                              **self._args()).get("results", [])
        if not hits:  # semantic search has a similarity floor; fall back to listing triage's memories
            rows = self.meko.call("memory_get_all", **dict(self._args(), agent_id="triage-agent")).get("memories", [])
            hits = [{"id": m["id"], "memory": m["data"], "metadata": {}} for m in rows
                    if m["data"].startswith(f"{inc['id']} hypothesis")]
        if not hits:
            raise RuntimeError("remediation found no hypothesis in shared memory")
        hyp = hits[0]
        cause = hyp["memory"].split(". Signals")[0][:200]
        ctx = self.search(f"How to mitigate: {cause}", limit=8)
        ctx = [c for c in ctx if c["id"] != f"memory:{hyp['id']}"]
        ctx.insert(0, {"kind": "memory", "id": f"memory:{hyp['id']}", "text": hyp["memory"], "ref": "H0"})
        hmeta = hyp.get("metadata") or {}
        lesson = hmeta.get("known_pattern")
        if lesson:  # triage matched an approved lesson: put it first, so the plan is built on it
            ctx = [c for c in ctx if c["id"] != lesson]
            ctx.insert(1, {"kind": "learning", "id": lesson, "text": hmeta.get("known_pattern_text", ""), "ref": "L0"})
        for c in ctx[:2]:
            self.seen[c["id"]] = c["text"]
        self.step("recall", input="memory_search incident=" + inc["id"] + " kind=hypothesis",
                  output=f"read triage hypothesis memory:{hyp['id'][:8]} + {_ctx_line(ctx[1:])}",
                  reasoning="Remediation starts from what triage wrote to shared memory, not from a copy passed in code.",
                  plan=["plan options", "ask on-call to approve", "execute", "verify"],
                  cites=[c["id"] for c in ctx], tokens=sum(est_tokens(c["text"]) for c in ctx))
        say("remediation", f"read triage's hypothesis from shared memory ({hyp['memory'][:70]}...)")

        # 2. plan
        payload = {"service": inc["service"], "hypothesis": hyp["memory"], "deploys": inc["deploys"]}
        res = self.think("plan", payload, ctx)
        idmap = {c["ref"]: c["id"] for c in ctx}
        chosen = next(o for o in res["options"] if o.get("chosen"))
        self.step("plan", input="hypothesis + runbooks + learnings",
                  output=f"chosen: {chosen['action']} ({chosen['command']})" + "".join(
                      f"; rejected: {o['action']} ({o['why']})" for o in res["options"] if not o.get("chosen")),
                  reasoning=" | ".join(f"{'*' if o.get('chosen') else 'x'} {o['action']}: {o['why']}" for o in res["options"]),
                  plan=[chosen["command"]], cites=[f"memory:{hyp['id']}"] + [idmap.get(x, x) for x in res.get("cites", []) if idmap.get(x, x) != f"memory:{hyp['id']}"],
                  tokens=res["_tokens_in"], sim="plan_known" if lesson and len(res["options"]) == 1 else "plan")
        for o in res["options"]:
            mark = "CHOSEN  " if o.get("chosen") else "rejected"
            say("remediation", f"{mark} {o['action']}: {o['why']}")

        if chosen["command"].startswith("page "):
            raise SystemExit(f"{inc['id']}: no safe automated fix; escalated to a human. The trail so far is in Meko.")

        # 3. approval: production change policy needs a human
        ok, who = r.approver(f"{chosen['command']}  (incident {inc['id']})")
        r.approved_by = who
        self.step("approval", input=f"request approval: {chosen['command']}",
                  output=f"{'APPROVED' if ok else 'REJECTED'} by {who}",
                  reasoning="Change policy: production changes during an incident need on-call approval.",
                  plan=["execute"] if ok else ["stop and page a human"], extra={"approved": ok, "approver": who})
        say("human", f"{'approved' if ok else 'REJECTED'} by {who}")
        if not ok:
            raise SystemExit("Remediation rejected; stopping. The trail so far is in Meko.")

        # 4. execute (simulated) and 5. verify
        self.step("execute", input=chosen["command"], output=f"{inc['service']} rolled back to {inc['deploys'][0]['previous']} (simulated)",
                  reasoning="Smallest reversible change.", plan=["verify for 10 minutes"])
        r.minutes_to_mitigate = r.minutes
        after = json.dumps(inc["after_fix"], indent=1).encode()
        art = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-metrics-after.json", after,
                                     "application/json", agent_id=self.agent_id, datapack_id=r.datapack_id)
        r.evidence["metrics-after.json"] = art["content_hash"]
        a = inc["after_fix"]
        healthy = a["origin_5xx_percent"] < 0.5 and a["pool_wait_p99_ms"] < 50
        self.step("verify", input="metrics after rollback",
                  output=f"5xx {a['origin_5xx_percent']}%, pool wait p99 {a['pool_wait_p99_ms']} ms -> {'mitigated' if healthy else 'NOT mitigated'}",
                  reasoning="Runbook verify rule: 5xx under 0.5% and pool wait p99 under 50 ms.",
                  plan=["hand off to postmortem"], evidence=[art["content_hash"]],
                  extra={"evidence_files": {"metrics-after.json": art["content_hash"]}})
        self.remember(f"{inc['id']} outcome: {chosen['action']} fixed it. 5xx {inc['metrics']['origin_5xx_percent']}% -> "
                      f"{a['origin_5xx_percent']}%. Approved by {who}.", "outcome")
        say("remediation", f"executed (simulated): {chosen['command']}")
        say("remediation", f"verified: 5xx {inc['metrics']['origin_5xx_percent']}% -> {a['origin_5xx_percent']}%, pool wait p99 {inc['metrics']['pool_wait_p99_ms']} -> {a['pool_wait_p99_ms']} ms")


class Postmortem(Agent):
    role = "postmortem"

    def work(self) -> str:
        inc, r = self.run.incident, self.run
        mems = self.meko.call("memory_search", query=f"{inc['id']} hypothesis outcome", filters=json.dumps(
            {"incident": inc["id"]}), limit=10, **self._args()).get("results", [])
        if not mems:  # similarity floor: fall back to listing the newest memories
            rows = self.meko.call("memory_get_all", **self._args()).get("memories", [])
            mems = [{"id": m["id"], "memory": m["data"], "metadata": {
                "kind": m["data"].split(" ", 2)[1] if m["data"].startswith(inc["id"]) else "", "agent": m["agent_id"]}}
                for m in rows if m["data"].startswith(inc["id"] + " ")]
        by_kind = {(m.get("metadata") or {}).get("kind"): m for m in mems}
        hyp = by_kind.get("hypothesis", {}).get("memory", "")
        self.step("recall", input=f"memory_search incident={inc['id']}",
                  output=f"read {len(mems)} shared memories from " + ", ".join(sorted({(m.get('metadata') or {}).get('agent', '?') for m in mems})),
                  reasoning="The postmortem is written from what the agents recorded, not from anyone's recollection.",
                  plan=["write postmortem", "propose learnings for human review"],
                  cites=[f"memory:{m['id']}" for m in mems], tokens=sum(est_tokens(m["memory"]) for m in mems))
        payload = {"id": inc["id"], "title": inc["title"], "service": inc["service"],
                   "deploy": inc["deploys"][0]["version"], "hypothesis": hyp.split(": ", 1)[-1].split(". Signals")[0]}
        res = self.think("postmortem", payload, [{"ref": f"M{i}", "kind": "memory", "text": m["memory"]} for i, m in enumerate(mems)])
        rows = r.ws.ledger.execute("SELECT seq, agent, step, summary, meko_message_id FROM decisions WHERE incident_id = ? ORDER BY seq", (inc["id"],))
        doc = [f"# Postmortem {inc['id']}: {inc['title']}", "", f"**Summary.** {res['summary']}", "",
               f"**Root cause.** {res['root_cause']}", "", f"**Approved by.** {r.approved_by}", "",
               "## Evidence (sha256, stored as Meko artifacts)", ""]
        doc += [f"- {k}: `{v}`" for k, v in r.evidence.items()]
        doc += ["", "## Decision log", "", "| # | agent | step | decision | Meko message |", "|---|---|---|---|---|"]
        doc += [f"| {s} | {a} | {st} | {su[:90]} | `{mid}` |" for s, a, st, su, mid in rows]
        doc += ["", "## Proposed learnings (pending human review)", ""] + [f"- {l}" for l in res["learnings"]]
        body = "\n".join(doc) + "\n"
        art = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-postmortem.md", body.encode(), "text/markdown",
                                     agent_id=self.agent_id, datapack_id=r.datapack_id)
        self.step("write", input="shared memories + decision log", output=f"postmortem artifact {art['content_hash'][:12]}",
                  reasoning="Blameless postmortem with every claim linked to a Meko message or evidence hash.",
                  plan=["propose learnings"], evidence=[art["content_hash"]], tokens=res["_tokens_in"], sim="recall")
        if r.known_pattern:
            # The pattern is already team knowledge: record a confirmation, do not propose a duplicate.
            ids = [self.remember(f"{inc['id']} confirms approved learning {r.known_pattern}: same failure pattern "
                                 f"on {inc['service']}, same fix worked.", "confirmation", learning=r.known_pattern)]
            self.step("confirm_learning", input="known pattern " + r.known_pattern,
                      output=f"{inc['id']} recorded as a confirmation of {r.known_pattern}; no duplicate learning proposed",
                      reasoning="An approved learning already covers this incident. Adding evidence beats adding a near-duplicate.",
                      plan=["done"], cites=[r.known_pattern, f"memory:{ids[0]}"], sim="recall")
            (r.ws.home / f"{inc['id']}-postmortem.md").write_text(body)
            say("postmortem", f"postmortem stored as artifact sha256 {art['content_hash'][:12]}")
            say("postmortem", f"no new learning: {inc['id']} confirms {r.known_pattern[:21]} (evidence added, no duplicate)")
            return art["content_hash"]
        ids = [self.remember(l, "learning", status="proposed") for l in res["learnings"]]
        self.step("propose_learnings", input="postmortem", output=f"proposed {len(ids)} learnings: " + ", ".join(i[:8] for i in ids),
                  reasoning="Agents propose, humans approve. Only approved learnings become shared team knowledge.",
                  plan=["wait for human review"], cites=[f"memory:{i}" for i in ids], sim="recall")
        (r.ws.home / f"{inc['id']}-postmortem.md").write_text(body)
        say("postmortem", f"postmortem stored as artifact sha256 {art['content_hash'][:12]} (copy in {r.ws.home}/{inc['id']}-postmortem.md)")
        for l in res["learnings"]:
            say("postmortem", f"proposed learning: {l[:110]}...")
        return art["content_hash"]


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def restore_from_trace(ws: Workspace, run: RunState) -> set[str]:
    """Resume: rebuild the run state from the incident's Meko trace, not from local state."""
    from .replay import load_trail

    turns = load_trail(ws, run.incident["id"])
    if not turns:
        raise SystemExit(f"Nothing to resume: no trace for {run.incident['id']} in Meko.")
    done = set()
    for t in turns:
        md = t.get("metadata") or {}
        role, step = md.get("agent"), md.get("step")
        done.add(f"{role}:{step}")
        run.seq = max(run.seq, int(md.get("seq") or 0))
        if role == "human":
            continue
        run.steps += 1
        run.tokens += int(md.get("think_tokens") or 0)
        run.baseline += int(md.get("baseline_tokens") or 0)
        run.chain = md.get("turn_hash") or run.chain
        run.minutes = max(run.minutes, int(md.get("sim_minute") or 0))
        run.evidence.update(md.get("evidence_files") or {})
        if step == "diagnose":
            run.known_pattern = md.get("known_pattern")
        if step == "approval" and md.get("approved"):
            run.approved_by = md.get("approver")
        if step == "execute":
            run.minutes_to_mitigate = run.minutes
        if step in ("propose_learnings", "confirm_learning"):
            done.add("postmortem:done")
    say("meko", f"resuming {run.incident['id']} from its Meko trace: {len(turns)} turns, last #{run.seq} "
                f"{(turns[-1].get('metadata') or {}).get('agent')}:{(turns[-1].get('metadata') or {}).get('step')}")
    return done


def run_incident(ws: Workspace, incident_id: str, reasoner: RuleReasoner,
                 approver: Callable[[str], tuple[bool, str]], resume: bool = False) -> RunState:
    if ws.ledger.has_incident(incident_id):
        raise SystemExit(f"{incident_id} already ran. `python -m incident_trail reset` starts over.")
    inc = load_incident(incident_id)
    run = RunState(incident=inc, datapack_id=ws.datapack_id, reasoner=reasoner, approver=approver, ws=ws)
    done: set[str] = set()
    if resume:
        done = restore_from_trace(ws, run)
    else:
        say("meko", f"{inc['id']} opened: {inc['title']} (reasoner: {reasoner.name})")
    for cls, final in ((Triage, "diagnose"), (Remediation, "verify"), (Postmortem, "done")):
        if f"{cls.role}:{final}" in done:
            say(cls.role, paint(f"already finished in the trace, skipping", "dim"))
            continue
        cls(ws, run).work()
    ws.ledger.add_incident({
        "incident_id": inc["id"], "service": inc["service"], "title": inc["title"], "datapack_id": run.datapack_id,
        "reasoner": reasoner.name, "known_pattern": run.known_pattern, "agent_steps": run.steps,
        "context_tokens": run.tokens, "baseline_tokens": run.baseline,
        "minutes_to_mitigate": run.minutes_to_mitigate, "approved_by": run.approved_by, "status": "mitigated"})
    return run


def review_learnings(ws: Workspace, incident_id: str, approve: bool, reviewer: str) -> list[str]:
    """The human gate: proposed lessons become team knowledge only through this step."""
    from .replay import load_trail

    meko, dp = ws.meko, ws.datapack_id
    conv = meko.call("conversation_create", agent_id="oncall-human", datapack_id=dp, title=f"{incident_id} learning review",
                     session_id=f"{incident_id}:review", metadata=json.dumps({"incident": incident_id, "agent": "human"}))["id"]
    hits = meko.call("memory_search", agent_id="oncall-human", datapack_id=dp, conversation_id=conv,
                     query="learning pattern fix guardrail connection pool deploy", limit=10,
                     filters=json.dumps({"incident": incident_id, "kind": "learning"})).get("results", [])
    if not hits:  # similarity floor: list the postmortem agent's memories for this incident instead
        pm = meko.call("conversation_create", agent_id="postmortem-agent", datapack_id=dp,
                       session_id=f"{incident_id}:postmortem", title=f"{incident_id} postmortem")["id"]
        rows = meko.call("memory_get_all", agent_id="postmortem-agent", datapack_id=dp, conversation_id=pm,
                         run_id=pm).get("memories", [])
        hits = [{"id": m["id"], "memory": m["data"]} for m in rows if not m["data"].startswith(incident_id + " ")]
    for h in hits:
        say("human", f"learning {h['id'][:8]}: {h['memory'][:120]}...")
    if not hits or not approve:
        return []
    ids = [h["id"] for h in hits]
    rep = meko.call("memory_promote", agent_id="oncall-human", datapack_id=dp, conversation_id=conv, memory_ids=json.dumps(ids))
    promoted = rep.get("inserted_ids", [])
    trail = load_trail(ws, incident_id)
    seq = max([(t.get("metadata") or {}).get("seq", 0) for t in trail] + [0]) + 1
    prev = next(((t.get("metadata") or {}).get("turn_hash", "") for t in reversed(trail)), "")
    inp, out = f"review {len(ids)} proposed learnings from {incident_id}", f"approved and promoted {len(promoted)} to collective memory"
    why = "Reviewed against the postmortem and its evidence. Approved lessons are shared with every agent."
    meta = {"incident": incident_id, "agent": "human", "step": "approve_learnings",
            "seq": seq, "reviewer": reviewer, "promoted": promoted,
            "cites": [f"learning:{i}" for i in promoted],
            "cited": [{"id": f"learning:{h['id']}", "text": h["memory"][:280]} for h in hits], "prev_hash": prev}
    meta["turn_hash"] = turn_hash(prev, inp, out, why, meta)
    msg = meko.call("conversation_add_message", agent_id="oncall-human", datapack_id=dp, conversation_id=conv,
                    input=inp, output=out, reasoning=why, plan=json.dumps(["share with every agent"]),
                    metadata=json.dumps(meta))
    ws.ledger.add_decision({"incident_id": incident_id, "seq": seq, "agent": "human", "step": "approve_learnings",
                            "summary": f"{out} (reviewer: {reviewer})", "meko_conversation_id": conv,
                            "meko_message_id": msg["message_id"], "cites": json.dumps(promoted), "evidence": "[]",
                            "tokens_sent": 0})
    say("human", f"{reviewer} approved {len(promoted)} learnings -> memory_promote -> shared team knowledge")
    return promoted
