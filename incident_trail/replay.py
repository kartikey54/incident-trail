"""Rebuild an incident's decision log from Meko alone.

This runs as its own process and reads nothing the agents kept in memory or in
the SQL ledger: only Meko conversations, their turns and the evidence
artifacts. Each evidence hash is fetched back and re-hashed, so a tampered or
missing artifact shows up as a failed check.
"""

from __future__ import annotations

import hashlib
import html
import json
import textwrap
from datetime import datetime

from .agents import Workspace, paint, say

AGENTS = ["triage-agent", "remediation-agent", "postmortem-agent", "oncall-human"]


def load_trail(ws: Workspace, incident_id: str) -> list[dict]:
    meko, dp = ws.meko, ws.datapack_id
    turns = []
    for agent in AGENTS:
        convs = meko.call("conversation_list", agent_id=agent, datapack_id=dp, limit=200).get("conversations", [])
        for c in convs:
            if (c.get("metadata") or {}).get("incident") != incident_id:
                continue
            owner = c.get("agent_id") or agent
            if owner != agent:
                continue  # conversation_list also returns other agents' conversations; read each once, as its owner
            full = meko.call("conversation_get", agent_id=owner, datapack_id=dp, conversation_id=c["id"], include_messages=True)
            for m in full.get("messages", []):
                m["agent"] = agent
                m["conversation_id"] = c["id"]
                turns.append(m)
    turns.sort(key=lambda m: ((m.get("metadata") or {}).get("seq", 10_000), m.get("created_at", "")))
    return turns


def verify_evidence(ws: Workspace, turns: list[dict]) -> dict[str, bool]:
    checked: dict[str, bool] = {}
    for t in turns:
        for h in (t.get("metadata") or {}).get("evidence", []):
            if h in checked:
                continue
            try:
                data = ws.meko.get_artifact(t["conversation_id"], h, agent_id=t["agent"], datapack_id=ws.datapack_id)
                checked[h] = hashlib.sha256(data).hexdigest() == h
            except Exception:  # noqa: BLE001
                checked[h] = False
    return checked


def verify_chain(turns: list[dict]) -> tuple[int, int]:
    """Recompute each turn's hash from its content and the previous turn's hash."""
    from .agents import turn_hash

    ok = total = 0
    prev = ""
    for t in turns:
        md = t.get("metadata") or {}
        total += 1
        if "turn_hash" not in md:
            continue  # counted, never ok: a turn without its hash fails the check
        expect = turn_hash(md.get("prev_hash", ""), t.get("input", ""), t.get("output", ""), t.get("reasoning") or "", md,
                           t.get("plan") or [])
        if expect == md["turn_hash"] and (md.get("prev_hash", "") == prev or not prev):
            ok += 1
        prev = md["turn_hash"]
    return ok, total


def print_trail(turns: list[dict], checks: dict[str, bool]) -> None:
    for t in turns:
        md = t.get("metadata") or {}
        who = t["agent"].replace("-agent", "").replace("oncall-", "")
        step = md.get("step", "?")
        say(who, f"#{md.get('seq', '-'):>2} {step:<17} {t['output'][:110]}")
        if t.get("reasoning"):
            print(paint(f"{'':>14}why: {t['reasoning'][:140]}", "dim"))
        cites = md.get("cites") or []
        if cites:
            print(paint(f"{'':>14}used: {', '.join(c.split(':')[0] + ':' + c.split(':')[1][:8] for c in cites[:6])}", "dim"))
        ev = md.get("evidence") or []
        if ev:
            marks = " ".join(f"{h[:8]} {'ok' if checks.get(h) else 'FAILED'}" for h in ev)
            print(paint(f"{'':>14}evidence re-hashed: {marks}", "dim"))
    ok = sum(checks.values())
    c_ok, c_total = verify_chain(turns)
    say("meko", f"{len(turns)} decisions replayed from Meko; evidence {ok}/{len(checks)} re-hashed ok; "
                f"decision hash chain {c_ok}/{c_total} intact")


def write_html(turns: list[dict], checks: dict[str, bool], incident_id: str, path: str, history: dict | None = None) -> None:
    rows = []
    for t in turns:
        md = t.get("metadata") or {}
        ev = "".join(f"<span class='h {'ok' if checks.get(h) else 'bad'}'>{h[:10]}</span>" for h in md.get("evidence") or [])
        cites = "".join(f"<span class='c'>{html.escape(c.split(':')[0])}:{html.escape(c.split(':')[1][:8])}</span>" for c in (md.get("cites") or [])[:6])
        checks_html = "".join(
            f"<div class='lc {'yes' if c.get('match') else 'no'}'>{'ACCEPTED' if c.get('match') else 'REJECTED'} "
            f"{html.escape(c['lesson'][:20])}: {html.escape(c.get('reason', ''))}</div>" for c in md.get("lesson_checks") or [])
        expl = ""
        if isinstance(md.get("seq"), int):
            expl = f"<details><summary>explain this decision</summary><pre>{html.escape(explain(turns, md['seq'], checks, history))}</pre></details>"
        rows.append(f"""<li class='{html.escape(t['agent'])}'><div class='meta'><b>#{md.get('seq', '-')}</b> {html.escape(t['agent'])}
          <i>{html.escape(md.get('step', ''))}</i><time>{html.escape((t.get('created_at') or '')[:19])}</time></div>
          <div class='out'>{html.escape(t['output'])}</div><div class='why'>{html.escape(t.get('reasoning') or '')}</div>{checks_html}
          <div class='refs'>{cites}{ev}</div>{expl}<div class='id'>meko message {html.escape(t.get('message_id', ''))}</div></li>""")
    ok = sum(checks.values())
    tr = ""
    if history:
        items = "".join(f"<li><b>{html.escape(lid[:20])}</b><ol class=v>" + "".join(
            f"<li>{html.escape(h)}</li>" for h in history_lines(vs)) + "</ol></li>" for lid, vs in history.items() if vs)
        tr = (f"<h2>Lesson track records</h2><p class=sub>Each approved lesson has one track-record memory. The postmortem "
              f"agent updates it with memory_update after every incident that checked the lesson; these versions are "
              f"Meko's memory history.</p><ul class=tr>{items}</ul>")
    doc = f"""<!doctype html><meta charset=utf-8><title>{incident_id} decision log</title>
<style>body{{font:15px/1.45 ui-sans-serif,system-ui;background:#0e1116;color:#e6e6e6;max-width:980px;margin:40px auto;padding:0 20px}}
h1{{font-weight:600;letter-spacing:-.01em}} .sub{{color:#9aa4b2}} ol{{list-style:none;padding:0;border-left:2px solid #2a313c}}
li{{margin:0 0 14px 0;padding:10px 16px;position:relative}} li:before{{content:'';position:absolute;left:-7px;top:16px;width:12px;height:12px;border-radius:50%;background:#5b6573}}
li.triage-agent:before{{background:#2dd4bf}} li.remediation-agent:before{{background:#fbbf24}} li.postmortem-agent:before{{background:#c084fc}} li.oncall-human:before{{background:#4ade80}}
.meta{{color:#9aa4b2;font-size:13px}} .meta i{{color:#e6e6e6;font-style:normal;margin-left:6px}} time{{float:right}}
.out{{margin:4px 0;font-weight:500}} .why{{color:#b8c0cc;font-size:14px}} .refs span{{display:inline-block;font:12px ui-monospace,monospace;margin:6px 6px 0 0;padding:1px 6px;border-radius:4px;background:#1b2130}}
details{{margin-top:8px}} summary{{cursor:pointer;color:#7dd3fc;font-size:13px}} pre{{white-space:pre-wrap;font:12.5px/1.5 ui-monospace,monospace;background:#151a23;padding:12px;border-radius:6px;color:#d6dde6}} .h.ok{{color:#4ade80}} .h.bad{{color:#f87171}} .id{{font:11px ui-monospace,monospace;color:#5b6573;margin-top:4px}} .lc{{font-size:13.5px;margin-top:6px;padding:4px 8px;border-radius:4px}} .lc.yes{{background:#12301f;color:#86efac}} .lc.no{{background:#3a1717;color:#fca5a5}}
h2{{font-weight:600;margin-top:36px}} ul.tr{{padding-left:18px}} ol.v{{font:13px/1.6 ui-monospace,monospace;color:#c8d0da;padding-left:22px}}</style>
<h1>{incident_id}: decision log</h1><p class=sub>Rebuilt from Meko conversations by a separate process. {len(turns)} decisions.
Evidence re-hashed: {ok}/{len(checks)} verified. Decision hash chain: {verify_chain(turns)[0]}/{verify_chain(turns)[1]} intact.</p><ol>{''.join(rows)}</ol>{tr}"""
    with open(path, "w") as fh:
        fh.write(doc)


def ask(ws: Workspace, question: str) -> list[dict]:
    """Answer 'why' questions with cited context from the shared datapack."""
    meko, dp = ws.meko, ws.datapack_id
    conv = meko.call("conversation_create", agent_id="auditor", datapack_id=dp, title="audit questions",
                     session_id="auditor", metadata=json.dumps({"agent": "auditor"}))["id"]
    rep = meko.call("context_search", agent_id="auditor", datapack_id=dp, conversation_id=conv, query=question, limit=5)
    res = rep.get("results", {})
    out = []
    for m in res.get("memory") or []:
        md = m.get("metadata") or {}
        out.append(("memory", m["memory"], f"memory:{m['id'][:8]} by {md.get('meko_agent_id')} in conversation {str(md.get('meko_conversation_id'))[:8]}"))
    for c in ((res.get("conversation") or {}).get("hits") or [])[:3]:
        out.append(("decision", c["content"].replace("\n\n", " -> "), f"message:{c['message_id'][:8]}"))
    for k in (res.get("knowledge_base") or [])[:3]:
        kind = "learning" if (k.get("metadata_filters") or {}).get("source") == "memory" else (
            "ledger" if k["chunk_text"].startswith("Document: incident-ledger") else "runbook")
        out.append((kind, k["chunk_text"].replace("\n", " "), f"kb:{k['id'][:8]}"))
    say("auditor", f"Q: {question}")
    for kind, text, ref in out:
        print(f"  {paint(f'{kind.upper():<9}', 'meko')} {text[:150] if kind != 'ledger' else text.split('Section: ')[-1][:220]}")
        print(paint(f"            {ref}", "dim"))
    ts = rep.get("token_savings") or {}
    if ts:
        say("meko", f"context_search token estimate: {ts.get('total_tokens')} sent, {ts.get('tokens_saved')} saved")
    return [dict(kind=k, text=t, ref=r) for k, t, r in out]


STEP_WORDS = {
    "observe": "saved the raw evidence", "recall": "looked up what the team already knows",
    "signals": "named the signals in the raw evidence", "escalate": "handed the incident to a human",
    "track_record": "updated the track record of each lesson it checked",
    "rule_out": "checked the other alerts against their runbooks",
    "match_lessons": "checked each approved team lesson against the evidence", "diagnose": "named the most likely cause",
    "plan": "chose a fix", "approval": "asked a human to approve the change", "execute": "applied the fix",
    "verify": "checked that the fix worked", "write": "wrote the postmortem",
    "propose_learnings": "proposed lessons for the team", "confirm_learning": "matched this incident to an approved lesson",
    "approve_learnings": "approved the proposed lessons as team knowledge",
}


def _wrap(label: str, text: str, width: int = 100) -> list[str]:
    """One labelled field, wrapped instead of cut, so nothing reads as a bug."""
    pad = " " * 18
    body = textwrap.wrap(" ".join(str(text).split()), width=width - 18) or ["-"]
    return [f"  {label:<16}{body[0]}"] + [pad + ln for ln in body[1:]]


def track_records(ws: Workspace, turns: list[dict]) -> dict[str, list[dict]]:
    """lesson id -> every version of its track record (Meko memory history), for the lessons this trace checked."""
    out: dict[str, list[dict]] = {}
    lessons = {c["lesson"] for t in turns for c in (t.get("metadata") or {}).get("lesson_checks") or []}
    conv = "0" * 31 + "1"
    for lid in sorted(lessons):
        hits = ws.meko.call("memory_search", agent_id="auditor", datapack_id=ws.datapack_id, conversation_id=conv,
                            query=f"track record of {lid}", limit=3,
                            filters=json.dumps({"kind": "track_record", "lesson": lid})).get("results") or []
        if hits:
            out[lid] = ws.meko.memory_history(hits[0]["id"], ws.datapack_id)
    return out


def _when(ts: str) -> datetime:
    head, _, frac = ts.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{head}.{(frac + '000000')[:6]}")


def history_lines(versions: list[dict], until: str | None = None) -> list[str]:
    """One line per version of a track record; `until` keeps only the versions that existed at that time."""
    lines = []
    for i, v in enumerate(versions, 1):
        if until and _when(v.get("updated_at") or v.get("created_at") or until) > _when(until):
            break
        new = (v.get("new_value") or "").rstrip(".")
        last = new.split(". ")[-1] if i > 1 else new.split(": ", 1)[-1]
        lines.append(f"v{i} {v.get('action', '?')} {(v.get('updated_at') or v.get('created_at') or '')[:19]}: {last[:150]}")
    return lines


def explain(turns: list[dict], seq: int, checks: dict[str, bool], history: dict | None = None) -> str:
    """A plain-English account of one decision, built only from its trace (and, if given, Meko memory history)."""
    t = next((x for x in turns if (x.get("metadata") or {}).get("seq") == seq), None)
    if t is None:
        raise SystemExit(f"No decision #{seq} in this trace.")
    md = t.get("metadata") or {}
    agent = md.get("agent", t["agent"])
    approvals = [x for x in turns if (x.get("metadata") or {}).get("step") == "approval"]
    approval = next((x for x in approvals if (x.get("metadata") or {}).get("seq", 0) >= seq), approvals[-1] if approvals else None)
    lines = [
        f"Decision #{seq} of {md.get('incident')}: "
        f"{'a human (on-call)' if agent == 'human' else f'the {agent} agent'} {STEP_WORDS.get(md.get('step'), md.get('step'))}.",
        "",
    ]
    lines += _wrap("It was given:", t["input"][:400])
    lines += _wrap("It decided:", t["output"] if not md.get("lesson_checks") else t["output"].split("; ")[0])
    lines += _wrap("Because:", (t.get("reasoning") or "-")[:500])
    cited = md.get("cited") or [{"id": c, "text": ""} for c in md.get("cites", [])]
    if cited:
        lines.append("  It relied on:")
        for c in cited[:6]:
            kind = c["id"].split(":")[0]
            label = {"kb": "runbook", "learning": "approved team lesson", "memory": "shared memory",
                     "msg": "earlier agent step"}.get(kind, kind)
            lines.append(f"    - {label} ({c['id'][:20]}): {c['text'][:150].replace(chr(10), ' ')}...")
    for c in md.get("lesson_checks") or []:
        lines += _wrap("Lesson check:", f"{c['lesson'][:20]} {'ACCEPTED' if c.get('match') else 'REJECTED'}: {c.get('reason', '')}")
        past = history_lines((history or {}).get(c["lesson"], []), until=t.get("created_at"))
        if past:
            lines.append("    its track record when checked (Meko memory history):")
            lines += [f"      {h}" for h in past]
    files = {v: k for k, v in (md.get("evidence_files") or {}).items()}
    for h in md.get("evidence") or []:
        lines.append(f"  Evidence:       {files.get(h, 'artifact')} sha256 {h[:16]}... "
                     f"{'matches the stored copy' if checks.get(h) else 'DOES NOT MATCH'}")
    if t.get("plan"):
        lines += _wrap("Next step:", "; ".join(t["plan"])[:200])
    if md.get("signals"):
        lines += _wrap("Signals:", ", ".join(md["signals"]) + (" (code detector: " + ", ".join(md.get("detector_signals") or [])
                                                                + ")" if md.get("detector_signals") != md.get("signals") else ""))
    if approval and md.get("step") in ("plan", "approval", "execute", "verify"):
        lines.append(f"  Human sign-off: {approval['output']}")
    if md.get("step") == "approve_learnings":
        lines.append(f"  Reviewer:       {md.get('reviewer')}")
        if md.get("rejected"):
            lines.append(f"  Rejected:       {len(md['rejected'])} lessons, kept out of team knowledge")
    if md.get("model_tokens_in"):
        how = "measured by the model API" if md.get("tokens_measured") else "estimated, prompt size / 4"
        lines.append(f"  Cost:           {md['model_tokens_in']} model input tokens, {md.get('model_tokens_out', 0)} output "
                     f"({how}); model {md.get('model', md.get('reasoner'))}")
    else:
        lines.append(f"  Cost:           no model call; reasoner {md.get('reasoner', 'human')}")
    if md.get("fallback"):
        lines.append(f"  Fallback:       {md['fallback']}")
    lines.append(f"  Integrity:      turn hash {str(md.get('turn_hash', ''))[:16]}... chained to the previous decision")
    lines.append(f"  Meko record:    conversation {t['conversation_id']}, message {t.get('message_id')}")
    return "\n".join(lines)


def lesson_report(ws: Workspace, prefix: str) -> None:
    """How has one approved lesson held up? Its text (collective memory), every version of its track record
    (Meko memory history) and every decision that cited it (SQL ledger rows that point at Meko messages)."""
    conv = "0" * 31 + "1"
    promoted = ws.meko.call("memory_get_all", agent_id="auditor", datapack_id=ws.datapack_id, conversation_id=conv,
                            promoted=True).get("promoted_memories") or []
    rows = ws.ledger.execute("SELECT lesson_id, source_incident, origin FROM it_lessons WHERE arm = ? ORDER BY source_incident",
                             (ws.arm,))
    hit = next((r for r in rows if r[0].startswith(prefix.split(":")[-1])), None)
    if not hit:
        raise SystemExit(f"No approved lesson starts with {prefix}. Known: " + ", ".join(r[0][:8] for r in rows))
    lid = f"learning:{hit[0]}"
    text = next((p.get("data") or p.get("memory") or "" for p in promoted if hit[0] in (p.get("id"), p.get("memory_id"))), "")
    say("auditor", f"lesson {lid[:17]} from {hit[1]} (proposed by {hit[2]}, approved by a human)")
    for ln in textwrap.wrap(text or "(text not listed among the 20 newest collective memories)", 110):
        print(f"    {ln}")
    tr = track_records(ws, [{"metadata": {"lesson_checks": [{"lesson": lid}]}}]).get(lid, [])
    say("auditor", f"track record: {len(tr)} version{'s' if len(tr) != 1 else ''} in Meko memory history")
    for h in history_lines(tr):
        print(f"    {h}")
    cited = ws.ledger.execute("SELECT incident_id, seq, agent, step, meko_message_id FROM it_decisions "
                              "WHERE arm = ? AND cites LIKE ? ORDER BY incident_id, seq", (ws.arm, f"%{hit[0]}%"))
    checks = ws.ledger.execute("SELECT incident_id, accepted, reason FROM it_lesson_checks WHERE arm = ? AND lesson_id = ? "
                               "ORDER BY incident_id", (ws.arm, hit[0]))
    say("auditor", f"{len(checks)} checks, {sum(c[1] for c in checks)} accepted; {len(cited)} decisions cite it (SQL ledger -> Meko message)")
    for inc, acc, reason in checks:
        print(f"    {inc}  {'ACCEPTED' if acc else 'rejected'}  {reason[:100]}")
    for inc, seq, agent, step, msg in cited:
        print(paint(f"    {inc} #{seq:<2} {agent:<11} {step:<17} message {msg[:12]}", "dim"))
