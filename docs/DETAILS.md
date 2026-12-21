# IncidentTrail: details

The long outputs, tables and reference moved out of the [README](../README.md).

## Full `explain INC-106 4` output

```
$ python3 -m incident_trail explain INC-106 4
Decision #4 of INC-106: the triage agent checked each approved team lesson against the evidence.

  It was given:   2 approved lessons + detected signals: db_healthy, no_recent_deploy,
                  pool_lowered_outside_deploy, pool_saturated, pool_timeouts_in_logs
  It decided:     no approved lesson matches this incident
  Because:        A lesson is reused only when every part of its pattern is present. A near-miss is
                  rejected and the reason is recorded.
  It relied on:
    - approved team lesson (learning:be2e417e-ec): When 5xx spikes minutes after a deploy, logs show 'timeout acquiring connection from pool' with active=max, and the DB is healthy (low CPU, no lock wa...
    - approved team lesson (learning:89cedb4a-1d): When 5xx and pool timeouts (active=max) coincide with high DB CPU, lock waits and a long-running query, with no meaningful recent change (only a LOG_L...
  Lesson check:   learning:be2e417e-ec REJECTED: db_healthy, pool_saturated and
                  pool_timeouts_in_logs agree, but the pool was lowered by a manual kubectl change
                  (chg-5521) 13 minutes before the alert rather than by a deploy, and the only
                  deploy (v4.2.0) was two days earlier and changed LABEL_PRINTER_V2, so
                  pool_lowered_by_deploy and recent_deploy are missing.
    its track record when checked (Meko memory history):
      v1 ADD 2026-12-17T04:13:48: INC-102 (payments-api) held
      v2 UPDATE 2026-12-17T04:14:11: INC-103 (orders-api) did not fit, lacks db_healthy, pool_lowered_by_deploy, recent_deploy
      v3 UPDATE 2026-12-17T04:14:29: INC-104 (inventory-api) held
      v4 UPDATE 2026-12-17T04:14:50: INC-105 (search-api) held
  Lesson check:   learning:89cedb4a-1d REJECTED: pool_saturated, pool_timeouts_in_logs and
                  no_recent_deploy agree, but the DB is healthy (pg_cpu 19%, 0 lock waits) so
                  db_saturated and long_running_query are absent, and the cause is a manual pool
                  reduction from 40 to 4.
    its track record when checked (Meko memory history):
      v1 ADD 2026-12-17T04:14:29: INC-104 (inventory-api) did not fit, lacks db_saturated, long_running_query, no_recent_deploy
      v2 UPDATE 2026-12-17T04:14:50: INC-105 (search-api) did not fit, lacks db_saturated, long_running_query, no_recent_deploy
  Next step:      investigate from scratch
  Cost:           1898 model input tokens, 280 output (measured by the model API); model claude-sonnet-5-5
  Integrity:      turn hash af30e01c5a943e6f... chained to the previous decision
  Meko record:    conversation 7fda08eb45f34d448d2c91794c62f177, message a9020c064f2406bd9540d096d5b27dd3
```

## Model input tokens per incident (3 Claude runs)

**What did it cost?** A fair A/B: same agents, runbooks, incidents and model. In the **with lessons** arm a human approved the lessons and Meko promoted them; in the **control** arm the lessons were written but never promoted. Model input tokens are the API's own counts; mean over 3 runs, with the range in brackets.

| Incident | What it is | Model input tokens, with lessons | Control | Change | Model calls (with / control) |
|---|---|---|---|---|---|
| INC-101 | first: deploy lowered DB_POOL_MAX | 7,538 (7,420-7,637) | 7,788 (7,725-7,870) | -3% | 5 / 5 |
| INC-102 | repeat: Hikari config key | **6,400 (6,286-6,484)** | 8,395 (8,370-8,426) | **-24%** | 5 / 5 |
| INC-103 | look-alike: runaway batch query | 11,778 (11,641-11,863) | 10,950 (10,935-10,964) | +8% | 6 / 5 |
| INC-104 | repeat: Python, new log text | **7,127 (7,055-7,185)** | 10,829 (10,787-10,897) | **-34%** | 5 / 5 |
| INC-105 | repeat: Go pgxpool, raw metrics | **7,320 (7,299-7,360)** | 11,662 (11,420-11,900) | **-37%** | 5 / 5 |
| INC-106 | look-alike: pool cut by hand, no deploy | 13,453 (13,313-13,614) | 11,639 (11,504-11,803) | +16% | 6 / 5 |
| INC-107 | repeat of the INC-103 lesson | **8,123 (7,993-8,206)** | 11,990 (11,756-12,454) | **-32%** | 5 / 5 |
| INC-108 | look-alike: connection leak | 13,620 (13,160-14,171) | 10,979 (10,771-11,148) | +24% | 6 / 5 |
| **Repeats** (102, 104, 105, 107) | | **28,970** | 42,876 | **-32%** | |
| All eight | | 75,359 (74,979-75,873) | 84,231 (83,477-85,151) | -11% | |

Model fallbacks: in 2 of the 3 runs, one Claude reply on INC-106 (with lessons) was not usable JSON, so the rule reasoner answered that one step; the trace marks it ("model reply was not usable JSON; used rules"). All other steps in all runs were Claude's.

## Recorded `share` output (Claude Sonnet 5.5)

```
[       meko] team-storefront reads approved lessons from: team-payments
[     triage] context_search -> 4 runbook, 1 learning, shared by team-payments
[     triage] lesson learning:8ae71401 ACCEPTED: All five signature signals are present: db_healthy (DB CPU 34%, 0 lock waits),
              pool_lowered_by_deploy (maximumPoolSize 40->4 in v3.2.0), pool_saturated (active=4, max=4), ...
[ postmortem] started track record of learning:8ae71401: held on INC-102 (written to team-payments's datapack, which owns the lesson)
[     triage] lesson learning:8ae71401 rejected: Agreeing signals: db_healthy (pg_cpu 19%, locks_waiting 0), pool_saturated (active=4/max=4),
              and pool_timeouts_in_logs. Differing signals: the pool reduction (DB_POOL_MAX 40->4) came from a manual kubectl change ...
[ postmortem] updated track record of learning:8ae71401: did not fit on INC-106 (written to team-payments's datapack, which owns the lesson)

[    auditor] team-payments' own datapack now holds what the other team found (Meko memory history of 5924db24):
      v1 ADD 2026-12-17T23:40:11: INC-102 (payments-api, team-storefront) held
      v2 UPDATE 2026-12-17T23:40:34: INC-106 (shipping-api, team-storefront) did not fit, lacks pool_lowered_by_deploy, recent_deploy
```

## YugabyteDB: the audit SQL and its output

```
$ python3 -m incident_trail audit-sql
SELECT i.incident_id, i.service, a.summary AS approval, i.minutes_to_mitigate AS sim_min,
       i.model_tokens_in AS tokens_in, COALESCE(i.known_pattern, '-') AS reused_lesson,
       p.summary AS plan, p.meko_message_id AS plan_message, a.meko_message_id AS approval_message
FROM it_incidents i
JOIN it_decisions a ON a.arm = i.arm AND a.incident_id = i.incident_id AND a.step = 'approval'
JOIN it_decisions p ON p.arm = i.arm AND p.incident_id = i.incident_id AND p.step = 'plan'
WHERE i.arm = 'main'
ORDER BY i.incident_id

  INC-102  payments-api   APPROVED by on-call engineer (--yes)
           plan: chosen: Roll back payments-api from v3.2.0 to v3.1.4, which restores maximumPoolSize=40 (kubectl rol
           14 sim. min, 6,372 model tokens, reused lesson learning:be2e417e; Meko messages: plan 65e129c4, approval c64e6f60
  INC-106  shipping-api   APPROVED by on-call engineer (--yes)
           plan: chosen: Revert the manual chg-5521 change by undoing the deployment to the revision just before it. 
           34 sim. min, 13,326 model tokens, reused lesson -; Meko messages: plan 55ea32ac, approval 65ebe4d0
  INC-107  reports-api    APPROVED by on-call engineer (--yes)
           plan: chosen: Gracefully cancel the runaway monthly-export DELETE (pid 77310) without resizing the Hikari 
           14 sim. min, 8,360 model tokens, reused lesson learning:89cedb4a; Meko messages: plan 6a8149f8, approval c70455d8
  ... (8 rows, one per incident)
  (yugabytedb: PostgreSQL 15.12-YB-2026.1.3.3-b0)
```

## `ask`: Meko memories and the SQL summary in one search

```
$ python3 -m incident_trail ask "how many incidents came from a pool cut in a deploy, and how fast were they fixed?"
[    auditor] Q: how many incidents came from a pool cut in a deploy, and how fast were they fixed?
  MEMORY    INC-106 hypothesis (93%): A manual kubectl change (chg-5521 by jdoe, 13 minutes before the page) lowered DB_POOL_MAX from 40 to 4 outside any deploy, 
            memory:86b69247 by triage-agent in conversation 7fda08eb
  MEMORY    INC-101 hypothesis (96%): The v2.14.0 deploy at 14:02Z lowered DB_POOL_MAX from 50 to 5, so the checkout-api pool saturated (active=5, max=5) and requ
            memory:8322d495 by triage-agent in conversation ec577444
  LEDGER    Incident ledger > pool_lowered_by_deploy: 4 incidents, a lesson reused in 3 of 4, mean 19 illustrative minutes and 7,162 model input tokens  Incidents: INC-101 (checkout-api), INC-102 (payments-api), INC-104 (inventory-a
            kb:bddba248
  LEDGER    Incident ledger > pool_lowered_outside_deploy: 1 incident, a lesson reused in 0 of 1, mean 34 illustrative minutes and 13,326 model input tokens  Incidents: INC-106 (shipping-api).  - INC-106 shipping-api: mitigated, 34 
            kb:b97d6623
  ... (decisions and runbooks too)
[       meko] context_search token estimate: 4000 sent, 36000 saved
```

## `lesson be2e`: one lesson, its 7-version track record and every check

```
$ python3 -m incident_trail lesson be2e
[    auditor] lesson learning:be2e417e from INC-101 (proposed by postmortem-agent, approved by a human)
    When 5xx spikes minutes after a deploy, logs show 'timeout acquiring connection from pool' with active=max,
    and the DB is healthy (low CPU, no lock waits), check the config diff for a lowered pool size; rolling back to
    the prior version that restores DB_POOL_MAX=50 resolved it [M0][M1]. Signature: db_healthy +
    pool_lowered_by_deploy + pool_saturated + pool_timeouts_in_logs + recent_deploy.
[    auditor] track record: 7 versions in Meko memory history
    v1 ADD 2026-12-17T04:13:48: INC-102 (payments-api) held
    v2 UPDATE 2026-12-17T04:14:11: INC-103 (orders-api) did not fit, lacks db_healthy, pool_lowered_by_deploy, recent_deploy
    v3 UPDATE 2026-12-17T04:14:29: INC-104 (inventory-api) held
    v4 UPDATE 2026-12-17T04:14:50: INC-105 (search-api) held
    v5 UPDATE 2026-12-17T04:15:19: INC-106 (shipping-api) did not fit, lacks pool_lowered_by_deploy, recent_deploy
    v6 UPDATE 2026-12-17T04:15:51: INC-107 (reports-api) did not fit, lacks db_healthy, pool_lowered_by_deploy, recent_deploy
    v7 UPDATE 2026-12-17T04:16:18: INC-108 (catalog-api) did not fit, lacks pool_lowered_by_deploy
[    auditor] 7 checks, 3 accepted; 30 decisions cite it (SQL ledger -> Meko message)
    INC-102  ACCEPTED  Every signal in learning:be2e417e's signature is present: 5xx spiked 8 minutes after the v3.2.0
    INC-103  rejected  Only the pool_saturated and pool_timeouts_in_logs signals agree (active=30, max=30, pool timeou
    INC-104  ACCEPTED  Every signal in learning:be2e417e's signature is present here: db_healthy (DB CPU 18%, 0 lock w
    INC-105  ACCEPTED  Every signal in learning:be2e417e's signature is present: the deploy v0.31.0 landed 15 minutes 
    INC-106  rejected  db_healthy, pool_saturated and pool_timeouts_in_logs agree, but the pool was lowered by a manua
    INC-107  rejected  The DB is not healthy (91% CPU, lock waits), the deploy config diff changes PDF_RENDERER rather
    INC-108  rejected  db_healthy, pool_saturated, pool_timeouts_in_logs and recent_deploy (v7.4.0, 22 minutes earlier
    ... and the 30 decisions that cite it, each with its Meko message id
```

## One memory, any client

The agents are Python, but the datapack is plain Meko, so an off-the-shelf MCP client can read the same context. `scripts/ask-with-claude-code.sh` points Claude Code at Meko (MCP only, no other tools) and asks about the look-alike. Its answer ([docs/claude-code-answer.txt](docs/claude-code-answer.txt)), built only from Meko, cites the same message ids, and even the lesson's track record memory:

Asked "for INC-106 on shipping-api, why did the agents not roll back the deploy, which lesson did they reject and why, and who approved the fix?":


> - **No version rollback:** the v4.2.0 deploy was two days old and only changed LABEL_PRINTER_V2, not the pool. Rolling back to v4.1.9 would not fix the cause and would add risk (msg `55ea32ac`).
> - **Actual cause:** a manual kubectl change, chg-5521 by jdoe, lowered DB_POOL_MAX from 40 to 4 thirteen minutes before the page. The database itself was healthy (memory `86b69247`, 93% confidence).
> - **Fix:** `kubectl rollout undo` back to the revision just before chg-5521. That restored DB_POOL_MAX=40 and kept v4.2.0. 5xx errors fell from 12.1% to 0.2% (memory `dee923de`, msg `102c600a`).
> - **Rejected lesson:** `learning:be2e417e` (pool lowered by a deploy, so roll back). It did not fit because the incident lacked its `pool_lowered_by_deploy` and `recent_deploy` signals (memory `03511137`, msg `db3f9d34`). The runaway-query lesson `learning:89cedb4a` also failed to match (memory `c6aa0a2b`).
> - **Also rejected:** raising the pool to 40 by hand, because the runbook forbids it during an incident (msg `55ea32ac`).
> - **Approved by:** the on-call engineer (`--yes`) (msg `65ebe4d0`, memory `dee923de`).

## Meko's own memory extractor, behind the same human gate

`seed` gives the datapack extraction instructions for SRE traces (`meko memory-extractor datapack incident-trail --instructions ...`). With Meko's extractor turned on (`meko memory-extractor use claude`), `extract INC-103` asks Meko to pull lesson candidates out of the agents' conversations. Each candidate points at the exact message it came from, and it waits for the same human review as the agents' own proposals (`learnings INC-103 --approve <id> --reject <id>`). From our recorded runs:

```
# An earlier recorded run (before INC-105..108 existed): `meko memory-extractor run` read 51 turns
# in 14 conversations and extracted 5 memories. Two of them, as listed for review:
  123549d0  from remediation-agent message 25de0f11: Guardrail from INC-103 (orders-api): when the database is
            saturated by a long-running query and there is no recent deploy, do not roll back the service (it
            would not release the locks) and do not raise the connection pool size. Terminate the runaway
            session instead.
  8f1e7e59  from triage-agent message 9b7190f9: INC-105 (orders-api): the non-paging alert db_cpu_high was
            judged related to the incident. The kafka_consumer_lag alert was judged unrelated ...
# The second one names the wrong incident: the message it points at is INC-103's triage. The reviewer can
# see that from the message id, and rejects it. A later run over 118 turns extracted nothing new.
```

Extraction runs on Meko's schedule through Claude Code, so the demo and the benchmark do not depend on it.

## Architecture

```mermaid
flowchart LR
    subgraph agents["Agents (Python, Claude or rule engine)"]
        T["Triage agent"] --> R["Remediation agent"] --> P["Postmortem agent"]
        H(["On-call human"])
        R -. "approve change?" .-> H
        P -. "approve lessons?" .-> H
    end

    subgraph meko["Meko datapack: incident-trail"]
        KB[("Knowledge base<br/>runbooks, promoted lessons,<br/>ledger summary")]
        MEM[("Memory<br/>hypotheses, outcomes,<br/>lesson track records (+ history)")]
        CONV[("Conversations<br/>one per agent per incident<br/>= decision traces")]
        ART[("Artifacts<br/>evidence + postmortems, by sha256")]
        EXT["Meko memory extractor<br/>(SRE instructions)"]
    end

    T -- "artifact_put, context_search, memory_search, memory_add" --> meko
    R -- "memory_search + filters, context_search, knowledgebase_search" --> meko
    P -- "memory_add, memory_update (track records), artifact_put" --> meko
    H -- "memory_promote (per lesson)" --> MEM
    T & R & P -- "conversation_add_message<br/>(input, output, reasoning, plan, citations, signals, lesson checks, evidence, tokens)" --> CONV
    CONV -.-> EXT -. "candidates, human-reviewed" .-> MEM

    YB[("YugabyteDB ledger (YSQL)<br/>incidents, decisions, lessons, lesson checks<br/>each row points at a Meko message")]
    T & R & P --> YB
    YB -- "SQL summary -> knowledgebase_upload_file" --> KB

    AUD["Auditor process<br/>replay · explain · ask · lesson · scores"] -- "conversation_get, artifact_get,<br/>context_search, memory history" --> meko
    CC["Any MCP client<br/>(Claude Code)"] -- "MCP" --> meko
```

## Commands

```sh
python3 -m incident_trail doctor
python3 -m incident_trail seed
python3 -m incident_trail run INC-101                # asks you to approve the fix
python3 -m incident_trail run INC-101 --resume --yes # continue a stopped run from its Meko trace
python3 -m incident_trail learnings INC-101 --approve            # or --approve <id> --reject <id>
python3 -m incident_trail report                     # SQL ledger + Meko datapack_metrics + lesson scores
python3 -m incident_trail scores                     # were the lesson checks right? (SQL)
python3 -m incident_trail audit-sql                  # approvals joined to Meko message ids
python3 -m incident_trail replay INC-106 --html audit.html
python3 -m incident_trail explain INC-106 4          # why the pool lesson was rejected
python3 -m incident_trail lesson <id>                # one lesson: text, track record history, checks, citations
python3 -m incident_trail ingest alert.json --run     # Alertmanager webhook payload -> incident -> agents
python3 -m incident_trail ask "how many incidents came from a pool cut in a deploy?"
python3 -m incident_trail extract INC-103            # Meko's own extractor: lesson candidates for review
python3 -m incident_trail benchmark --runs 3         # the A/B above
python3 -m incident_trail share                      # two teams in one Meko project, one team outside it
python3 -m incident_trail reset
```

### Stop and resume

Say no at the approval prompt. The run stops and the rejection is recorded. `run INC-101 --resume` rebuilds the run state from the Meko trace, skips the agents that already finished and continues the hash chain. A test covers this.

## Tests in detail

42 tests (4 added for the live `receive` path). Unit tests cover the Alertmanager `ingest` mapping and refusals, the webhook receiver (accepts firing, ignores resolved-only, refuses junk, keeps the evidence, writes a failed scrape into it), the three public postmortem replays (no lesson fires, the rule engine escalates, the source stays hidden),  signal detection on all eight incidents (including raw Prometheus text and a `pg_stat_activity` table), the two held-out incidents (repeat reused, look-alike rejected and escalated), the disk-full family (lesson learned once, reused on the repeat, never crossed with the pool lesson), lesson matching over the whole sequence against the ground truth (no wrong and no missed reuse), plans for each cause, the hash covering plan and cited text, the SQL lesson scores, the ledger summary (no scoring labels leak into Meko), the doctor's advice for a Meko started through its link, and the MCP client. End-to-end tests run against a real Meko in throwaway datapacks: lesson reuse and rejection with the reason in the trace, the track record's memory history, the ledger summary found by `context_search`, tampering breaking the chain, reject-then-resume, and a team in the same Meko project reusing another team's lesson while a team outside it does not. They skip themselves when no Meko is running; CI runs them all.

## Project layout

```
incident_trail/
  meko.py       MCP client (stdlib only, local or Cloud) + memory history
  agents.py     the three agents, lesson checks, track records, the trace, resume, human review
  reasoner.py   raw evidence -> named signals; Claude reasoner + rule reasoner, one prompt builder
  ledger.py     SQL ledger (YugabyteDB / Postgres / SQLite), lesson scores, the summary for Meko
  replay.py     replay, evidence check, hash chain, explain, ask, lesson, HTML audit report
  ingest.py     Alertmanager webhook payload -> incident file
  __main__.py   CLI: doctor, demo, benchmark, report, scores, audit-sql, ingest, ...
data/
  runbooks/     9 synthetic runbooks
  incidents/    8 synthetic incidents (alerts, logs, deploys, config audit, metrics, db activity, truth label)
  held-out/     2 incidents written after the detectors were frozen (INC-109 repeat, INC-110 look-alike)
  beyond-pools/ 2 incidents of a second failure family, a full service volume (INC-111 first, INC-112 repeat)
  public-postmortems/ 3 published postmortems replayed (GitHub 2018, Cloudflare 2019 and 2025), each with its source URL
  alertmanager/ an example Alertmanager webhook payload for `ingest`
docs/           audit reports, benchmark results, recorded demo, screenshots
scripts/        ask-with-claude-code.sh
.github/        CI: install Meko, doctor, demo, share, all tests; a second job runs the demo with the ledger on YugabyteDB
```
