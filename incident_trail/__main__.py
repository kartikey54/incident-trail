"""IncidentTrail command line.

  python3 -m incident_trail doctor                 check Meko, its context engine and the ledger (5 s)
  python3 -m incident_trail demo                   reset, seed, four incidents, reviews, report
  python3 -m incident_trail benchmark              A/B: the same four incidents with and without promoted lessons
  python3 -m incident_trail seed                   create the datapack and load runbooks
  python3 -m incident_trail run INC-101 [--yes]    run the three agents on one incident
  python3 -m incident_trail run INC-101 --resume   continue a stopped run from its Meko trace
  python3 -m incident_trail learnings INC-101 [--approve all|ID...] [--reject ID...]
  python3 -m incident_trail report                 SQL ledger: steps, minutes, tokens per incident
  python3 -m incident_trail audit-sql              which human approved which change, joined to Meko message ids
  python3 -m incident_trail replay INC-101 [--html out.html]
  python3 -m incident_trail explain INC-103 3      plain-English account of one decision
  python3 -m incident_trail ask "why did we roll back payments-api?"
  python3 -m incident_trail reset
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from .agents import SEQUENCE, SetupError, Workspace, paint, review_learnings, run_incident, say
from .ledger import AUDIT_SQL, Ledger
from .meko import Meko, MekoError
from .reasoner import make_reasoner
from .replay import ask, explain, load_trail, print_trail, verify_evidence, write_html


def make_approver(auto: bool, name: str):
    def approve(action: str):
        if auto:
            return True, f"{name} (--yes)"
        ans = input(paint(f"\n  APPROVAL NEEDED  {action}\n  approve? [y/N] ", "human")).strip().lower()
        return ans in ("y", "yes"), name
    return approve


# --------------------------------------------------------------------------- #
# doctor: fail fast, in one sentence, before a long run
# --------------------------------------------------------------------------- #
def doctor(quiet: bool = False) -> None:
    t0 = time.monotonic()
    out = (lambda *a: None) if quiet else (lambda msg: say("doctor", msg))
    try:
        meko = Meko(timeout=15)
        tools = meko.tools()
    except MekoError as exc:
        raise SetupError(f"Meko is not reachable ({str(exc)[:120]}). Start it with `meko start`.") from exc
    out(f"Meko reachable at {meko.url}, {len(tools)} tools")
    need = {"context_search", "memory_add", "memory_search", "memory_promote", "artifact_put",
            "conversation_add_message", "knowledgebase_upload_file"}
    missing = need - set(tools)
    if missing:
        raise SetupError(f"This Meko does not offer {', '.join(sorted(missing))}. Update it with `meko update`.")
    boot = "0" * 31 + "1"
    name = "incident-trail-doctor"
    for dp in meko.call("datapack_list", query=name, conversation_id=boot):
        if dp.get("datapack_name") == name:
            meko.call("datapack_delete", datapack_id=dp["datapack_id"], conversation_id=boot)
    dp = meko.call("datapack_create", name=name, conversation_id=boot)["datapack_id"]
    try:
        conv = meko.call("conversation_create", agent_id="doctor", datapack_id=dp, title="doctor")["id"]
        a = dict(agent_id="doctor", datapack_id=dp, conversation_id=conv)
        try:
            meko.call("memory_add", text="doctor check: payments-api uses a connection pool", **a)
        except MekoError as exc:
            raise SetupError("Meko could not store a memory, so its context engine is not running. Stop Meko and "
                             "start it with `meko start` (not `meko serve`), then check that `meko status` says "
                             "'Context engine ready'.") from exc
        hits = meko.call("memory_search", query="payments-api connection pool", **a).get("results", [])
        if not hits:
            raise SetupError("Meko stored a memory but search did not find it. Check `meko status` and `meko logs`.")
        tmp = Path(tempfile.mkdtemp()) / "doctor.md"
        tmp.write_text("# Doctor\nThe doctor runbook says hello.\n")
        rep = meko.call("knowledgebase_upload_file", path=str(tmp), **a)
        key = rep.get("document_key")
        deadline = time.monotonic() + 30
        while key:
            st = meko.call("knowledgebase_document_status", document_key=key, **a)
            status = str((st.get("document") or {}).get("status") or st.get("state", "")).upper()
            if status in ("COMPLETED", "INDEXED", "READY", "DONE"):
                break
            if status == "FAILED" or time.monotonic() > deadline:
                raise SetupError("Meko did not index a one-line document in 30 s. Check `meko status` "
                                 "(it should say 'Context engine ready').")
            time.sleep(0.3)
        out("memory, search and knowledge-base indexing work")
    finally:
        meko.call("datapack_delete", datapack_id=dp, conversation_id=boot)
    led = Ledger(home=Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail")))
    out(f"ledger: {led.kind} ({led.server})")
    out(f"all checks passed in {time.monotonic() - t0:.1f} s")


# --------------------------------------------------------------------------- #
# reports
# --------------------------------------------------------------------------- #
def _short(ref: str | None) -> str:
    if not ref or ref == "-":
        return "-"
    kind, _, rest = ref.partition(":")
    return f"{kind}:{rest[:8]}"


def report(ws: Workspace) -> None:
    rows = ws.ledger.report()
    try:
        m = ws.meko.call("datapack_metrics", datapack_id=ws.datapack_id, conversation_id=ws.boot_conversation())
    except MekoError:
        m = {}
    print()
    print(f"  {'incident':<9} {'service':<14} {'steps':>5} {'sim. min to mitigate':>21} {'model tokens in':>16}  reused lesson       rejected")
    measured = False
    for inc, svc, steps, mins, tin, tout, known, rej, meas, model, fb in rows:
        measured = measured or bool(meas)
        print(f"  {inc:<9} {svc:<14} {steps:>5} {mins:>21} {tin:>16,}  {_short(known):<19} {rej:>8}")
    how = "measured by the model API" if measured else "prompt size / 4 (rule engine)"
    print(paint(f"  ledger: {ws.ledger.kind} ({ws.ledger.server}). Minutes are simulated per step type; tokens: {how}.", "dim"))
    if m.get("context_efficiency"):
        e, rel, size = m["context_efficiency"], m.get("context_relevance") or {}, m.get("context_size") or {}
        print(f"  Meko datapack_metrics: {m.get('searches')} searches over a {size.get('tokens', 0):,}-token datapack; "
              f"Meko's estimate {e.get('tokens_sent', 0):,} tokens sent, {e.get('tokens_saved', 0):,} saved "
              f"({e.get('saved_pct')}%) against sending the whole knowledge base; relevance {rel.get('relevant_pct')}% high or mid")
    if ws.fallbacks:
        print(paint(f"  fallbacks this run: {len(ws.fallbacks)} (each is recorded in its trace turn)", "dim"))
    print()


def audit_sql(ws: Workspace) -> None:
    print(paint(AUDIT_SQL.replace("?", f"'{ws.arm}'"), "dim"))
    print()
    for inc, svc, approval, mins, tin, lesson, plan, plan_msg, appr_msg in ws.ledger.audit():
        print(f"  {inc}  {svc:<14} {approval}")
        print(f"           plan: {plan[:100]}")
        print(paint(f"           {mins} sim. min, {tin:,} model tokens, reused lesson {_short(lesson)}; "
                    f"Meko messages: plan {plan_msg[:8]}, approval {appr_msg[:8]}", "dim"))
    print(paint(f"  ({ws.ledger.kind}: {ws.ledger.server})", "dim"))


def run_sequence(ws: Workspace, reasoner, approver, reviewer: str, promote: bool) -> list:
    runs = []
    for inc in SEQUENCE:
        print()
        run = run_incident(ws, inc, reasoner, approver)
        runs.append(run)
        if promote and not run.known_pattern:
            print()
            review_learnings(ws, inc, True, reviewer)
    return runs


def benchmark(reasoner, approver_name: str, out_dir: Path | None) -> dict:
    """Fair A/B: same agents, runbooks, incidents and reasoner. The only difference is whether a human
    approved (promoted) the lessons. The control arm still writes and reads shared memory."""
    result = {"reasoner": reasoner.name, "model": reasoner.model, "incidents": SEQUENCE, "arms": {}}
    for arm, promote in (("memory", True), ("control", False)):
        say("meko", paint(f"=== arm: {arm} ({'lessons approved and promoted' if promote else 'lessons never promoted'}) ===", "human"))
        ws = Workspace(arm=arm)
        ws.reset()
        ws.seed()
        run_sequence(ws, reasoner, make_approver(True, approver_name), approver_name + " (benchmark auto-approve)", promote)
        rows = ws.ledger.report()
        result["arms"][arm] = [dict(incident=r[0], service=r[1], steps=r[2], sim_minutes=r[3], tokens_in=r[4],
                                    tokens_out=r[5], reused_lesson=r[6], lessons_rejected=r[7],
                                    tokens_measured=bool(r[8]), fallbacks=r[10]) for r in rows]
        result["ledger"] = f"{ws.ledger.kind} ({ws.ledger.server})"
        ws.reset()
    print()
    print(f"  {'incident':<9} {'what it is':<34} {'steps':>11} {'sim. min':>11} {'model tokens in':>19}  lesson reused")
    print(f"  {'':<9} {'':<34} {'with / ctrl':>11} {'with / ctrl':>11} {'with / ctrl':>19}")
    kinds = {"INC-101": "first time: pool lowered by deploy", "INC-102": "repeat, other service + config key",
             "INC-103": "look-alike: pool errors, DB cause", "INC-104": "repeat, Python stack, new log text"}
    tot = {"memory": [0, 0, 0], "control": [0, 0, 0]}
    for a, b in zip(result["arms"]["memory"], result["arms"]["control"]):
        for arm, r in (("memory", a), ("control", b)):
            tot[arm][0] += r["steps"]; tot[arm][1] += r["sim_minutes"]; tot[arm][2] += r["tokens_in"]
        lesson = _short(a["reused_lesson"]) if a["reused_lesson"] else ("none (rejected " + str(a["lessons_rejected"]) + ")" if a["lessons_rejected"] else "none")
        print(f"  {a['incident']:<9} {kinds.get(a['incident'], ''):<34} {a['steps']:>5} / {b['steps']:<4} "
              f"{a['sim_minutes']:>5} / {b['sim_minutes']:<4} {a['tokens_in']:>9,} / {b['tokens_in']:<7,}  {lesson}")
    print(f"  {'total':<9} {'':<34} {tot['memory'][0]:>5} / {tot['control'][0]:<4} {tot['memory'][1]:>5} / {tot['control'][1]:<4} "
          f"{tot['memory'][2]:>9,} / {tot['control'][2]:<7,}")
    result["totals"] = tot
    measured = any(r["tokens_measured"] for r in result["arms"]["memory"])
    print(paint(f"  reasoner {reasoner.name} ({reasoner.model}); tokens {'measured by the model API' if measured else 'prompt size / 4'}; "
                f"minutes simulated per step type; ledger {result.get('ledger')}", "dim"))
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"benchmark-{reasoner.name}.json"
        path.write_text(json.dumps(result, indent=1) + "\n")
        say("meko", f"wrote {path}")
    return result


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="incident_trail", description="Multi-agent SRE copilot with a Meko decision trail")
    ap.add_argument("--model", choices=["rules", "claude"], default=os.environ.get("INCIDENT_TRAIL_REASONER", "rules"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "reset", "report", "doctor", "audit-sql"):
        sub.add_parser(name)
    r = sub.add_parser("run"); r.add_argument("incident"); r.add_argument("--yes", action="store_true")
    r.add_argument("--resume", action="store_true", help="continue from the incident's Meko trace")
    r.add_argument("--approver", default="on-call engineer")
    l = sub.add_parser("learnings"); l.add_argument("incident")
    l.add_argument("--approve", nargs="*", help="'all' or lesson id prefixes; no value means all")
    l.add_argument("--reject", nargs="*", default=[], help="lesson id prefixes to keep out of team knowledge")
    l.add_argument("--reviewer", default="on-call engineer")
    p = sub.add_parser("replay"); p.add_argument("incident"); p.add_argument("--html")
    q = sub.add_parser("ask"); q.add_argument("question")
    e = sub.add_parser("explain"); e.add_argument("incident"); e.add_argument("seq", type=int)
    d = sub.add_parser("demo"); d.add_argument("--approver", default="on-call engineer")
    b = sub.add_parser("benchmark"); b.add_argument("--approver", default="on-call engineer")
    b.add_argument("--out", default="docs", help="folder for benchmark-<reasoner>.json")
    a = ap.parse_args(argv)

    try:
        _dispatch(a)
    except (SetupError, MekoError, RuntimeError) as exc:
        print(paint(f"\nIncidentTrail stopped: {exc}", "bad"), file=sys.stderr)
        if isinstance(exc, MekoError):
            print("Run `python3 -m incident_trail doctor` to check Meko.", file=sys.stderr)
        raise SystemExit(2)


def _dispatch(a) -> None:
    if a.cmd == "doctor":
        doctor()
        return
    if a.cmd in ("demo", "benchmark"):
        doctor(quiet=True)
    ws = Workspace()
    if a.cmd == "reset":
        ws.reset()
    elif a.cmd == "seed":
        ws.seed()
    elif a.cmd == "run":
        run_incident(ws, a.incident, make_reasoner(a.model), make_approver(a.yes, a.approver), resume=a.resume)
    elif a.cmd == "learnings":
        approve = False if a.approve is None else ("all" if not a.approve or a.approve == ["all"] else a.approve)
        review_learnings(ws, a.incident, approve, a.reviewer, tuple(a.reject))
    elif a.cmd == "report":
        report(ws)
    elif a.cmd == "audit-sql":
        audit_sql(ws)
    elif a.cmd == "replay":
        turns = load_trail(ws, a.incident)
        checks = verify_evidence(ws, turns)
        print_trail(turns, checks)
        if a.html:
            write_html(turns, checks, a.incident, a.html)
            say("meko", f"wrote {a.html}")
    elif a.cmd == "explain":
        turns = load_trail(ws, a.incident)
        print(explain(turns, a.seq, verify_evidence(ws, turns)))
    elif a.cmd == "ask":
        ask(ws, a.question)
    elif a.cmd == "demo":
        reasoner, approver = make_reasoner(a.model), make_approver(True, a.approver)
        ws.reset(); ws.seed()
        run_sequence(ws, reasoner, approver, a.approver + " (demo auto-approve)", promote=True)
        report(ws)
        turns = load_trail(ws, "INC-103")
        seq = next(((t.get("metadata") or {}).get("seq") for t in turns
                    if (t.get("metadata") or {}).get("step") == "match_lessons"), None)
        if seq:
            say("auditor", "why did triage NOT reuse the pool lesson on INC-103?")
            print(explain(turns, seq, verify_evidence(ws, turns)))
            print()
    elif a.cmd == "benchmark":
        benchmark(make_reasoner(a.model), a.approver, Path(a.out) if a.out else None)
    if ws.meko.calls:
        say("meko", paint(f"Meko tool calls this run: {len(ws.meko.calls)} ({len(set(ws.meko.calls))} distinct tools)", "dim"))


if __name__ == "__main__":
    main()
