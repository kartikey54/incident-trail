"""IncidentTrail command line.

  python3 -m incident_trail doctor                 check Meko, its context engine and the ledger (1-2 s)
  python3 -m incident_trail demo                   reset, seed, eight incidents, reviews, report
  python3 -m incident_trail benchmark [--runs 3]   A/B: the same eight incidents with and without promoted lessons
  python3 -m incident_trail seed                   create the datapack and load runbooks
  python3 -m incident_trail run INC-101 [--yes]    run the three agents on one incident
  python3 -m incident_trail run INC-101 --resume   continue a stopped run from its Meko trace
  python3 -m incident_trail learnings INC-101 [--approve all|ID...] [--reject ID...]
  python3 -m incident_trail report                 SQL ledger: steps, minutes, tokens per incident
  python3 -m incident_trail audit-sql              which human approved which change, joined to Meko message ids
  python3 -m incident_trail replay INC-101 [--html out.html]
  python3 -m incident_trail explain INC-103 3      plain-English account of one decision
  python3 -m incident_trail ask "why did we roll back payments-api?"
  python3 -m incident_trail lesson 47c8               how one approved lesson held up: history, checks, citations
  python3 -m incident_trail scores                 were the lesson checks right? (SQL over the ledger)
  python3 -m incident_trail extract INC-103        run Meko's own memory extractor and list its lesson candidates
  python3 -m incident_trail share                  two teams, two datapacks, one Meko project: team B reuses team A's lesson
  python3 -m incident_trail ingest alert.json [--logs f] [--metrics f] [--run --yes]
                                                   Alertmanager webhook payload -> incident file (and run it)
  python3 -m incident_trail receive --metrics-url URL --logs-cmd CMD [--run --yes]
                                                   live webhook receiver for Alertmanager (examples/live-alert)
  python3 -m incident_trail reset
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .agents import SEQUENCE, SetupError, Workspace, extracted_candidates, paint, review_learnings, run_incident, say
from .ingest import IngestError, ingest_file
from .ledger import AUDIT_SQL, Ledger
from .meko import Meko, MekoError
from .reasoner import make_reasoner
from .replay import ask, explain, history_lines, lesson_report, load_trail, print_trail, track_records, verify_evidence, write_html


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
def _meko_exe() -> str:
    return shutil.which("meko") or os.path.expanduser("~/.local/bin/meko")


def _real_start() -> str:
    real = os.path.realpath(_meko_exe())
    return f"`meko stop`, then `{real} start`" if real != _meko_exe() else "`meko stop`, then `meko start`"


def context_engine_hint() -> str:
    """Read `meko status` and say what is actually wrong with the context engine, and the fix."""
    try:
        out = subprocess.run([_meko_exe(), "status"], capture_output=True, text=True, timeout=20).stdout
    except Exception:  # noqa: BLE001
        out = ""
    line = " ".join(next((ln for ln in out.splitlines() if "Context engine" in ln), "").split())
    if "loading" in line:
        return f"Meko's context engine is still loading (`meko status`: {line[:160]}). Wait 20 seconds and run doctor again."
    if "isn't built in" in line or "no node binary" in line:
        return (f"Meko is running without its context engine (`meko status`: {line[:200]}). This happens when Meko is "
                f"started through the ~/.local/bin/meko link: it looks for the engine next to the link. Run {_real_start()}, "
                f"wait until `meko status` says 'Context engine ready', then run doctor again.")
    return (f"Meko could not store a memory, so its context engine is not working (`meko status`: {line[:200] or 'no answer'}). "
            f"Run {_real_start()}, and check `meko status` and `meko logs`.")


def doctor(quiet: bool = False) -> None:
    t0 = time.monotonic()
    out = (lambda *a: None) if quiet else (lambda msg: say("doctor", msg))
    try:
        meko = Meko(timeout=15)
        tools = meko.tools()
    except MekoError as exc:
        raise SetupError(f"Meko is not reachable ({str(exc)[:120]}). Start it with {_real_start().split(', then ')[-1]}.") from exc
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
            raise SetupError(context_engine_hint()) from exc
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
                raise SetupError("Meko did not index a one-line document in 30 s. " + context_engine_hint())
            time.sleep(0.3)
        out("memory, search and knowledge-base indexing work")
    finally:
        meko.call("datapack_delete", datapack_id=dp, conversation_id=boot)
    led = Ledger(home=Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail")))
    out(f"ledger: {led.kind} ({led.server})" + ("; SQLite fallback: set DATABASE_URL to use YugabyteDB, see README"
                                                 if led.kind == "sqlite" else ""))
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
    print(f"  {'incident':<9} {'service':<14} {'steps':>5} {'model calls':>11} {'tokens in':>10} {'wall s':>7} "
          f"{'illus. min':>10}  reused lesson       rejected")
    measured = False
    for inc, svc, steps, mins, tin, tout, known, rej, meas, model, fb, calls, wall in rows:
        measured = measured or bool(meas)
        print(f"  {inc:<9} {svc:<14} {steps:>5} {calls:>11} {tin:>10,} {wall or 0:>7.1f} {mins:>10}  {_short(known):<19} {rej:>8}")
    how = "measured by the model API" if measured else "prompt size / 4 (rule engine)"
    print(paint(f"  ledger: {ws.ledger.kind} ({ws.ledger.server}). Tokens: {how}. Wall seconds: measured. "
                f"Minutes: illustrative, a fixed cost per step type.", "dim"))
    if m.get("context_efficiency"):
        e, rel, size = m["context_efficiency"], m.get("context_relevance") or {}, m.get("context_size") or {}
        print(f"  Meko datapack_metrics: {m.get('searches')} searches over a {size.get('tokens', 0):,}-token datapack; "
              f"Meko's estimate {e.get('tokens_sent', 0):,} tokens sent, {e.get('tokens_saved', 0):,} saved "
              f"({e.get('saved_pct')}%) against sending the whole knowledge base; relevance {rel.get('relevant_pct')}% high or mid")
    scores(ws)
    if ws.fallbacks:
        print(paint(f"  fallbacks this run: {len(ws.fallbacks)} (each is recorded in its trace turn)", "dim"))
    print()


def scores(ws: Workspace) -> dict:
    """Were the lesson checks right? Scored in SQL against each incident's ground-truth cause (never shown to agents)."""
    sc = ws.ledger.lesson_scores()
    if not sc["checks"] and not sc["incidents"]:
        return sc
    print(f"  lesson checks: {sc['checks']} | correct accepts {sc['correct_accepts']} | correct rejects "
          f"{sc['correct_rejects']} | wrong accepts {sc['wrong_accepts']} | missed accepts {sc['missed_accepts']}")
    outs: dict[str, list[str]] = {}
    for r in sc["incidents"]:
        outs.setdefault(r["outcome"], []).append(r["incident"])
    print("  incidents: " + " | ".join(f"{k} {len(v)} ({', '.join(x[4:] for x in v)})" for k, v in outs.items())
          + f" | diagnosis right {sum(r['diagnosis_correct'] for r in sc['incidents'])}/{len(sc['incidents'])}")
    return sc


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


KINDS = {"INC-101": "first: deploy lowered DB_POOL_MAX", "INC-102": "repeat: Hikari config key",
         "INC-103": "look-alike: runaway batch query", "INC-104": "repeat: Python, new log text",
         "INC-105": "repeat: Go pgxpool, raw metrics", "INC-106": "look-alike: pool cut by hand, no deploy",
         "INC-107": "repeat of the INC-103 lesson", "INC-108": "look-alike: connection leak"}


def _arm_rows(ws: Workspace) -> list[dict]:
    return [dict(incident=r[0], service=r[1], steps=r[2], sim_minutes=r[3], tokens_in=r[4], tokens_out=r[5],
                 reused_lesson=r[6], lessons_rejected=r[7], tokens_measured=bool(r[8]), fallbacks=r[10],
                 model_calls=r[11], wall_seconds=r[12]) for r in ws.ledger.report()]


def benchmark(reasoner, approver_name: str, out_dir: Path | None, runs: int = 1) -> dict:
    """Fair A/B: same agents, runbooks, incidents and reasoner. The only difference is whether a human
    approved (promoted) the lessons. The control arm still writes and reads shared memory. Repeated `runs`
    times; the JSON keeps every run and the summary gives mean and range."""
    result = {"reasoner": reasoner.name, "model": reasoner.model, "incidents": SEQUENCE, "runs": []}
    for n in range(1, runs + 1):
        one = {"arms": {}, "scores": {}, "meko_metrics": {}}
        for arm, promote in (("memory", True), ("control", False)):
            say("meko", paint(f"=== run {n}/{runs}, arm: {arm} ({'lessons approved and promoted' if promote else 'lessons never promoted'}) ===", "human"))
            ws = Workspace(arm=arm)
            ws.reset()
            ws.seed()
            run_sequence(ws, reasoner, make_approver(True, approver_name), approver_name + " (benchmark auto-approve)", promote)
            one["arms"][arm] = _arm_rows(ws)
            sc = ws.ledger.lesson_scores()
            one["scores"][arm] = sc
            try:
                m = ws.meko.call("datapack_metrics", datapack_id=ws.datapack_id, conversation_id=ws.boot_conversation())
                one["meko_metrics"][arm] = {k: m.get(k) for k in ("searches", "context_size", "context_efficiency", "context_relevance")}
            except MekoError:
                pass
            result["ledger"] = f"{ws.ledger.kind} ({ws.ledger.server})"
            ws.reset()
        result["runs"].append(one)
    result["summary"] = summarize(result)
    print_benchmark(result)
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"benchmark-{reasoner.name}.json"
        path.write_text(json.dumps(result, indent=1) + "\n")
        say("meko", f"wrote {path}")
    return result


def _stat(xs: list[float]) -> dict:
    return {"mean": round(statistics.mean(xs), 1), "min": min(xs), "max": max(xs)}


def summarize(result: dict) -> dict:
    per: dict = {}
    for inc in SEQUENCE:
        row = {"what": KINDS.get(inc, "")}
        for arm in ("memory", "control"):
            rs = [next(r for r in run["arms"][arm] if r["incident"] == inc) for run in result["runs"]]
            row[arm] = {k: _stat([r[k] for r in rs]) for k in ("tokens_in", "model_calls", "wall_seconds", "steps", "sim_minutes")}
            row[arm]["reused_lesson"] = [bool(r["reused_lesson"]) for r in rs]
        row["outcome"] = [next(x["outcome"] for x in run["scores"]["memory"]["incidents"] if x["incident"] == inc)
                          for run in result["runs"]]
        per[inc] = row
    tot = {}
    for arm in ("memory", "control"):
        tot[arm] = {k: _stat([sum(r[k] for r in run["arms"][arm]) for run in result["runs"]])
                    for k in ("tokens_in", "model_calls", "wall_seconds", "sim_minutes")}
    checks = {k: [run["scores"]["memory"][k] for run in result["runs"]]
              for k in ("checks", "correct_accepts", "correct_rejects", "wrong_accepts", "missed_accepts")}
    repeats = [i for i in SEQUENCE if "repeat" in KINDS.get(i, "")]
    rep = {arm: _stat([sum(r["tokens_in"] for r in run["arms"][arm] if r["incident"] in repeats) for run in result["runs"]])
           for arm in ("memory", "control")}
    return {"incidents": per, "totals": tot, "lesson_checks": checks, "repeat_incidents": repeats, "repeat_tokens": rep,
            "runs": len(result["runs"])}


def _rng(st: dict, fmt: str = "{:,.0f}") -> str:
    m = fmt.format(st["mean"])
    return m if st["min"] == st["max"] else f"{m} ({fmt.format(st['min'])}-{fmt.format(st['max'])})"


def print_benchmark(result: dict) -> None:
    s = result["summary"]
    print()
    print(f"  {s['runs']} run(s) per arm; mean (min-max). with = lessons promoted, ctrl = never promoted")
    print(f"  {'incident':<9} {'what it is':<38} {'model tokens in, with / ctrl':>47} {'model calls':>12} {'wall s':>13}  outcome")
    for inc, r in s["incidents"].items():
        w, c = r["memory"], r["control"]
        print(f"  {inc:<9} {r['what']:<38} {_rng(w['tokens_in']):>22} / {_rng(c['tokens_in']):<22} "
              f"{w['model_calls']['mean']:>5.0f} / {c['model_calls']['mean']:<4.0f} "
              f"{w['wall_seconds']['mean']:>5.1f} / {c['wall_seconds']['mean']:<5.1f}  {', '.join(sorted(set(r['outcome'])))}")
    t = s["totals"]
    print(f"  {'total':<9} {'':<38} {_rng(t['memory']['tokens_in']):>22} / {_rng(t['control']['tokens_in']):<22} "
          f"{t['memory']['model_calls']['mean']:>5.0f} / {t['control']['model_calls']['mean']:<4.0f} "
          f"{t['memory']['wall_seconds']['mean']:>5.1f} / {t['control']['wall_seconds']['mean']:<5.1f}")
    rp = s["repeat_tokens"]
    cut = 100 * (1 - rp["memory"]["mean"] / rp["control"]["mean"]) if rp["control"]["mean"] else 0
    print(f"  repeats ({', '.join(x[4:] for x in s['repeat_incidents'])}): {rp['memory']['mean']:,.0f} vs "
          f"{rp['control']['mean']:,.0f} model input tokens ({cut:.0f}% fewer with lessons)")
    lc = s["lesson_checks"]
    print(f"  lesson checks per run: {lc['checks']}; correct accepts {lc['correct_accepts']}, correct rejects "
          f"{lc['correct_rejects']}, wrong accepts {lc['wrong_accepts']}, missed accepts {lc['missed_accepts']}")
    measured = any(r["tokens_measured"] for run in result["runs"] for r in run["arms"]["memory"])
    print(paint(f"  reasoner {result['reasoner']} ({result['model']}); tokens {'measured by the model API' if measured else 'prompt size / 4'}; "
                f"wall seconds measured; ledger {result.get('ledger')}", "dim"))


SHARE_PROJECT = "IncidentTrail SRE"
SHARE_TEAMS = (("team-payments", True, ["INC-101"]),       # learns the pool lesson, a human approves it
               ("team-storefront", True, ["INC-102", "INC-106"]),  # same project: reads team-payments' lessons
               ("team-isolated", False, ["INC-102", "INC-106"]))   # same incidents, datapack not in the project


def _lesson_team(text: str, own: str) -> str:
    return text.split(")", 1)[0].replace("(approved by ", "") if text.startswith("(approved by ") else own


def share(reasoner, approver_name: str, out_dir: Path | None) -> dict:
    """Shared memory across teams. Each team has its own Meko datapack and agents. Datapacks filed in one Meko
    project read each other's approved lessons; a datapack outside it does not. Same incidents, same reasoner."""
    probe = Workspace(arm="team-payments")
    old = probe.find_project(SHARE_PROJECT)
    if old:
        probe.meko.call("project_delete", conversation_id=probe.boot_conversation(), project_id=old.get("project_id", old.get("id")))
    result = {"reasoner": reasoner.name, "model": reasoner.model, "project": SHARE_PROJECT, "teams": {}}
    spaces = []
    for team, in_project, incidents in SHARE_TEAMS:
        say("meko", paint(f"=== {team}: own datapack, {'filed in' if in_project else 'NOT in'} Meko project '{SHARE_PROJECT}' ===", "human"))
        ws = Workspace(arm=team)
        ws.reset(); ws.seed()
        if in_project:
            ws.join_project(SHARE_PROJECT)
        say("meko", f"{team} reads approved lessons from: {', '.join(n for n, _ in ws.shared_datapacks) or 'its own datapack only'}")
        rows = []
        for inc in incidents:
            print()
            run = run_incident(ws, inc, reasoner, make_approver(True, approver_name))
            if not run.known_pattern and team == "team-payments":
                print(); review_learnings(ws, inc, True, approver_name + " (share demo auto-approve)")
            checks = [{"lesson": c["lesson"], "accepted": bool(c.get("match")),
                       "from": _lesson_team(run.lesson_texts.get(c["lesson"], ""), team)}
                      for c in run.lesson_checks]
            rows.append({"incident": inc, "kind": KINDS.get(inc, ""), "reused_lesson": run.known_pattern,
                         "lesson_checks": checks, "steps": run.steps, "model_tokens_in": run.tokens,
                         "cause_found": run.cause_type, "truth": (run.incident.get("truth") or {}).get("cause_type")})
        result["teams"][team] = {"datapack_id": ws.datapack_id, "in_project": in_project,
                                 "reads_from": [n for n, _ in ws.shared_datapacks], "incidents": rows}
        spaces.append(ws)
    # what team-payments learned from the other team's checks: its lesson's track record, from Meko memory history
    owner = spaces[0]
    conv = owner.boot_conversation()
    hits = owner.meko.call("memory_search", query="track record", datapack_id=owner.datapack_id, conversation_id=conv,
                           agent_id="postmortem-agent", filters=json.dumps({"kind": "track_record"}), limit=5).get("results") or []
    result["owner_track_records"] = []
    for h in hits:
        hist = owner.meko.memory_history(h["id"], owner.datapack_id)
        result["owner_track_records"].append({"memory_id": h["id"], "text": h["memory"],
                                              "history": history_lines(hist)})
        print()
        say("auditor", f"team-payments' own datapack now holds what the other team found (Meko memory history of {h['id'][:8]}):")
        for ln in history_lines(hist):
            print(f"      {ln}")
    pid = (probe.find_project(SHARE_PROJECT) or {})
    pid = pid.get("project_id", pid.get("id"))
    if pid:
        st = probe.meko.call("project_stats", conversation_id=probe.boot_conversation(), project_id=pid)
        result["project_stats"] = st
    print()
    say("auditor", "same incidents, two teams: one inside the Meko project, one outside")
    print(f"  {'team':16} {'incident':9} {'reused lesson':16} {'steps':>5} {'tokens in':>9}  lesson checks")
    for team, t in result["teams"].items():
        for r in t["incidents"]:
            ch = "; ".join(f"{c['lesson'].split(':')[-1][:8]} {'ACCEPTED' if c['accepted'] else 'rejected'}" for c in r["lesson_checks"]) or "-"
            print(f"  {team:16} {r['incident']:9} {(r['reused_lesson'] or '-')[:16]:16} {r['steps']:>5} {r['model_tokens_in']:>9}  {ch}")
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"share-{reasoner.name}.json"
        path.write_text(json.dumps(result, indent=1, default=str) + "\n")
        say("meko", f"wrote {path}")
    return result


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="incident_trail", description="Multi-agent SRE copilot with a Meko decision trail")
    ap.add_argument("--model", choices=["rules", "claude"], default=os.environ.get("INCIDENT_TRAIL_REASONER", "rules"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "reset", "report", "doctor", "audit-sql", "scores"):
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
    sub.add_parser("lesson").add_argument("lesson", help="id prefix of an approved lesson")
    sub.add_parser("extract").add_argument("incident")
    b = sub.add_parser("benchmark"); b.add_argument("--approver", default="on-call engineer")
    b.add_argument("--runs", type=int, default=1, help="repeat the whole A/B this many times")
    b.add_argument("--out", default=".incident-trail", help="folder for benchmark-<reasoner>.json (the recorded ones are in docs/)")
    sh = sub.add_parser("share"); sh.add_argument("--approver", default="on-call engineer")
    sh.add_argument("--out", default=".incident-trail", help="folder for share-<reasoner>.json (the recorded ones are in docs/)")
    ig = sub.add_parser("ingest", help="turn an Alertmanager webhook payload (file or -) into an incident file")
    ig.add_argument("payload"); ig.add_argument("--id"); ig.add_argument("--service")
    ig.add_argument("--logs", help="text file of log lines around the page (Alertmanager does not carry logs)")
    ig.add_argument("--metrics", help="a Prometheus text scrape to attach")
    ig.add_argument("--deploys", help="JSON list of recent deploys, same shape as the bundled incidents")
    ig.add_argument("--out", help="folder for the incident file (default: first INCIDENT_TRAIL_INCIDENTS folder, "
                                  "else .incident-trail/incoming)")
    ig.add_argument("--run", action="store_true", help="run the three agents on it right away")
    ig.add_argument("--yes", action="store_true"); ig.add_argument("--approver", default="on-call engineer")
    rc = sub.add_parser("receive", help="listen for Alertmanager webhooks; each firing one becomes an incident, "
                                        "with the service's scrape and logs taken when it arrived")
    rc.add_argument("--host", default="127.0.0.1"); rc.add_argument("--port", type=int, default=9095)
    rc.add_argument("--metrics-url", action="append", default=[], help="Prometheus text endpoint to scrape (repeatable)")
    rc.add_argument("--logs-cmd", help="command that prints the service's recent log lines")
    rc.add_argument("--log-lines", type=int, default=60, help="keep this many last log lines (default 60)")
    rc.add_argument("--service", help="service name when the alerts carry no service label")
    rc.add_argument("--out", help="folder for webhooks, scrapes, logs and incident files (default .incident-trail/incoming)")
    rc.add_argument("--once", action="store_true", help="exit after the first firing notification")
    rc.add_argument("--timeout", type=float, default=0, help="with --once: give up after this many seconds (0 = never)")
    rc.add_argument("--run", action="store_true", help="run the three agents on each incident")
    rc.add_argument("--yes", action="store_true"); rc.add_argument("--approver", default="on-call engineer")
    a = ap.parse_args(argv)

    try:
        _dispatch(a)
    except IngestError as exc:
        print(paint(f"\nIncidentTrail ingest refused the payload: {exc}", "bad"), file=sys.stderr)
        raise SystemExit(2)
    except (SetupError, MekoError, RuntimeError) as exc:
        print(paint(f"\nIncidentTrail stopped: {exc}", "bad"), file=sys.stderr)
        if isinstance(exc, MekoError):
            print("Run `python3 -m incident_trail doctor` to check Meko.", file=sys.stderr)
        raise SystemExit(2)


def ingest(a) -> str:
    extra = [d for d in os.environ.get("INCIDENT_TRAIL_INCIDENTS", "").split(os.pathsep) if d]
    out = Path(a.out or (extra[0] if extra else Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail")) / "incoming")).expanduser()
    deploys = json.loads(Path(a.deploys).read_text()) if a.deploys else None
    dest = ingest_file(a.payload, out, incident_id=a.id, service=a.service, deploys=deploys,
                       logs=Path(a.logs).read_text().splitlines() if a.logs else None,
                       metrics_text=Path(a.metrics).read_text() if a.metrics else None)
    inc = json.loads(dest.read_text())
    say("meko", f"wrote {dest}: {inc['id']} on {inc['service']}, {len(inc['alerts'])} firing alert(s), "
                f"{len(inc['logs'])} log line(s), opened {inc['opened_at']}")
    if str(out) not in os.environ.get("INCIDENT_TRAIL_INCIDENTS", "").split(os.pathsep):
        os.environ["INCIDENT_TRAIL_INCIDENTS"] = os.pathsep.join([*extra, str(out)])
        if not a.run:
            say("meko", f"to run it later: INCIDENT_TRAIL_INCIDENTS={out} python3 -m incident_trail run {inc['id']}")
    return inc["id"]


def receive(a) -> None:
    import queue
    import threading
    from .receive import handle, make_server
    out = Path(a.out or Path(os.environ.get("INCIDENT_TRAIL_HOME", ".incident-trail")) / "incoming").expanduser()
    extra = [d for d in os.environ.get("INCIDENT_TRAIL_INCIDENTS", "").split(os.pathsep) if d]
    if str(out) not in extra:
        os.environ["INCIDENT_TRAIL_INCIDENTS"] = os.pathsep.join([*extra, str(out)])
    inbox: "queue.Queue[dict]" = queue.Queue()
    srv = make_server(a.host, a.port, inbox, log=lambda m: say("receiver", m))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    say("receiver", f"listening on http://{a.host}:{a.port}/ for Alertmanager webhooks; evidence goes to {out}")
    deadline = time.time() + a.timeout if a.once and a.timeout else None
    try:
        while True:
            try:
                item = inbox.get(timeout=max(0.1, deadline - time.time()) if deadline else None)
            except queue.Empty:
                raise RuntimeError(f"no firing Alertmanager notification within {a.timeout:.0f} s")
            alerts = [x["labels"].get("alertname", "alert") for x in item["payload"]["alerts"] if x.get("status") == "firing"]
            say("receiver", f"webhook from Alertmanager at {item['received_at']}: firing {', '.join(alerts)}")
            try:
                dest = handle(item, out, a.metrics_url, a.logs_cmd, a.log_lines, a.service)
            except IngestError as exc:
                say("receiver", f"refused: {exc}")
                if a.once:
                    raise
                continue
            inc = json.loads(dest.read_text())
            say("receiver", f"wrote {dest}: {inc['id']} on {inc['service']}, {len(inc['alerts'])} firing alert(s), "
                            f"{len(inc['logs'])} log line(s), scrape {'attached' if inc.get('metrics_text') else 'none'}")
            if a.run:
                run_incident(Workspace(), inc["id"], make_reasoner(a.model), make_approver(a.yes, a.approver))
            if a.once:
                return
    finally:
        srv.shutdown()


def _dispatch(a) -> None:
    if a.cmd == "receive":
        receive(a)
        return
    if a.cmd == "ingest":
        inc_id = ingest(a)
        if not a.run:
            return
        a = argparse.Namespace(**{**vars(a), "cmd": "run", "incident": inc_id, "resume": False})
    if a.cmd == "doctor":
        doctor()
        return
    if a.cmd in ("demo", "benchmark", "share"):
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
    elif a.cmd == "scores":
        scores(ws)
    elif a.cmd == "lesson":
        lesson_report(ws, a.lesson)
    elif a.cmd == "extract":
        say("meko", "running Meko's memory extractor (`meko memory-extractor run`; it must be on: "
                    "`meko memory-extractor use claude`)")
        done = subprocess.run([_meko_exe(), "memory-extractor", "run"], capture_output=True, text=True, timeout=600)
        say("meko", (done.stdout or done.stderr).strip().splitlines()[-1] if (done.stdout or done.stderr).strip() else "no output")
        cands = extracted_candidates(ws, a.incident)
        say("human", f"{len(cands)} lesson candidates Meko extracted from {a.incident}'s trace; review them with "
                     f"`learnings {a.incident} --approve <id> --reject <id>`")
        for c in cands:
            print(f"  {c['id'][:8]}  from {c['agent']} message {c['message_id'][:8]}: {c['memory'][:150]}")
    elif a.cmd == "replay":
        turns = load_trail(ws, a.incident)
        checks = verify_evidence(ws, turns)
        print_trail(turns, checks)
        if a.html:
            write_html(turns, checks, a.incident, a.html, track_records(ws, turns))
            say("meko", f"wrote {a.html}")
    elif a.cmd == "explain":
        turns = load_trail(ws, a.incident)
        print(explain(turns, a.seq, verify_evidence(ws, turns), track_records(ws, turns)))
    elif a.cmd == "ask":
        ask(ws, a.question)
    elif a.cmd == "demo":
        reasoner, approver = make_reasoner(a.model), make_approver(True, a.approver)
        ws.reset(); ws.seed()
        run_sequence(ws, reasoner, approver, a.approver + " (demo auto-approve)", promote=True)
        report(ws)
        turns = load_trail(ws, "INC-106")
        seq = next(((t.get("metadata") or {}).get("seq") for t in turns
                    if (t.get("metadata") or {}).get("step") == "match_lessons"), None)
        if seq:
            say("auditor", "why did triage NOT reuse the pool lesson on INC-106?")
            print(explain(turns, seq, verify_evidence(ws, turns), track_records(ws, turns)))
            print()
    elif a.cmd == "share":
        share(make_reasoner(a.model), a.approver, Path(a.out) if a.out else None)
    elif a.cmd == "benchmark":
        benchmark(make_reasoner(a.model), a.approver, Path(a.out) if a.out else None, a.runs)
    if ws.meko.calls:
        say("meko", paint(f"Meko tool calls this run: {len(ws.meko.calls)} ({len(set(ws.meko.calls))} distinct tools)", "dim"))


if __name__ == "__main__":
    main()
