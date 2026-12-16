"""IncidentTrail command line.

  python -m incident_trail demo                 reset, seed, two incidents, review, report, replay
  python -m incident_trail seed                 create the datapack and load runbooks
  python -m incident_trail run INC-101 [--yes]  run the three agents on one incident
  python -m incident_trail learnings INC-101 [--approve]
  python -m incident_trail report               SQL ledger: steps, minutes, tokens per incident
  python -m incident_trail replay INC-101 [--html out.html]
  python -m incident_trail ask "why did we roll back checkout-api?"
  python -m incident_trail explain INC-101 6     plain-English account of one decision
  python -m incident_trail run INC-101 --resume  continue a stopped run from its Meko trace
  python -m incident_trail reset
"""

from __future__ import annotations

import argparse
import os

from .agents import Workspace, paint, review_learnings, run_incident, say
from .reasoner import make_reasoner
from .replay import ask, explain, load_trail, print_trail, verify_evidence, write_html


def make_approver(auto: bool, name: str):
    def approve(action: str):
        if auto:
            return True, f"{name} (--yes)"
        ans = input(paint(f"\n  APPROVAL NEEDED  {action}\n  approve? [y/N] ", "human")).strip().lower()
        return ans in ("y", "yes"), name
    return approve


def report(ws: Workspace) -> None:
    rows = ws.ledger.report()
    try:
        m = ws.meko.call("datapack_metrics", datapack_id=ws.datapack_id, conversation_id=ws.boot_conversation())
    except Exception:  # noqa: BLE001
        m = {}
    print()
    print(f"  {'incident':<9} {'service':<13} {'steps':>5} {'sim. min to mitigate':>21} {'tokens sent':>12} {'no-memory baseline':>19}  known pattern")
    for inc, svc, steps, mins, tok, base, known, _ in rows:
        print(f"  {inc:<9} {svc:<13} {steps:>5} {mins:>21} {tok:>12,} {base:>19,}  {'yes' if known else 'no'}")
    print(paint(f"  ledger: {ws.ledger.kind}. Minutes are simulated per step type; tokens are prompt size / 4.", "dim"))
    if m.get("context_efficiency"):
        e, rel, size = m["context_efficiency"], m.get("context_relevance") or {}, m.get("context_size") or {}
        print(f"  Meko datapack_metrics: {m.get('searches')} searches over a {size.get('tokens', 0):,}-token datapack; "
              f"Meko's estimate {e.get('tokens_sent', 0):,} tokens sent, {e.get('tokens_saved', 0):,} saved "
              f"({e.get('saved_pct')}%); relevance {rel.get('relevant_pct')}% high or mid")
    print()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="incident_trail", description="Multi-agent SRE copilot with a Meko decision trail")
    ap.add_argument("--model", choices=["rules", "claude"], default=os.environ.get("INCIDENT_TRAIL_REASONER", "rules"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed"); sub.add_parser("reset"); sub.add_parser("report")
    r = sub.add_parser("run"); r.add_argument("incident"); r.add_argument("--yes", action="store_true")
    r.add_argument("--resume", action="store_true", help="continue from the incident's Meko trace")
    r.add_argument("--approver", default="on-call engineer")
    l = sub.add_parser("learnings"); l.add_argument("incident"); l.add_argument("--approve", action="store_true")
    l.add_argument("--reviewer", default="on-call engineer")
    p = sub.add_parser("replay"); p.add_argument("incident"); p.add_argument("--html")
    q = sub.add_parser("ask"); q.add_argument("question")
    e = sub.add_parser("explain"); e.add_argument("incident"); e.add_argument("seq", type=int)
    d = sub.add_parser("demo"); d.add_argument("--approver", default="on-call engineer")
    a = ap.parse_args(argv)

    ws = Workspace()
    if a.cmd == "reset":
        ws.reset()
    elif a.cmd == "seed":
        ws.seed()
    elif a.cmd == "run":
        run_incident(ws, a.incident, make_reasoner(a.model), make_approver(a.yes, a.approver), resume=a.resume)
    elif a.cmd == "learnings":
        review_learnings(ws, a.incident, a.approve, a.reviewer)
    elif a.cmd == "report":
        report(ws)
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
        print(); run_incident(ws, "INC-101", reasoner, approver)
        print(); review_learnings(ws, "INC-101", True, a.approver + " (demo auto-approve)")
        print(); run_incident(ws, "INC-102", reasoner, approver)
        report(ws)
        print_trail(load_trail(ws, "INC-102"), verify_evidence(ws, load_trail(ws, "INC-102")))
    if ws.meko.calls:
        say("meko", paint(f"Meko tool calls this run: {len(ws.meko.calls)} ({len(set(ws.meko.calls))} distinct tools)", "dim"))


if __name__ == "__main__":
    main()
