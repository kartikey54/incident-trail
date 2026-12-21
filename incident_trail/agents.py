"""Three SRE agents that share one Meko datapack.

triage      -> stores evidence as artifacts, searches runbooks and approved
               lessons, checks each lesson against the evidence (and says why it
               fits or not), rules out noise, writes a hypothesis to shared memory
remediation -> reads the hypothesis from shared memory, plans a fix, asks a human,
               runs it (simulated), verifies it
postmortem  -> rebuilds the story from shared memory, writes the postmortem
               artifact and proposes lessons for a human to approve

Every step is one Meko conversation turn carrying input, output, reasoning,
plan and metadata (citations with their text, evidence hashes, tokens). That
is the decision log.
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
from .meko import Meko, MekoError
from .reasoner import SIGNAL_TEXT, RuleReasoner, detect_signals, est_tokens, metrics_of, signature_of

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATAPACK_NAME = os.environ.get("INCIDENT_TRAIL_DATAPACK", "incident-trail")
# the demo's six weeks of incidents: 4 repeats, 3 look-alikes or new causes, 1 first-ever
SEQUENCE = ["INC-101", "INC-102", "INC-103", "INC-104", "INC-105", "INC-106", "INC-107", "INC-108"]
EVIDENCE_KEYS = ("service", "opened_at", "alerts", "deploys", "config_changes", "logs", "metrics", "metrics_text",
                 "db_activity")  # what the agents may see; an incident's "truth" label is for scoring only
INDEX_TIMEOUT_S = 60

# Illustrative minutes an on-call human might spend on each kind of step. They are a fixed table, so the
# "minutes" column is an accounting of which steps ran, not a measurement; it is labelled that way everywhere.
SIM_MINUTES = {"observe": 3, "signals": 1, "recall": 1, "match_lessons": 1, "rule_out": 9, "diagnose": 7,
               "diagnose_known": 1, "plan": 6, "plan_known": 1, "approval": 2, "execute": 3, "verify": 10,
               "escalate": 2, "track_record": 0}

COLORS = {"triage": "36", "remediation": "33", "postmortem": "35", "human": "32", "meko": "34", "dim": "2",
          "auditor": "34", "bad": "31"}


def paint(text: str, who: str) -> str:
    if os.environ.get("NO_COLOR") or not (sys.stdout.isatty() or os.environ.get("FORCE_COLOR")):
        return text
    return f"\033[{COLORS.get(who, '0')}m{text}\033[0m"


def say(who: str, text: str) -> None:
    print(f"{paint(f'[{who:>11}]', who)} {text}", flush=True)


def incident_dirs() -> list[Path]:
    """Bundled incidents, the held-out set, the disk-full family, public postmortem replays, then your own folders
    (INCIDENT_TRAIL_INCIDENTS, ':'-separated)."""
    extra = [Path(d).expanduser() for d in os.environ.get("INCIDENT_TRAIL_INCIDENTS", "").split(os.pathsep) if d]
    return [DATA / "incidents", DATA / "held-out", DATA / "beyond-pools", DATA / "public-postmortems", *extra]


def load_incident(incident_id: str) -> dict:
    for d in incident_dirs():
        f = d / f"{incident_id}.json"
        if f.is_file():
            return json.loads(f.read_text())
    raise SystemExit(f"No {incident_id}.json in " + ", ".join(str(d) for d in incident_dirs()))


class SetupError(RuntimeError):
    """A problem with the environment, reported as one plain sentence."""


EXTRACTION_RULES = ("These conversations are SRE agent decision traces. Extract only reusable incident lessons: a "
                    "symptom pattern, its root cause and the fix that worked, or a guardrail that would prevent it. "
                    "Name the service and the incident id exactly as the trace does. Skip routine steps.")


# --------------------------------------------------------------------------- #
# Workspace: the datapack and the local state file
# --------------------------------------------------------------------------- #
class Workspace:
    """One datapack plus its ledger rows. `arm` lets the A/B benchmark keep two side by side."""

    def __init__(self, meko: Meko | None = None, home: Path | None = None, arm: str = "main"):
        self.meko = meko or Meko()
        self.arm = arm
        self.home = home or Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail"))
        self.home.mkdir(exist_ok=True)
        self.state_file = self.home / ("state.json" if arm == "main" else f"state-{arm}.json")
        self.ledger = Ledger(home=self.home, arm=arm)
        self._tools: dict | None = None
        self.fallbacks: list[str] = []

    @property
    def datapack_name(self) -> str:
        return DATAPACK_NAME if self.arm == "main" else f"{DATAPACK_NAME}-{self.arm}"

    @property
    def datapack_id(self) -> str:
        if self.state_file.exists():
            return json.loads(self.state_file.read_text())["datapack_id"]
        for dp in self.meko.call("datapack_list", query=self.datapack_name, conversation_id=self.boot_conversation()):
            if dp.get("datapack_name") == self.datapack_name:  # no local state needed: find it in Meko
                return dp["datapack_id"]
        raise SystemExit("No datapack yet. Run `python3 -m incident_trail seed` first.")

    def boot_conversation(self) -> str:
        return "0" * 31 + "1"  # a fixed id for datapack-level calls that Meko wants one for

    # -- sharing across teams: datapacks filed in the same Meko project read each other's approved lessons --
    def find_project(self, name: str) -> dict | None:
        rep = self.meko.call("project_list", conversation_id=self.boot_conversation())
        return next((p for p in (rep.get("owned") or []) + (rep.get("shared") or [])
                     if p.get("project_name", p.get("name")) == name), None)

    def join_project(self, name: str, folder: str = "sre-teams") -> str:
        """File this team's datapack in a Meko project. Every datapack in the project's folder shares its
        approved lessons with the others (read through knowledgebase_search on the sibling datapack)."""
        boot = self.boot_conversation()
        proj = self.find_project(name)
        if proj is None:
            proj = self.meko.call("project_create", conversation_id=boot, project_name=name, folders=[folder],
                                  description="IncidentTrail: SRE teams that share approved incident lessons")
        pid = proj.get("project_id", proj.get("id"))
        desc = self.meko.call("project_describe", conversation_id=boot, project_id=pid)
        fid = next(f.get("folder_id", f.get("id")) for f in desc.get("folders", [])
                   if f.get("folder_name", f.get("name")) == folder)
        self.meko.call("project_add_datapack", conversation_id=boot, datapack_id=self.datapack_id, folder_id=fid)
        self._shared = None
        return pid

    @property
    def shared_datapacks(self) -> list[tuple[str, str]]:
        """(name, id) of the other datapacks filed in the same Meko project as this one."""
        if getattr(self, "_shared", None) is not None:
            return self._shared
        self._shared = []
        boot = self.boot_conversation()
        where = self.meko.call("datapack_describe", conversation_id=boot, datapack_id=self.datapack_id)
        proj = where.get("project") or {}
        pid = proj.get("project_id", proj.get("id")) if isinstance(proj, dict) else None
        if not pid and isinstance(proj, str):
            found = self.find_project(proj)
            pid = found and found.get("project_id", found.get("id"))
        if pid:
            desc = self.meko.call("project_describe", conversation_id=boot, project_id=pid)
            for d in desc.get("datapacks", []):
                did = d.get("datapack_id")
                if did and did != self.datapack_id:
                    self._shared.append((d.get("datapack_name", did[:8]).replace(f"{DATAPACK_NAME}-", ""), did))
        return self._shared

    def tool_schema(self, name: str) -> dict | None:
        if self._tools is None:
            self._tools = {t["name"]: t for t in self.meko._post("tools/list", {}).get("tools", [])}
        return self._tools.get(name)

    def note_fallback(self, text: str) -> None:
        self.fallbacks.append(text)
        say("meko", paint(f"fallback: {text}", "dim"))

    def reset(self) -> None:
        for dp in self.meko.call("datapack_list", query=self.datapack_name, conversation_id=self.boot_conversation()):
            if dp.get("datapack_name") == self.datapack_name:
                self.meko.call("datapack_delete", datapack_id=dp["datapack_id"], conversation_id=self.boot_conversation())
                say("meko", f"deleted datapack {self.datapack_name} ({dp['datapack_id']})")
        self.state_file.unlink(missing_ok=True)
        self.ledger.reset()

    def seed(self) -> str:
        boot = self.boot_conversation()
        dp = self.meko.call("datapack_create", name=self.datapack_name, conversation_id=boot)
        self.state_file.write_text(json.dumps({"datapack_id": dp["datapack_id"]}))
        self.meko.call("datapack_update", datapack_id=dp["datapack_id"], conversation_id=boot,
                       description="IncidentTrail: shared SRE context (runbooks, evidence, decisions, learnings)")
        say("meko", f"created datapack {self.datapack_name} ({dp['datapack_id']})")
        self.set_extraction_rules()
        keys = []
        for rb in sorted((DATA / "runbooks").glob("*.md")):
            rep = self.meko.call("knowledgebase_upload_file", datapack_id=dp["datapack_id"], conversation_id=boot,
                                 agent_id="seed", path=str(rb))
            keys.append((rb.name, rep["document_key"]))
        deadline = time.monotonic() + INDEX_TIMEOUT_S
        pending = dict(keys)
        while pending:
            for name, key in list(pending.items()):
                st = self.meko.call("knowledgebase_document_status", datapack_id=dp["datapack_id"],
                                    conversation_id=boot, document_key=key)
                status = str((st.get("document") or {}).get("status") or st.get("state", "")).upper()
                if status in ("COMPLETED", "INDEXED", "READY", "DONE"):
                    say("meko", f"knowledge base <- {name} (indexed)")
                    del pending[name]
                elif status == "FAILED":
                    raise SetupError(f"Meko could not index {name}: {st}")
            if pending and time.monotonic() > deadline:
                raise SetupError(f"Meko did not finish indexing {len(pending)} runbooks in {INDEX_TIMEOUT_S} s. "
                                 "Its context engine is probably not running: run `meko status`, and start Meko "
                                 "with `meko start`.")
            if pending:
                time.sleep(0.3)
        return dp["datapack_id"]

    def set_extraction_rules(self) -> None:
        """Tell Meko's own memory extractor what a lesson looks like in this datapack (used when it is turned on
        with `meko memory-extractor use claude`). Best effort: Meko Cloud or an older CLI may not have it."""
        import shutil
        import subprocess
        exe = shutil.which("meko") or os.path.expanduser("~/.local/bin/meko")
        try:
            subprocess.run([exe, "memory-extractor", "datapack", self.datapack_name, "--instructions", EXTRACTION_RULES],
                           check=True, capture_output=True, timeout=20)
        except Exception:  # noqa: BLE001
            pass

    def sync_ledger_to_kb(self) -> None:
        """Blend the SQL ledger into Meko: a SQL-derived summary becomes a knowledge-base document, so
        context_search can answer "how often, how fast" questions next to the decisions themselves."""
        from .ledger import ledger_markdown
        body = ledger_markdown(self.ledger)
        boot = self.boot_conversation()
        # the previous summary is replaced, not kept beside the new one (hits carry the document_id to delete)
        hits = self.meko.call("knowledgebase_search", datapack_id=self.datapack_id, conversation_id=boot, agent_id="ledger",
                              query="Incident ledger: incidents per diagnosed cause", limit=20).get("results") or []
        for doc in {h["document_id"] for h in hits if h["chunk_text"].startswith("Document: incident-ledger")}:
            try:
                self.meko.call("knowledgebase_delete_document", datapack_id=self.datapack_id, conversation_id=boot,
                               document_id=doc)
            except MekoError:
                pass  # still indexing: the next sync removes it
        path = self.home / "incident-ledger.md"
        path.write_text(body)
        self.meko.call("knowledgebase_upload_file", datapack_id=self.datapack_id, conversation_id=boot,
                       agent_id="ledger", path=str(path.resolve()))

    def track_usage(self, agent: "Agent", task: str, usage: dict) -> None:
        """Report model token usage to Meko when the server offers track_token_usage."""
        schema = self.tool_schema("track_token_usage")
        if not schema:
            return
        props = (schema.get("inputSchema") or {}).get("properties") or {}
        args = {"agent_id": agent.agent_id, "datapack_id": agent.run.datapack_id,
                "conversation_id": agent.conversation_id, "input_tokens": usage["tokens_in"],
                "output_tokens": usage["tokens_out"], "model": agent.run.reasoner.model, "operation": task}
        try:
            self.meko.call("track_token_usage", **{k: v for k, v in args.items() if k in props})
        except MekoError as exc:
            say("meko", paint(f"track_token_usage failed: {str(exc)[:120]}", "dim"))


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
    tokens: int = 0  # model input tokens (measured by the API in Claude mode, prompt size / 4 for rules)
    tokens_out: int = 0
    model_calls: int = 0
    fallbacks: int = 0
    measured: bool = False
    minutes: int = 0
    minutes_to_mitigate: int = 0
    approved_by: str | None = None
    known_pattern: str | None = None
    lessons_rejected: int = 0
    lesson_checks: list = field(default_factory=list)
    signals: list = field(default_factory=list)
    lesson_texts: dict = field(default_factory=dict)
    lesson_home: dict = field(default_factory=dict)  # lesson id -> (team, datapack id) for lessons shared by another team
    cause_type: str | None = None
    status: str = "mitigated"
    started: float = field(default_factory=time.monotonic)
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
        self._usage: dict = {}

    def _args(self) -> dict:
        return {"agent_id": self.agent_id, "datapack_id": self.run.datapack_id, "conversation_id": self.conversation_id}

    def search(self, query: str, limit: int = 6) -> list[dict]:
        """context_search across knowledge, every agent's memory and past conversations."""
        rep = self.meko.call("context_search", query=query, limit=limit, **self._args())
        res = rep.get("results", {})
        out: list[dict] = []
        out += [_kb_item(kb) for kb in res.get("knowledge_base") or []]
        for m in res.get("memory") or []:
            src = (m.get("metadata") or {}).get("meko_agent_id", m.get("agent_id"))
            out.append({"kind": "memory", "id": f"memory:{m['id']}", "text": f"({src}) {m['memory']}"})
        for c in ((res.get("conversation") or {}).get("hits") or [])[:3]:
            out.append({"kind": "conversation", "id": f"msg:{c['message_id']}", "text": c["content"][:400]})
        have = {c["id"] for c in out}
        # context_search can rank a freshly promoted lesson below its cut; a knowledgebase_search pass on this
        # team's own datapack adds any approved lesson it left out (INC-112 missed its disk lesson without this)
        rep = self.meko.call("knowledgebase_search", query=query, limit=4, **self._args())
        for kb in rep.get("results") or []:
            item = _kb_item(kb)
            if item["kind"] == "learning" and item["id"] not in have:
                have.add(item["id"])
                out.append(item)
        for name, did in self.ws.shared_datapacks:  # other teams in the same Meko project
            rep = self.meko.call("knowledgebase_search", query=query, limit=4, agent_id=self.agent_id,
                                 datapack_id=did, conversation_id=self.conversation_id)
            for kb in rep.get("results") or []:
                item = _kb_item(kb)
                if item["kind"] == "learning" and item["id"] not in have:
                    have.add(item["id"])
                    item.update(shared_from=name, home=did, text=f"(approved by {name}) {item['text']}")
                    out.append(item)
        for i, c in enumerate(out, 1):
            c["ref"] = f"{c['kind'][0].upper()}{i}"
            self.seen[c["id"]] = c["text"]
        return out

    def kb_search(self, query: str, limit: int = 4) -> list[dict]:
        """knowledgebase_search: runbooks only (no memories, no conversations), for runbook lookups."""
        rep = self.meko.call("knowledgebase_search", query=query, limit=limit, **self._args())
        out = [c for c in map(_kb_item, rep.get("results") or []) if c["kind"] == "runbook"]
        for c in out:
            self.seen[c["id"]] = c["text"]
        return out

    def _home_args(self, lesson_id: str) -> dict:
        """A shared lesson's track record lives with the team that approved it, so every team's checks add up."""
        home = self.run.lesson_home.get(lesson_id)
        return dict(self._args(), datapack_id=home[1]) if home else self._args()

    def track_record(self, lesson_id: str) -> dict | None:
        """The living memory that records where an approved lesson held and where it did not."""
        hits = self.meko.call("memory_search", query=f"track record of {lesson_id}", limit=3,
                              filters=json.dumps({"kind": "track_record", "lesson": lesson_id}), **self._home_args(lesson_id))
        return next(iter(hits.get("results") or []), None)

    def memories(self, query: str, filters: dict, agent: str | None = None) -> tuple[list[dict], str | None]:
        """memory_search with metadata filters. If nothing clears Meko's similarity floor, list the
        memories and filter on the same metadata instead, and say so in the trace."""
        hits = self.meko.call("memory_search", query=query, filters=json.dumps(filters), limit=10,
                              **self._args()).get("results", [])
        if hits:
            return hits, None
        rows = self.meko.call("memory_get_all", **self._args()).get("memories", [])
        out = []
        for m in rows:  # memory_get_all leaves metadata out, so read each one back
            md = self.meko.call("memory_get_by_id", memory_id=m["id"], **self._args()).get("metadata") or {}
            if all(md.get(k) == v for k, v in filters.items()) and (agent is None or m.get("agent_id") == agent):
                out.append({"id": m["id"], "memory": m.get("data") or m.get("memory", ""), "metadata": md})
        note = f"memory_search found nothing above the similarity floor for {filters}; listed memories instead"
        self.ws.note_fallback(note)
        return out, note

    def remember(self, text: str, kind: str, **meta) -> str:
        md = {"incident": self.run.incident["id"], "kind": kind, "agent": self.role, **meta}
        rep = self.meko.call("memory_add", text=text, metadata=json.dumps(md), **self._args())
        mid = rep["results"][0]["id"]
        self.seen[f"memory:{mid}"] = text
        return mid

    def think(self, task: str, payload: dict, context: list[dict]) -> dict:
        result, usage = self.run.reasoner.run(task, payload, context)
        r = self.run
        r.tokens += usage["tokens_in"]
        r.tokens_out += usage["tokens_out"]
        r.model_calls += 1
        r.measured = r.measured or usage["measured"]
        if result.get("fallback"):
            r.fallbacks += 1
            self.ws.note_fallback(f"{task}: {result['fallback']}")
        self.ws.track_usage(self, task, usage)
        self._usage = usage
        return result

    def step(self, name: str, *, input: str, output: str, reasoning: str, plan: list[str],
             cites: list[str] = (), evidence: list[str] = (), tokens: int = 0, sim: str | None = None,
             extra: dict | None = None) -> str:
        r = self.run
        r.seq += 1
        r.steps += 1
        r.minutes += SIM_MINUTES[sim or name]
        u = self._usage
        meta = {"incident": r.incident["id"], "agent": self.role, "step": name, "seq": r.seq,
                "cites": list(cites), "evidence": list(evidence), "tokens_sent": tokens,
                "sim_minute": r.minutes, "reasoner": r.reasoner.name, "model": r.reasoner.model,
                "elapsed_ms": int((time.monotonic() - self._t) * 1000),
                "model_tokens_in": u.get("tokens_in", 0), "model_tokens_out": u.get("tokens_out", 0),
                "tokens_measured": bool(u.get("measured")),
                "cited": [{"id": c, "text": self.seen.get(c, "")[:280]} for c in cites], **(extra or {})}
        meta["prev_hash"] = r.chain
        meta["turn_hash"] = r.chain = turn_hash(r.chain, input, output, reasoning, meta, plan)
        self._usage = {}
        rep = self.meko.call("conversation_add_message", input=input, output=output, reasoning=reasoning,
                             plan=json.dumps(plan), metadata=json.dumps(meta), **self._args())
        self.ws.ledger.add_decision({
            "incident_id": r.incident["id"], "seq": r.seq, "agent": self.role, "step": name,
            "summary": output[:500], "meko_conversation_id": self.conversation_id,
            "meko_message_id": rep["message_id"], "cites": json.dumps(list(cites)),
            "evidence": json.dumps(list(evidence)), "tokens_sent": tokens,
            "model_tokens_in": meta["model_tokens_in"]})
        self._t = time.monotonic()
        return rep["message_id"]


# Every metadata field that a reader could rely on is inside the hash.
HASHED_META = ("incident", "agent", "step", "seq", "cites", "cited", "evidence", "evidence_files", "approved",
               "approver", "reviewer", "promoted", "rejected", "known_pattern", "known_pattern_text", "lesson_checks",
               "confidence", "cause_type", "tokens_sent", "model_tokens_in", "model_tokens_out", "reasoner", "model",
               "fallback", "signals", "detector_signals")


def turn_hash(prev: str, input: str, output: str, reasoning: str, meta: dict | None = None,
              plan: list | None = None) -> str:
    """Hash of a turn's content, its plan, the decision-relevant metadata and the previous turn's hash."""
    core = json.dumps({k: (meta or {}).get(k) for k in HASHED_META}, sort_keys=True)
    return hashlib.sha256("\x1f".join([prev, input, output, reasoning, json.dumps(list(plan or [])), core])
                          .encode()).hexdigest()


def _kb_item(kb: dict) -> dict:
    """A knowledge-base hit: a promoted lesson, the SQL ledger summary, or a runbook."""
    meta = kb.get("metadata_filters") or {}
    if meta.get("source") == "memory":
        return {"kind": "learning", "id": f"learning:{meta.get('memory_id', kb['id'])}", "text": kb["chunk_text"]}
    if kb["chunk_text"].startswith("Document: incident-ledger"):
        return {"kind": "ledger", "id": f"kb:{kb['id']}", "text": kb["chunk_text"]}
    return {"kind": "runbook", "id": f"kb:{kb['id']}", "text": kb["chunk_text"]}


def _wait_until_searchable(meko, dp: str, conv: str, ids: list, texts: list[str], timeout: float = 30.0) -> bool:
    """memory_promote returns before the knowledge base has indexed the lesson. Wait (bounded) until each
    promoted lesson comes back from knowledgebase_search, so the next incident can reuse it."""
    want = {str(i) for i in ids}
    end = time.monotonic() + timeout
    while want and time.monotonic() < end:
        for text in texts:
            rep = meko.call("knowledgebase_search", query=text[:300], limit=8, agent_id="oncall-human",
                            datapack_id=dp, conversation_id=conv)
            for kb in rep.get("results") or []:
                meta = kb.get("metadata_filters") or {}
                if meta.get("source") == "memory":
                    want.discard(str(meta.get("memory_id", kb.get("id"))))
        if want:
            time.sleep(1)
    return not want


def _ctx_line(ctx: list[dict]) -> str:
    kinds: dict[str, int] = {}
    for c in ctx:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    return ", ".join(f"{v} {k}" for k, v in kinds.items()) or "nothing"


def _covers(chunk: str, alert: str) -> bool:
    """Does a runbook chunk belong to this alert? It names the alert, or its document title shares a word with it."""
    if alert in chunk:
        return True
    title = chunk.split("Section:")[0].replace("Document:", "").strip().lower()
    words = {w for w in alert.lower().split("_") if len(w) > 3}
    return any(w in title.split("-") for w in words)


def deref(text: str, idmap: dict) -> str:
    """Model replies cite context as [L2] or L2; swap those prompt-local refs for the Meko ids an auditor can look up."""
    import re

    def sub(m):
        ref = m.group(1) or m.group(2)
        if ref not in idmap:
            return m.group(0)
        return f" ({_short(idmap[ref])})" if m.group(1) else _short(idmap[ref])
    out = re.sub(r"\s*\[([A-Z]\d{1,2})\]|\b([A-Z]\d{1,2})\b", sub, text)
    return re.sub(r"\) \(", ", ", out)


def _short(ref: str) -> str:
    kind, _, rest = ref.partition(":")
    return f"{kind}:{rest[:8]}"


class Triage(Agent):
    role = "triage"

    def work(self) -> dict:
        inc, r = self.run.incident, self.run
        # 1. observe: store raw evidence as content-addressed artifacts
        files = {
            "alerts.json": json.dumps(inc["alerts"], indent=1),
            "app.log": "\n".join(inc["logs"]) + "\n",
            "deploys.json": json.dumps(inc["deploys"], indent=1),
        }
        if inc.get("config_changes"):
            files["config-audit.json"] = json.dumps(inc["config_changes"], indent=1)
        if inc.get("metrics"):
            files["metrics.json"] = json.dumps(inc["metrics"], indent=1)
        if inc.get("metrics_text"):
            files["metrics.prom"] = inc["metrics_text"]
        if inc.get("db_activity"):
            files["pg_stat_activity.txt"] = inc["db_activity"]
        for fname, body in files.items():
            rep = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-{fname}", body.encode(),
                                         "application/json" if fname.endswith(".json") else "text/plain",
                                         agent_id=self.agent_id, datapack_id=r.datapack_id)
            r.evidence[fname] = rep["content_hash"]
        self.step("observe", input=f"page: {inc['title']}",
                  output=f"stored {len(files)} evidence artifacts: " + ", ".join(f"{k}={v[:10]}" for k, v in r.evidence.items()),
                  reasoning="Keep the raw evidence before any model call, so every later decision can be checked against it.",
                  plan=["store evidence", "search runbooks and approved lessons", "check lessons against evidence", "diagnose"],
                  evidence=list(r.evidence.values()), extra={"evidence_files": dict(r.evidence)})
        say("triage", f"stored {len(files)} evidence artifacts in Meko (sha256 {', '.join(v[:8] for v in r.evidence.values())})")

        # 2. recall: one context_search over runbooks, approved lessons, memory, conversations
        page = next(a for a in inc["alerts"] if a["severity"] == "page")
        first_error = next((ln for ln in inc["logs"] if " ERROR " in ln), inc["logs"][0]).split(" ", 3)[-1]
        evidence = {k: inc[k] for k in EVIDENCE_KEYS if k in inc}
        # 2a. signals: in Claude mode the model reads the raw evidence; the code detector is the cross-check
        det = detect_signals(evidence)
        res = self.think("extract_signals", evidence, [])
        model_sig = res.get("signals") or det["signals"]
        only_model = sorted(set(model_sig) - set(det["signals"]))
        only_det = sorted(set(det["signals"]) - set(model_sig))
        agree = "the code detector agrees" if not (only_model or only_det) else (
            "the code detector differs" + (f": only the model saw {', '.join(only_model)}" if only_model else "")
            + (f"; only the detector saw {', '.join(only_det)}" if only_det else ""))
        self.step("signals", input="raw evidence: alerts, logs, deploys, config audit, metrics, db activity",
                  output=f"signals: {', '.join(model_sig)}; {agree}",
                  reasoning="Name what the evidence shows before searching, so lessons are matched on facts, not on wording. "
                            + "; ".join(f"{k}: {v}" for k, v in list((res.get("evidence") or {}).items())[:6]),
                  plan=["search runbooks and approved lessons"], evidence=list(r.evidence.values()),
                  extra={"signals": model_sig, "detector_signals": det["signals"], "fallback": res.get("fallback")})
        say("triage", f"signals ({self.run.reasoner.name}): {', '.join(model_sig)}"
                      + ("" if not (only_model or only_det) else paint(f"  [{agree}]", "dim")))
        sig = {"signals": model_sig, "facts": det["facts"]}
        r.signals = model_sig
        payload = dict(evidence, signals=sig["signals"], facts=sig["facts"])
        # two searches: the page as it reads, and the symptoms as named signals (how lessons describe them)
        query = f"{inc['service']} {page['name']} {page['value']}. Log: {first_error}"
        symptoms = "Pattern: " + ", ".join(SIGNAL_TEXT[s] for s in sig["signals"] if s in SIGNAL_TEXT)
        ctx = [c for c in self.search(query, limit=8) if c["kind"] != "ledger"]  # the ledger summary is for auditors
        known_ids = {c["id"] for c in ctx}
        ctx += [c for c in self.search(symptoms, limit=6) if c["id"] not in known_ids and c["kind"] in ("learning", "runbook")]
        for i, c in enumerate(ctx, 1):
            c["ref"] = f"{c['kind'][0].upper()}{i}"
        lessons = [c for c in ctx if c["kind"] == "learning"]
        shared = sorted({c["shared_from"] for c in ctx if c.get("shared_from")})
        self.step("recall", input=f"{query} | {symptoms}", output=f"context_search returned {_ctx_line(ctx)}"
                  + (f" (lessons shared by {', '.join(shared)} through the Meko project)" if shared else ""),
                  reasoning="Look for a runbook or an approved lesson before investigating from scratch.",
                  plan=["check each approved lesson against the evidence"] if lessons else ["no approved lessons: investigate"],
                  cites=[c["id"] for c in ctx], tokens=sum(est_tokens(c["text"]) for c in ctx))
        say("triage", f"context_search -> {_ctx_line(ctx)}" + (f", shared by {', '.join(shared)}" if shared else ""))

        # 3. check every approved lesson against this incident's evidence (accept or reject, with a reason)
        matched = None
        if lessons:
            r.lesson_home.update({c["id"]: (c["shared_from"], c["home"]) for c in lessons if c.get("home")})
            for c in lessons:  # each lesson travels with its track record, a memory Meko keeps the history of
                tr = self.track_record(c["id"])
                if tr:
                    c["text"] = c["text"] + "\nTrack record: " + tr["memory"].split(": ", 1)[-1]
                    self.seen[c["id"]] = c["text"]
            res = self.think("match_lessons", payload, lessons)
            idmap = {c["ref"]: c["id"] for c in lessons}
            checks = [dict(c, lesson=idmap.get(c.get("lesson"), c.get("lesson")), reason=deref(c.get("reason", ""), idmap))
                      for c in res.get("checks", []) if idmap.get(c.get("lesson"))]
            matched = next((c["lesson"] for c in checks if c.get("match")), None)
            r.lessons_rejected += sum(1 for c in checks if not c.get("match"))
            r.lesson_checks = checks
            r.lesson_texts = {c["id"]: c["text"] for c in lessons}
            out = (f"lesson {_short(matched)} matches this incident" if matched else "no approved lesson matches this incident")
            out += "; " + "; ".join(f"{_short(c['lesson'])} {'ACCEPTED' if c.get('match') else 'rejected'}: {c.get('reason', '')}"
                                    for c in checks)
            self.step("match_lessons", input=f"{len(lessons)} approved lesson{'s' if len(lessons) != 1 else ''} + detected signals: {', '.join(sig['signals'])}",
                      output=out, reasoning="A lesson is reused only when every part of its pattern is present. "
                                           "A near-miss is rejected and the reason is recorded.",
                      plan=["diagnose with the matched lesson"] if matched else ["investigate from scratch"],
                      cites=[c["id"] for c in lessons], tokens=sum(est_tokens(c["text"]) for c in lessons),
                      extra={"lesson_checks": checks, "fallback": res.get("fallback")})
            for c in checks:
                mark = paint("ACCEPTED", "human") if c.get("match") else paint("rejected", "bad")
                say("triage", f"lesson {_short(c['lesson'])} {mark}: {c.get('reason', '')}")

        # 4. rule out noise (skipped when an approved lesson already explains the page)
        if not matched:
            rb_ctx: list[dict] = []
            for a in inc["alerts"]:
                if a["severity"] != "page":
                    rb_ctx += [dict(c, alert=a["name"]) for c in self.kb_search(f"{a['name']} triage: can it cause user-facing API 5xx")
                               if _covers(c["text"], a["name"])][:2]
            for i, c in enumerate(rb_ctx, 1):
                c["ref"] = f"R{i}"
            res = self.think("rule_out", payload, rb_ctx)
            res["verdicts"] = [v for v in res.get("verdicts", []) if v.get("alert") != page["name"]]
            idmap = {c["ref"]: c["id"] for c in rb_ctx}
            cites = [idmap.get(x, x) for v in res["verdicts"] for x in v.get("cites", [])]

            def label(v):
                return "no runbook found" if v.get("related") is None else ("related" if v["related"] else "unrelated")
            text = "; ".join(f"{v['alert']}: {label(v)} ({v['reason']})" for v in res["verdicts"])
            self.step("rule_out", input="non-paging alerts", output=text or "no other alerts",
                      reasoning=f"{len(res['verdicts'])} non-paging alerts fired near the page. Check each against its runbook before chasing it.",
                      plan=["ignore alerts the runbooks rule out"], cites=cites, tokens=sum(est_tokens(c["text"]) for c in rb_ctx),
                      extra={"fallback": res.get("fallback")})
            for v in res["verdicts"]:
                say("triage", f"rule out {v['alert']}: {label(v).upper() if v.get('related') is not False else 'unrelated'} ({v['reason']})")

        # 5. diagnose
        # with a matched lesson, the diagnosis needs the lesson and the top runbooks, not every search hit
        base = ([c for c in ctx if c["id"] == matched] + [c for c in ctx if c["kind"] == "runbook"][:2]) if matched else ctx
        dctx = [dict(c, matched=c["id"] == matched) for c in base]
        res = self.think("diagnose", dict(payload, matched_lesson=matched is not None), dctx)
        idmap = {c["ref"]: c["id"] for c in ctx}
        cites = [idmap.get(x, x) for x in res.get("cites", []) if idmap.get(x)]
        if matched and matched not in cites:
            cites.insert(0, matched)
        r.known_pattern = matched
        r.cause_type = res.get("cause_type")
        conf = float(res.get("confidence") or 0)
        known = {"known_pattern": matched, "known_pattern_text": self.seen.get(matched, "")[:600]} if matched else {}
        mem = self.remember(f"{inc['id']} hypothesis ({conf:.0%}): {res['hypothesis']}. "
                            f"Signals: {'; '.join(res['signals'])}", "hypothesis", confidence=conf,
                            cause_type=res.get("cause_type", "unknown"), signals=sig["signals"], **known)
        self.step("diagnose", input="evidence + detected signals + retrieved context",
                  output=f"{res['hypothesis']} (confidence {conf:.0%})",
                  reasoning="Signals: " + "; ".join(res["signals"]),
                  plan=["hand the hypothesis to remediation via shared memory"],
                  cites=cites + [f"memory:{mem}"], evidence=list(r.evidence.values()),
                  tokens=sum(est_tokens(c["text"]) for c in ctx), sim="diagnose_known" if matched else "diagnose",
                  extra={"known_pattern": matched, "confidence": conf, "cause_type": res.get("cause_type"),
                         "fallback": res.get("fallback")})
        say("triage", f"hypothesis: {res['hypothesis']} ({conf:.0%})")
        for s in res["signals"]:
            say("triage", paint(f"  - {s}", "dim"))
        return res


class Remediation(Agent):
    role = "remediation"

    def work(self) -> None:
        inc, r = self.run.incident, self.run
        # 1. recall: read triage's hypothesis from shared memory, plus runbooks/lessons
        hits, fb = self.memories(f"{inc['id']} hypothesis: {inc['title']} root cause",
                                 {"incident": inc["id"], "kind": "hypothesis"}, agent="triage-agent")
        if not hits:
            raise RuntimeError("remediation found no hypothesis in shared memory")
        hyp = hits[0]
        hmeta = hyp.get("metadata") or {}
        cause = hyp["memory"].split(". Signals")[0][:200]
        ctx = self.search(f"How to mitigate: {cause}", limit=8)
        ctx = [c for c in ctx if c["id"] != f"memory:{hyp['id']}"]
        ctx.insert(0, {"kind": "memory", "id": f"memory:{hyp['id']}", "text": hyp["memory"], "ref": "H0"})
        lesson = hmeta.get("known_pattern")
        if lesson:  # triage matched an approved lesson: put it first, so the plan is built on it
            ctx = [c for c in ctx if c["id"] != lesson]
            ctx.insert(1, {"kind": "learning", "id": lesson, "text": hmeta.get("known_pattern_text", ""), "ref": "L0",
                           "matched": True})
            # the lesson already settled the cause: send it with the top runbooks only
            ctx = ctx[:2] + [c for c in ctx[2:] if c["kind"] == "runbook"][:2]
        else:  # a lesson triage rejected must not steer the plan
            ctx = [c for c in ctx if c["kind"] != "learning"]
        for c in ctx[:2]:
            self.seen[c["id"]] = c["text"]
        self.step("recall", input="memory_search incident=" + inc["id"] + " kind=hypothesis",
                  output=f"read triage hypothesis memory:{hyp['id'][:8]} + {_ctx_line(ctx[1:])}",
                  reasoning="Remediation starts from what triage wrote to shared memory, not from a copy passed in code.",
                  plan=["plan options", "ask on-call to approve", "execute", "verify"],
                  cites=[c["id"] for c in ctx], tokens=sum(est_tokens(c["text"]) for c in ctx), extra={"fallback": fb})
        say("remediation", f"read triage's hypothesis from shared memory ({hyp['memory'][:70]}...)")

        # 2. plan
        facts = detect_signals({k: inc[k] for k in EVIDENCE_KEYS if k in inc})["facts"]
        payload = {"service": inc["service"], "hypothesis": hyp["memory"], "cause_type": hmeta.get("cause_type"),
                   "deploys": inc["deploys"], "facts": facts}
        res = self.think("plan", payload, ctx)
        idmap = {c["ref"]: c["id"] for c in ctx}
        for o in res.get("options", []):
            o["why"] = deref(str(o.get("why", "")), idmap)
        chosen = next(o for o in res["options"] if o.get("chosen"))
        self.step("plan", input="hypothesis + runbooks + approved lessons",
                  output=f"chosen: {chosen['action']} ({chosen['command']})" + "".join(
                      f"; rejected: {o['action']} ({o['why']})" for o in res["options"] if not o.get("chosen")),
                  reasoning=" | ".join(f"{'*' if o.get('chosen') else 'x'} {o['action']}: {o['why']}" for o in res["options"]),
                  plan=[chosen["command"]], cites=[f"memory:{hyp['id']}"] + [idmap[x] for x in res.get("cites", [])
                                                                             if x in idmap and idmap[x] != f"memory:{hyp['id']}"],
                  tokens=sum(est_tokens(c["text"]) for c in ctx),
                  sim="plan_known" if lesson and len(res["options"]) == 1 else "plan", extra={"fallback": res.get("fallback")})
        for o in res["options"]:
            mark = "CHOSEN  " if o.get("chosen") else "rejected"
            say("remediation", f"{mark} {o['action']}: {o['why']}")

        if chosen["command"].startswith("page "):  # no confident fix: hand it to a person, on the record
            r.status = "escalated"
            r.minutes_to_mitigate = r.minutes
            self.step("escalate", input=chosen["command"], output=f"escalated to a human: {chosen['why']}",
                      reasoning="No runbook fix applies with confidence. A wrong automated change is worse than a page.",
                      plan=["postmortem"])
            say("remediation", paint(f"escalated to a human: {chosen['why']}", "bad"))
            return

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
        self.step("execute", input=chosen["command"], output=f"{chosen['action']} (simulated)",
                  reasoning="Smallest reversible change that addresses the cause.", plan=["verify for 10 minutes"])
        r.minutes_to_mitigate = r.minutes
        after = json.dumps(inc["after_fix"], indent=1).encode()
        art = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-metrics-after.json", after,
                                     "application/json", agent_id=self.agent_id, datapack_id=r.datapack_id)
        r.evidence["metrics-after.json"] = art["content_hash"]
        a, before = inc["after_fix"], metrics_of(inc)
        pool_ok = "pool_wait_p99_ms" not in a or a["pool_wait_p99_ms"] < 50  # incidents without a pool skip that check
        healthy = a["origin_5xx_percent"] < 0.5 and pool_ok
        pool_txt = f", pool wait p99 {a['pool_wait_p99_ms']} ms" if "pool_wait_p99_ms" in a else ""
        self.step("verify", input="metrics after the fix",
                  output=f"5xx {a['origin_5xx_percent']}%{pool_txt} -> {'mitigated' if healthy else 'NOT mitigated'}",
                  reasoning="Verify rule: 5xx under 0.5% and pool wait p99 under 50 ms.",
                  plan=["hand off to postmortem"], evidence=[art["content_hash"]],
                  extra={"evidence_files": {"metrics-after.json": art["content_hash"]}})
        self.remember(f"{inc['id']} outcome: {chosen['action']} fixed it. 5xx {before.get('origin_5xx_percent')}% -> "
                      f"{a['origin_5xx_percent']}%. Approved by {who}.", "outcome", action=chosen["action"])
        say("remediation", f"executed (simulated): {chosen['command']}")
        sim = " (simulated after-fix numbers; nothing was changed)" if "simulated" in str(a.get("note", "")) else ""
        say("remediation", f"verified{sim}: 5xx {before.get('origin_5xx_percent')}% -> {a['origin_5xx_percent']}%"
                           + (f", pool wait p99 {before.get('pool_wait_p99_ms')} -> {a['pool_wait_p99_ms']} ms" if pool_txt else ""))


class Postmortem(Agent):
    role = "postmortem"

    def work(self) -> str:
        inc, r = self.run.incident, self.run
        mems, fb = self.memories(f"{inc['id']} hypothesis and outcome", {"incident": inc["id"]})
        by_kind = {(m.get("metadata") or {}).get("kind"): m for m in mems}
        hyp_m, out_m = by_kind.get("hypothesis", {}), by_kind.get("outcome", {})
        hmeta, ometa = hyp_m.get("metadata") or {}, out_m.get("metadata") or {}
        self.step("recall", input=f"memory_search incident={inc['id']}",
                  output=f"read {len(mems)} shared memories from " + ", ".join(sorted({(m.get('metadata') or {}).get('agent', '?') for m in mems})),
                  reasoning="The postmortem is written from what the agents recorded, not from anyone's recollection.",
                  plan=["write postmortem", "propose lessons for human review"],
                  cites=[f"memory:{m['id']}" for m in mems], tokens=sum(est_tokens(m["memory"]) for m in mems),
                  extra={"fallback": fb})
        signals = hmeta.get("signals") or detect_signals(inc)["signals"]
        payload = {"id": inc["id"], "title": inc["title"], "service": inc["service"],
                   "hypothesis": hyp_m.get("memory", "").split(": ", 1)[-1].split(". Signals")[0],
                   "cause_type": hmeta.get("cause_type"), "fix": ometa.get("action", "see outcome"),
                   "facts": detect_signals(inc)["facts"], "signature": signals,
                   "example_log": next((ln.split(" ", 3)[-1][:140] for ln in inc["logs"] if " ERROR " in ln), "")}
        res = self.think("postmortem", payload, [{"ref": f"M{i}", "kind": "memory", "text": m["memory"]} for i, m in enumerate(mems)])
        pm_ids = {f"M{i}": f"memory:{m['id']}" for i, m in enumerate(mems)}
        learnings = [deref(str(x), pm_ids) for x in res["learnings"]][:2]
        if learnings and not any(signature_of(x) for x in learnings):
            # the machine-readable symptom signature comes from the detected signals, not from the reasoner;
            # it goes on the pattern lesson (the first one that names a pattern or symptom), not on a guardrail
            i = next((n for n, x in enumerate(learnings) if any(w in x.lower() for w in ("pattern", "symptom"))), 0)
            learnings[i] = learnings[i].rstrip(".") + ". Signature: " + " + ".join(signals) + "."
        rows = r.ws.ledger.execute("SELECT seq, agent, step, summary, meko_message_id FROM decisions WHERE arm = ? AND incident_id = ? ORDER BY seq",
                                   (r.ws.arm, inc["id"]))
        doc = [f"# Postmortem {inc['id']}: {inc['title']}", "", f"**Summary.** {res['summary']}", "",
               f"**Root cause.** {res['root_cause']}", "", f"**Approved by.** {r.approved_by}", "",
               "## Evidence (sha256, stored as Meko artifacts)", ""]
        doc += [f"- {k}: `{v}`" for k, v in r.evidence.items()]
        doc += ["", "## Decision log", "", "| # | agent | step | decision | Meko message |", "|---|---|---|---|---|"]
        doc += [f"| {s} | {a} | {st} | {su[:90]} | `{mid}` |" for s, a, st, su, mid in rows]
        doc += ["", "## Proposed lessons (pending human review)", ""] + [f"- {l}" for l in learnings]
        body = "\n".join(doc) + "\n"
        art = self.meko.put_artifact(self.conversation_id, f"{inc['id']}-postmortem.md", body.encode(), "text/markdown",
                                     agent_id=self.agent_id, datapack_id=r.datapack_id)
        self.step("write", input="shared memories + decision log", output=f"postmortem artifact {art['content_hash'][:12]}",
                  reasoning="Blameless postmortem with every claim linked to a Meko message or evidence hash.",
                  plan=["propose lessons"], evidence=[art["content_hash"]], tokens=sum(est_tokens(m["memory"]) for m in mems),
                  sim="recall", extra={"fallback": res.get("fallback")})
        (r.ws.home / f"{inc['id']}-postmortem.md").write_text(body)
        say("postmortem", f"postmortem stored as artifact sha256 {art['content_hash'][:12]}")
        if r.lesson_checks:
            self.update_track_records()
        if r.known_pattern:
            # The pattern is already team knowledge: record a confirmation, do not propose a duplicate.
            ids = [self.remember(f"{inc['id']} confirms approved learning {r.known_pattern}: same failure pattern "
                                 f"on {inc['service']}, same fix worked.", "confirmation", learning=r.known_pattern)]
            self.step("confirm_learning", input="known pattern " + r.known_pattern,
                      output=f"{inc['id']} recorded as a confirmation of {r.known_pattern}; no duplicate lesson proposed",
                      reasoning="An approved lesson already covers this incident. Adding evidence beats adding a near-duplicate.",
                      plan=["done"], cites=[r.known_pattern, f"memory:{ids[0]}"], sim="recall")
            say("postmortem", f"no new lesson: {inc['id']} confirms {_short(r.known_pattern)} (evidence added, no duplicate)")
            return art["content_hash"]
        if r.status == "escalated" and (r.cause_type or "unknown") == "unknown":
            # No diagnosis means no lesson: a lesson whose root cause is "unknown" would only teach the next run to guess.
            self.step("propose_learnings", input="postmortem", output="no lesson proposed: escalated without a diagnosis",
                      reasoning="Agents propose lessons only from a diagnosed incident; the human who resolves this one "
                                "writes the lesson.", plan=["wait for the human investigation"], sim="recall")
            say("postmortem", "no lesson proposed: escalated without a diagnosis (the human who resolves it writes it)")
            return art["content_hash"]
        ids = [self.remember(l, "learning", status="proposed", cause_type=r.cause_type or "other") for l in learnings]
        self.step("propose_learnings", input="postmortem", output=f"proposed {len(ids)} lessons: " + ", ".join(i[:8] for i in ids),
                  reasoning="Agents propose, humans approve. Only approved lessons become shared team knowledge.",
                  plan=["wait for human review"], cites=[f"memory:{i}" for i in ids], sim="recall")
        for l in learnings:
            say("postmortem", f"proposed lesson: {l[:110]}...")
        return art["content_hash"]


    def update_track_records(self) -> None:
        """Every approved lesson that triage checked gets one more line in its track record: a memory this agent
        keeps current with memory_update, so Meko's memory history shows how the lesson held up, incident by incident."""
        inc, r = self.run.incident, self.run
        lines, cites = [], []
        for c in r.lesson_checks:
            verdict = "held" if c.get("match") else "did not fit"
            # the short "lacks ..." comes from the lesson's signature and this incident's signals, whoever reasoned
            sig = signature_of(r.lesson_texts.get(c["lesson"], "")) or []
            lacks = [x for x in sig if x not in (r.signals or [])]
            home = r.lesson_home.get(c["lesson"])
            entry = f"{inc['id']} ({inc['service']}{', ' + self.ws.arm if home else ''}) {verdict}" + (f", lacks {', '.join(lacks)}" if lacks and not c.get("match") else "")
            tr = self.track_record(c["lesson"])
            if tr:
                text = tr["memory"].rstrip(".") + f". {entry}."
                self.meko.call("memory_update", memory_id=tr["id"], text=text, **self._home_args(c["lesson"]))
                mid, how = tr["id"], "updated"
            else:
                text = f"Track record of {c['lesson']}: {entry}."
                md = {"incident": inc["id"], "kind": "track_record", "agent": self.role, "lesson": c["lesson"]}
                rep_ = self.meko.call("memory_add", text=text, metadata=json.dumps(md), **self._home_args(c["lesson"]))
                mid, how = rep_["results"][0]["id"], "started"

            self.seen[f"memory:{mid}"] = text
            cites.append(f"memory:{mid}")
            lines.append(f"{how} track record of {_short(c['lesson'])}: {verdict} on {inc['id']}"
                         + (f" (written to {home[0]}'s datapack, which owns the lesson)" if home else ""))
        self.step("track_record", input=f"{len(r.lesson_checks)} lesson checks from triage",
                  output="; ".join(lines),
                  reasoning="A lesson earns trust from where it held and where it did not. memory_update keeps one "
                            "record per lesson, and Meko keeps every earlier version in its memory history.",
                  plan=["confirm or propose lessons"], cites=cites)
        for ln in lines:
            say("postmortem", ln)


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
        run.tokens += int(md.get("model_tokens_in") or 0)
        run.tokens_out += int(md.get("model_tokens_out") or 0)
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
        raise SystemExit(f"{incident_id} already ran. `python3 -m incident_trail reset` starts over.")
    inc = load_incident(incident_id)
    run = RunState(incident=inc, datapack_id=ws.datapack_id, reasoner=reasoner, approver=approver, ws=ws)
    done: set[str] = set()
    if resume:
        done = restore_from_trace(ws, run)
    else:
        say("meko", f"{inc['id']} opened: {inc['title']} (reasoner: {reasoner.name}, {reasoner.model})")
    for cls, final in ((Triage, "diagnose"), (Remediation, "verify"), (Postmortem, "done")):
        if f"{cls.role}:{final}" in done:
            say(cls.role, paint("already finished in the trace, skipping", "dim"))
            continue
        cls(ws, run).work()
    ws.ledger.add_incident({
        "incident_id": inc["id"], "service": inc["service"], "title": inc["title"], "datapack_id": run.datapack_id,
        "reasoner": reasoner.name, "model": reasoner.model, "known_pattern": run.known_pattern,
        "lessons_rejected": run.lessons_rejected, "agent_steps": run.steps, "model_calls": run.model_calls,
        "model_tokens_in": run.tokens, "model_tokens_out": run.tokens_out, "tokens_measured": int(run.measured),
        "fallbacks": run.fallbacks, "minutes_to_mitigate": run.minutes_to_mitigate,
        "approved_by": run.approved_by, "status": run.status, "cause_type": run.cause_type,
        "truth_cause": (inc.get("truth") or {}).get("cause_type"), "wall_seconds": round(time.monotonic() - run.started, 1)})
    for c in run.lesson_checks:
        ws.ledger.add_lesson_check(inc["id"], c["lesson"].split(":", 1)[-1], bool(c.get("match")), c.get("reason", ""))
    try:
        ws.sync_ledger_to_kb()
    except MekoError as exc:
        say("meko", paint(f"ledger summary not uploaded: {str(exc)[:120]}", "dim"))
    return run


def incident_conversations(ws: Workspace, incident_id: str) -> list[tuple[str, str]]:
    """(agent_id, conversation_id) for every agent conversation of one incident."""
    out = []
    for agent in ("triage-agent", "remediation-agent", "postmortem-agent"):
        convs = ws.meko.call("conversation_list", agent_id=agent, datapack_id=ws.datapack_id, limit=200).get("conversations", [])
        out += [(agent, c["id"]) for c in convs
                if (c.get("metadata") or {}).get("incident") == incident_id and (c.get("agent_id") or agent) == agent]
    return out


def extracted_candidates(ws: Workspace, incident_id: str) -> list[dict]:
    """Lessons Meko's own memory extractor pulled out of this incident's trace (source "extract"). Each one
    points at the message it came from. They wait for the same human review as the agents' proposals."""
    out = []
    for agent, conv in incident_conversations(ws, incident_id):
        rows = ws.meko.call("memory_get_all", agent_id=agent, datapack_id=ws.datapack_id, conversation_id=conv,
                            run_id=conv).get("memories", [])
        out += [{"id": m["id"], "memory": m.get("data", ""), "message_id": m.get("message_id", ""), "agent": agent}
                for m in rows if m.get("source") == "extract"]
    return out


def review_learnings(ws: Workspace, incident_id: str, approve, reviewer: str, reject: tuple = ()) -> list[str]:
    """The human gate: proposed lessons become team knowledge only through this step.

    approve: True or "all" approves every proposed lesson not in `reject`; a list of id prefixes approves those.
    """
    from .replay import load_trail

    meko, dp = ws.meko, ws.datapack_id
    inc = load_incident(incident_id)
    conv = meko.call("conversation_create", agent_id="oncall-human", datapack_id=dp, title=f"{incident_id} learning review",
                     session_id=f"{incident_id}:review", metadata=json.dumps({"incident": incident_id, "agent": "human"}))["id"]
    filters = {"incident": incident_id, "kind": "learning"}
    hits = meko.call("memory_search", agent_id="oncall-human", datapack_id=dp, conversation_id=conv,
                     query=f"lessons from {incident_id} {inc['title']}: pattern, root cause, fix, guardrail", limit=10,
                     filters=json.dumps(filters)).get("results", [])
    # Semantic search can leave a lesson under its similarity floor, so also list the postmortem conversation's
    # memories (memory_get_all with run_id) and keep the proposed lessons. Nothing proposed goes unreviewed.
    seen = {h["id"] for h in hits}
    for agent, pm_conv in incident_conversations(ws, incident_id):
        if agent != "postmortem-agent":
            continue
        for m in meko.call("memory_get_all", agent_id=agent, datapack_id=dp, conversation_id=pm_conv,
                           run_id=pm_conv).get("memories", []):
            if m["id"] in seen or m.get("source") == "extract":
                continue
            md = meko.call("memory_get_by_id", agent_id=agent, datapack_id=dp, conversation_id=pm_conv,
                           memory_id=m["id"]).get("metadata") or {}
            if all(md.get(k) == v for k, v in filters.items()):
                hits.append({"id": m["id"], "memory": m.get("data", "")})
                seen.add(m["id"])
    for h in hits:
        say("human", f"lesson {h['id'][:8]} (proposed by the postmortem agent): {h['memory'][:120]}...")
    extracted = extracted_candidates(ws, incident_id)
    for h in extracted:
        say("human", f"lesson {h['id'][:8]} (extracted by Meko from message {h['message_id'][:8]}): {h['memory'][:110]}...")
    if not (hits or extracted) or not approve:
        return []

    def picked(h, prefixes):
        return any(h["id"].startswith(p) for p in prefixes)
    if approve is True or approve == "all":  # "all" covers the agents' proposals; Meko's extractions need their id
        ok = [h for h in hits if not picked(h, reject)]
    else:
        ok = [h for h in hits + extracted if picked(h, approve) and not picked(h, reject)]
    no = [h for h in hits + extracted if h not in ok]
    promoted = []
    if ok:
        rep = meko.call("memory_promote", agent_id="oncall-human", datapack_id=dp, conversation_id=conv,
                        memory_ids=json.dumps([h["id"] for h in ok]))
        promoted = rep.get("inserted_ids", [])
        _wait_until_searchable(meko, dp, conv, promoted, [h["memory"] for h in ok])
    trail = load_trail(ws, incident_id)
    seq = max([(t.get("metadata") or {}).get("seq", 0) for t in trail] + [0]) + 1
    prev = next(((t.get("metadata") or {}).get("turn_hash", "") for t in reversed(trail)), "")
    inp = f"review {len(hits)} proposed lessons from {incident_id}"
    for h in ok:
        ws.ledger.add_lesson(h["id"], incident_id, (inc.get("truth") or {}).get("cause_type"),
                             signature_of(h["memory"]) is None, "meko-extractor" if h in extracted else "postmortem-agent")
    out = f"approved and promoted {len(promoted)} to collective memory; rejected {len(no)}"
    why = "Reviewed each lesson against the postmortem and its evidence. Approved lessons are shared with every agent."
    plan = ["share with every agent"]
    meta = {"incident": incident_id, "agent": "human", "step": "approve_learnings",
            "seq": seq, "reviewer": reviewer, "promoted": promoted, "rejected": [h["id"] for h in no],
            "cites": [f"learning:{i}" for i in promoted],
            "cited": [{"id": f"learning:{i}", "text": h["memory"][:280]} for i, h in zip(promoted, ok)], "prev_hash": prev}
    meta["turn_hash"] = turn_hash(prev, inp, out, why, meta, plan)
    msg = meko.call("conversation_add_message", agent_id="oncall-human", datapack_id=dp, conversation_id=conv,
                    input=inp, output=out, reasoning=why, plan=json.dumps(plan), metadata=json.dumps(meta))
    ws.ledger.add_decision({"incident_id": incident_id, "seq": seq, "agent": "human", "step": "approve_learnings",
                            "summary": f"{out} (reviewer: {reviewer})", "meko_conversation_id": conv,
                            "meko_message_id": msg["message_id"], "cites": json.dumps(promoted), "evidence": "[]",
                            "tokens_sent": 0, "model_tokens_in": 0})
    say("human", f"{reviewer} approved {len(promoted)} lessons -> memory_promote -> shared team knowledge"
                 + (f"; rejected {len(no)}" if no else ""))
    return promoted
