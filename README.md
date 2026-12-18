# IncidentTrail

**SRE agents that show their work, and never solve the same incident twice.**

[![ci](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml/badge.svg)](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml) [![Meko context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

**In 20 seconds:** three AI SRE agents (triage, remediation, postmortem) share memory in Meko. When an alert looks like an old one, they reuse the team's approved lesson only if the evidence fits, and write down why. Every decision is a Meko conversation turn that an auditor can replay and explain in one command. Teams share approved lessons through a Meko project, and the incident ledger runs on YugabyteDB.

![Same error, different cause: the lesson is accepted on the repeat and rejected on the look-alike](docs/hero.png)

| **12 / 12** | **0** | **-32%** | **2 teams** |
|---|---|---|---|
| repeats reused the right lesson (4 repeats x 3 Claude runs) | wrong lessons accepted: every look-alike was rejected in writing | model input tokens on repeats vs a fair control (all eight: -11%; look-alikes cost +8 to +24%) | share lessons through one Meko project; the other team's checks flow back into the owner's lesson history |

Scope: 8 synthetic incidents with a hidden ground-truth cause, plus 2 held-out incidents and a second failure family ([below](#beyond-the-eight-held-out-incidents-and-a-second-failure-family)), and **3 real public postmortems replayed as incidents** ([below](#three-real-public-postmortems-replayed)); live alerts come in through an Alertmanager webhook (`ingest`). Remediation is simulated. Built for ContextCon "Remember Everything", theme **Show Your Work**, with **Never Solve It Twice** as the payoff.

Demo video (3:26, plays in the browser): [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/#video) · Live audit reports: [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/) · [Slides (PDF)](docs/IncidentTrail-deck.pdf) · [CI run: fresh Linux, Meko installed from scratch, demo and all tests](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml)

**Jump to:** [Meko parts](#how-each-part-of-meko-is-used) · [Explain a decision](#can-you-explain-why-the-agent-rolled-back-production-in-under-two-minutes) · [Results](#results) · [Held-out and a second failure family](#beyond-the-eight-held-out-incidents-and-a-second-failure-family) · [Real public postmortems](#three-real-public-postmortems-replayed) · [Shared memory across teams](#shared-memory-across-teams-through-a-meko-project) · [YugabyteDB](#built-on-yugabytedb-blended-into-meko) · [Quick start](#quick-start) · [Use it on your own incidents](#use-it-on-your-own-incidents) (Alertmanager `ingest`) · [Honest notes](#honest-notes)

## How each part of Meko is used

| Meko part | In IncidentTrail |
|---|---|
| **Knowledge** | 9 runbooks uploaded with `knowledgebase_upload_file`; indexing is awaited and a timeout is an error. Runbook-only lookups (ruling out noisy alerts) use `knowledgebase_search`. |
| **Memory** | Triage writes its hypothesis with `memory_add` (metadata: incident, kind, cause type, signals, matched lesson). Remediation and postmortem read it back with `memory_search` and metadata `filters`. No hand-off in code. |
| **Learning** | The postmortem agent proposes lessons with a symptom signature. A human approves or rejects each one; `memory_promote` makes the approved ones collective memory. Every approved lesson gets a **track record**: one memory the postmortem agent keeps current with `memory_update` after each incident that checked it, so Meko's memory history shows where the lesson held and where it did not. Meko's own extractor can propose candidates too (below). |
| **Sharing context to improve it** | Triage runs `context_search` twice (the page as written, and the symptoms as named signals). Each approved lesson that comes back is checked against the evidence, with its track record, and accepted or rejected with the reason traced. **Across teams:** datapacks filed in one Meko project (`project_create`, `project_add_datapack`, found again with `datapack_describe` and `project_describe`) read each other's approved lessons with `knowledgebase_search`, and write their verdicts back into the owning team's track record (`memory_update` in that datapack). Claude Code reads the same datapack over MCP. |
| **Conversations + decision traces** | One conversation per agent per incident, plus one per human review. Each step is a `conversation_add_message` with `input`, `output`, `reasoning`, `plan` and metadata: citations with their text, signals (model and code detector), lesson checks, evidence hashes, model tokens, and a hash over all of it chained to the previous turn. |
| **Artifacts** | Alerts, logs, deploys, config audit, raw Prometheus metrics, `pg_stat_activity` and the postmortem, stored with `artifact_put`; the auditor re-fetches each with `artifact_get` and re-hashes it. |
| **Datapacks + projects** | One datapack per team, filed in a Meko project so teams share approved lessons (`share`); `project_stats` reports what the project holds. The benchmark keeps two datapacks side by side and records `datapack_metrics` for each. |
| **Postgres** | The ledger on YugabyteDB YSQL, blended both ways (below). |
| **Metrics** | `report` and the benchmark add Meko's own `datapack_metrics` (searches, context size, Meko's token-savings estimate, relevance). If the Meko server offers `track_token_usage`, every model call reports its measured tokens through it. |

A full demo run makes about 514 Meko calls across 23 MCP tools (recorded in [docs/demo-claude.txt](docs/demo-claude.txt)), plus Meko's memory-history endpoint. `share` adds 7 more: `project_list`, `project_create`, `project_describe`, `project_add_datapack`, `project_stats`, `project_delete` and `datapack_describe`.

---

## Can you explain why the agent rolled back production, in under two minutes?

With IncidentTrail you can. Every decision is a Meko conversation turn with what the agent was given, what it decided, why, the exact context it relied on, the evidence hashes, the human sign-off and what it cost. One command turns any decision into plain English. Here an auditor asks why triage did **not** reuse the team's pool lesson on INC-106, where the error text was the same. The answer, in short:

> **Decision #4 of INC-106:** no approved lesson matches. The pool lesson was **rejected** because the pool was lowered by a manual `kubectl` change (chg-5521) 13 minutes before the alert, not by a deploy, so `pool_lowered_by_deploy` and `recent_deploy` are missing. Its track record (Meko memory history): held on INC-102, 104, 105; did not fit INC-103. Cost 1,898 input tokens. Turn hash chained to decision #3. Meko message `a9020c06`.

<details><summary>Full <code>explain INC-106 4</code> output: input, decision, both rejected lessons with their Meko track records, cost, hash, Meko ids (45 lines)</summary>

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

</details>

The track record under each lesson is Meko's own memory history: one memory per lesson, updated after every incident that checked it.

## The story

It is 2 PM. `checkout-api` starts returning 5xx: a deploy cut its connection pool. On-call asks an AI agent, it finds the cause, someone rolls back. A week later `payments-api` breaks the same way, and nobody remembers. Later `orders-api`, `shipping-api` and `catalog-api` throw the *same* pool timeout errors for three different reasons. A careless memory would roll back the wrong thing three times.

And when the auditor asks *"why did the agent roll back production?"*, the only answer is a chat log nobody saved.

IncidentTrail runs three agents (triage, remediation, postmortem) on one shared Meko datapack:

1. **Three agents, one memory.** The agents hand work to each other through Meko memory, not through code.
2. **Every decision is traced** as a Meko conversation turn, with a hash chained to the previous turn so later edits show up.
3. **Humans approve what matters.** Production changes need an on-call approval. Lessons need a human review before they become team knowledge.
4. **The team learns, carefully.** Approved lessons are promoted to collective memory. Before reusing one, triage checks it against the evidence and writes down why it fits, or why it does not. Each lesson keeps a track record that grows with every incident.
5. **Anyone can audit it.** A separate process rebuilds the decision log from Meko alone, re-hashes the evidence and explains any decision. Any MCP client can ask the same datapack questions.

## Results

Eight synthetic incidents over six weeks: four repeats (on four services and three client libraries: HikariCP, SQLAlchemy and pgx; one of them a repeat of the *second* lesson), three look-alikes that show the same pool errors for a different reason, and the first incident. Each incident file has a ground-truth cause that the agents never see; it is only used for scoring.

**Were the lessons used correctly?** Scored in SQL against the ground truth (`python3 -m incident_trail scores`), 3 runs with Claude Sonnet 5.5:

| | Run 1 | Run 2 | Run 3 | All runs |
|---|---|---|---|---|
| Lesson checks made | 13 | 13 | 12 | 38 |
| Right lesson accepted (repeat) | 4 | 4 | 4 | 12 |
| Lesson correctly rejected (look-alike, other cause, or guardrail) | 9 | 9 | 8 | 26 |
| **Wrong lesson accepted** | **0** | **0** | **0** | **0** |
| **Fitting lesson missed** | **0** | **0** | **0** | **0** |

The number of checks varies by one because `context_search` returned one approved lesson fewer in one run.

Incident outcomes over all 3 runs: correct reuse: INC-102, INC-104, INC-105, INC-107; correctly not reused: INC-101, INC-103, INC-106, INC-108.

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

The look-alikes are the point. On INC-106 a person lowered the pool by hand with `kubectl`, two days after the last deploy. The pool lesson comes back on the first search; triage checks it, sees no recent deploy and a hand-made config change, and rejects it in writing. The fix is to undo that hand change, not to roll back a deploy that had nothing to do with it.

Raw results: [docs/benchmark-claude.json](docs/benchmark-claude.json) (every run, every incident). The rule engine gives the same lesson decisions on every run: [docs/benchmark-rules.json](docs/benchmark-rules.json). The samples on this page (explain, SQL, lesson, ask) come from one recorded Claude demo run: [docs/demo-claude.txt](docs/demo-claude.txt).

### Beyond the eight: held-out incidents and a second failure family

The eight incidents above were written while the detectors were built, so a perfect rule-engine score says little on its own, and they are all connection-pool symptoms. Four more incidents test both limits:

- **Held-out** (`data/held-out/`): INC-109 and INC-110 were written on 2026-12-18 after the detectors and the lesson matcher were frozen at commit `7104d96`, in formats the code had never seen, and committed before the first run (`2ffdf90`, `95b4b7c`). No rule was changed afterwards.
- **A second family** (`data/beyond-pools/`): a service's own volume fills up. One new runbook, one new signal pair and one plan were added; the lesson loop itself (signature, human approval, `memory_promote`, check before reuse, track record) is unchanged.

| Incident | What it is | Truth | Result (rule engine, local Meko, after the eight-incident demo) |
|---|---|---|---|
| INC-109 (held-out) | repeat: Node.js `pg` pool, JSON log lines, Helm `values.postgres.poolMax` diff, new metric names | pool lowered by a deploy | pool lesson **accepted**, the other three **rejected**; rollback to `chart-3.3.1`; postmortem adds evidence, no duplicate lesson |
| INC-110 (held-out) | look-alike: Rust `deadpool`, logfmt; pool timeouts right after a deploy, but the deploy tripled replicas and the DB is at 94% CPU | DB overload (no runbook for it) | all four lessons **rejected** in writing (`lacks db_healthy, pool_lowered_by_deploy; it shows db_saturated`); **escalated to a human**, no wrong rollback |
| INC-111 (new family) | first: Python export job, `[Errno 28] No space left on device`; a log-shipper disk alert fires too | the service's volume is full | log-shipper alert **ruled out** by its runbook; pool lessons **rejected**; free space, then expand; a human approves the new disk lesson |
| INC-112 (new family) | repeat: Java upload service, `java.io.IOException: No space left on device`, a different metric name | the service's volume is full | disk lesson **accepted**, pool lessons rejected; 14 vs 34 illustrative minutes and 4,018 vs 7,540 estimated input tokens against INC-111 |

Lesson scores over all twelve: 31 checks, **0 wrong accepts, 0 missed**. Diagnosis 11 of 12: INC-110 has no runbook, so triage says "unknown, escalate" instead of naming the cause. `HeldOutTest` and `BeyondPoolsTest` pin this; the full run is in [docs/beyond-the-eight-rules.txt](docs/beyond-the-eight-rules.txt). **With Claude Sonnet 5.5** (one run after a Claude demo, [docs/beyond-the-eight-claude.txt](docs/beyond-the-eight-claude.txt)):

- INC-109: pool lesson accepted, the other three rejected with reasons; rollback to `chart-3.3.1`.
- INC-110: all four lessons rejected. Claude went further than the rule engine: it named the real cause (the deploy tripled replicas against an unchanged pool size of 16, so the database saturated), rejected "raise the pool" because it would add load, and rolled the release back.
- INC-111: diagnosed (the scratch volume at 100%), the log-shipper alert ruled out, space freed; a human approved the disk lesson.
- INC-112: diagnosed and fixed correctly, but the disk lesson, promoted seconds earlier, did not come back from `context_search`, so it was investigated from scratch. That is one **missed** reuse (no wrong one), and the price was the full investigation (12,724 input tokens, as on INC-111).

Claude scores over all twelve: 25 lesson checks, **0 wrong accepts, 1 missed**; diagnosis 12 of 12. Four incidents is still a small set.

## Three real public postmortems, replayed

Everything above is synthetic. To see what IncidentTrail does with incidents it was not written for, three well-known published postmortems are replayed as incident files in `data/public-postmortems/`. Times, numbers and quoted error text come from each post; only the JSON layout (alert and metric names, log prefixes) is ours, and lines marked `[post]` paraphrase the published timeline. Each file links its source. The agents never see the source, the company or the published fix (a test checks this); those fields are there for you.

| Incident | Published postmortem | What happened (per the post) | Published fix |
|---|---|---|---|
| PUB-201 | GitHub, [October 21 post-incident analysis](https://github.blog/news-insights/company-news/oct21-post-incident-analysis/) (2018) | 43 s network partition during optical-equipment maintenance; Orchestrator failed MySQL primaries over to the other data center; 24 h 11 min degraded | restore from backups, resync both sites, fail back, drain queued jobs |
| PUB-202 | Cloudflare, [Details of the outage on July 2, 2019](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/) | a WAF rule with a backtracking regular expression, pushed globally at 13:42, drove edge CPU to nearly 100%; 502s everywhere | global WAF terminate at 14:07, rule rolled back, WAF re-enabled 14:52 |
| PUB-203 | Cloudflare, [Outage on November 18, 2025](https://blog.cloudflare.com/18-november-2025-outage/) | a database permissions change made a generated bot-management feature file double past a 200-feature limit; the proxy panicked (`called Result::unwrap() on an Err value`) | stop the bad file, push a known-good one, restart the proxy |

**Result (rule engine, local Meko, fresh datapack; a human approved the pool lesson from INC-101 and the disk lesson from INC-111 first)** ([docs/public-postmortems-rules.txt](docs/public-postmortems-rules.txt)):

- **No wrong reuse, but a weak test of it.** On all three, both approved lessons were checked and **rejected in writing** (e.g. PUB-202: `lacks db_healthy, pool_lowered_by_deploy, pool_saturated, pool_timeouts_in_logs`), and each lesson's track record now says "did not fit on PUB-20x": 6 checks on the three, 0 wrong accepts, 0 missed. The rule engine finds few signals in these posts, so rejecting is easy here; it shows the checks fail safe, not that they discriminate well on real data.
- **No made-up fix, no diagnosis.** None of the three is a pool or disk failure and no runbook covers them, so triage said "unknown" and remediation **escalated to a human** each time instead of rolling something back. Diagnosis is **0 of 3**: the rule engine knows two failure families. With `--model claude`, Claude reads the raw evidence itself; a Claude run of the three is not recorded yet.
- **Two bugs that real data found, both fixed (this commit's parent recorded them).** (1) The detector reported `db_healthy` whenever no database metrics were present, so PUB-201, a database failover, read "database healthy". It now needs a database metric. (2) After an escalation without a diagnosis, the postmortem agent still proposed a lesson whose root cause was "unknown" and whose signature was just `recent_deploy`, broad enough to fire on any deploy. It now proposes none and says the human who resolves the incident writes it. All 36 tests, including the held-out and the eight-incident sequence, pass after both changes; the held-out results above were recorded before them, with the detectors frozen.

`PublicPostmortemTest` pins this (no lesson fires, the rule engine escalates, the source is hidden from the agents).

## Shared memory across teams, through a Meko project

One team's hard-won lesson should help the next team, and the next team's experience should flow back. `python3 -m incident_trail share` runs three teams, each with its own Meko datapack and its own agents:

- **team-payments** has INC-101 (the first pool failure). A human approves its lessons and Meko promotes them.
- **team-storefront** is filed in the same Meko project (`project_create`, `project_add_datapack`). Its triage finds the other datapacks through `datapack_describe` and `project_describe`, and searches their approved lessons with `knowledgebase_search` beside its own `context_search`.
- **team-isolated** gets the same incidents, but its datapack is not in the project.

Recorded with Claude Sonnet 5.5 ([docs/share-claude.json](docs/share-claude.json)):

<details><summary>Recorded <code>share</code> output (Claude Sonnet 5.5)</summary>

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

</details>

| Team | Incident | Approved lesson available | Outcome |
|---|---|---|---|
| team-storefront (in the project) | INC-102, a repeat | team-payments' pool lesson | **accepted**, cited in the plan, rollback approved |
| team-storefront (in the project) | INC-106, a look-alike | the same lesson | **rejected in writing**; the fix is to revert the hand change |
| team-isolated (outside) | INC-102 and INC-106 | none | investigated from scratch both times |

Sharing goes both ways: the reusing team writes its verdicts into the **owning** team's track record (`memory_update` on a memory in team-payments' datapack), so team-payments sees in Meko's memory history where its lesson held on another team's service and where it did not. A test covers this (`SharedAcrossTeamsTest`), and CI runs `share` on every push. One recorded Claude run, so we report the behaviour, not a token saving: on this single repeat the shared lesson saved only 2% of input tokens (6,965 vs 7,142), and the look-alike check cost 19% more than investigating without it.

## Built on YugabyteDB, blended into Meko

The incident ledger runs on **YugabyteDB** (YSQL, local `yugabyted` 2026.1.3.3). It works both ways:

- **SQL points at Meko.** Every ledger row (incident, decision, lesson, lesson check) carries the Meko conversation or message id that explains it. The auditor's question is one join (`python3 -m incident_trail audit-sql`):

<details><summary>The SQL and its output on YugabyteDB</summary>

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

</details>

- **Meko reads the SQL.** After every incident, a summary computed from the ledger (incidents per diagnosed cause, how fast, which lesson was reused) is uploaded to the Meko knowledge base, replacing the previous one. So one `context_search` answers a numbers question next to the decisions themselves:

<details><summary><code>ask</code> output: Meko memories and the SQL summary in one search</summary>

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

</details>

- **The scores are SQL.** `scores` joins `it_lesson_checks` to `it_lessons` and `it_incidents` to count right and wrong lesson decisions. `lesson <id>` joins the ledger's citations to Meko's memory history:

<details><summary><code>lesson be2e</code> output: the lesson, its 7-version track record and every check</summary>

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

</details>

The same code runs on plain Postgres, and on SQLite when `DATABASE_URL` is not set.

## One memory, any client

The agents are Python, but the datapack is plain Meko, so an off-the-shelf MCP client can read the same context. `scripts/ask-with-claude-code.sh` points Claude Code at Meko (MCP only, no other tools) and asks about the look-alike. Its answer ([docs/claude-code-answer.txt](docs/claude-code-answer.txt)), built only from Meko, cites the same message ids, and even the lesson's track record memory:

Asked "for INC-106 on shipping-api, why did the agents not roll back the deploy, which lesson did they reject and why, and who approved the fix?":

<details><summary>Claude Code's answer, from Meko only</summary>

> - **No version rollback:** the v4.2.0 deploy was two days old and only changed LABEL_PRINTER_V2, not the pool. Rolling back to v4.1.9 would not fix the cause and would add risk (msg `55ea32ac`).
> - **Actual cause:** a manual kubectl change, chg-5521 by jdoe, lowered DB_POOL_MAX from 40 to 4 thirteen minutes before the page. The database itself was healthy (memory `86b69247`, 93% confidence).
> - **Fix:** `kubectl rollout undo` back to the revision just before chg-5521. That restored DB_POOL_MAX=40 and kept v4.2.0. 5xx errors fell from 12.1% to 0.2% (memory `dee923de`, msg `102c600a`).
> - **Rejected lesson:** `learning:be2e417e` (pool lowered by a deploy, so roll back). It did not fit because the incident lacked its `pool_lowered_by_deploy` and `recent_deploy` signals (memory `03511137`, msg `db3f9d34`). The runaway-query lesson `learning:89cedb4a` also failed to match (memory `c6aa0a2b`).
> - **Also rejected:** raising the pool to 40 by hand, because the runbook forbids it during an incident (msg `55ea32ac`).
> - **Approved by:** the on-call engineer (`--yes`) (msg `65ebe4d0`, memory `dee923de`).

</details>

## Meko's own memory extractor, behind the same human gate

`seed` gives the datapack extraction instructions for SRE traces (`meko memory-extractor datapack incident-trail --instructions ...`). With Meko's extractor turned on (`meko memory-extractor use claude`), `extract INC-103` asks Meko to pull lesson candidates out of the agents' conversations. Each candidate points at the exact message it came from, and it waits for the same human review as the agents' own proposals (`learnings INC-103 --approve <id> --reject <id>`). From our recorded runs:

<details><summary>Two extracted candidates, one of them wrong</summary>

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

</details>

Extraction runs on Meko's schedule through Claude Code, so the demo and the benchmark do not depend on it.

## Screenshots

| INC-106 in Meko: the lesson check is a traced turn | Track records: Meko memories updated after each incident |
|---|---|
| ![INC-106 triage conversation in Meko](docs/screenshots/meko-inc106-triage.png) | ![Track record memories](docs/screenshots/meko-track-records.png) |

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

## Quick start

You need Python 3.9+ and Meko. The core uses only the standard library. The [CI workflow](.github/workflows/ci.yml) runs exactly these steps on a fresh Linux machine, and a second CI job runs the same demo with the ledger on YugabyteDB (`yugabytedb/yugabyte` container), so the SQL path is tested too. Without `DATABASE_URL` the ledger falls back to SQLite and `doctor` says so.

```sh
# 1. Meko, locally (Apple Silicon Mac or Linux). The installer starts it.
curl -fsSL https://mekodata.ai/install.sh | sh
meko status                 # wait for "Context engine ready"

# 2. IncidentTrail
git clone https://github.com/kartikey54/incident-trail && cd incident-trail
python3 -m incident_trail doctor   # 1-2 s: Meko, context engine, indexing, ledger
python3 -m incident_trail demo     # about 20-30 s with the rule engine
python3 -m incident_trail share    # about 10 s: two teams share a lesson through a Meko project
```

If you stop Meko and start it again, start it from its real path: `"$(readlink -f "$(command -v meko)")" start`. Started through the `~/.local/bin/meko` link, Meko looks for its context engine next to the link and runs without it. `doctor` reads `meko status`, names this case and prints the exact command for your machine.

**With Claude (the recorded demo):**

```sh
export ANTHROPIC_API_KEY=...                 # optional: ANTHROPIC_BASE_URL for a proxy, INCIDENT_TRAIL_MODEL
python3 -m incident_trail --model claude demo                  # about 3 minutes
python3 -m incident_trail --model claude benchmark --runs 3 --out docs   # rewrites docs/benchmark-claude.json
```

**With YugabyteDB (or Postgres):**

```sh
pip install "psycopg[binary]"
./bin/yugabyted start --advertise_address=127.0.0.1    # from the YugabyteDB tarball, no Docker needed
export DATABASE_URL=postgresql://yugabyte:yugabyte@127.0.0.1:5433/yugabyte
python3 -m incident_trail demo && python3 -m incident_trail audit-sql
```

**Meko Cloud instead of local:** set `MEKO_MCP_URL=https://mcp.mekodata.ai/mcp` and `MEKO_API_KEY`. (The recorded runs used local Meko.)

## Use it on your own incidents

**From Alertmanager.** Point a webhook receiver at a file (or pipe it), and `ingest` turns the payload into an incident: firing alerts only (resolved ones are dropped), the service from the `service`, `app`, `job` or `container` label, `severity: critical` as the page, the incident opened at the first page, alert descriptions as log lines. Alertmanager carries no logs, metrics or deploys, so attach them:

```sh
python3 -m incident_trail ingest data/alertmanager/example-webhook.json \
    --logs around-the-page.log --metrics scrape.prom --deploys deploys.json --out ~/my-incidents
python3 -m incident_trail ingest - --run --yes < payload.json      # read stdin, then run the three agents on it
```

A payload with no firing alerts, no `alerts` list or no service label is refused in one sentence. `IngestTest` covers the mapping, the refusals, evidence reaching the detectors, and the file being found by `run`.

**By hand.** An incident is one JSON file. Put yours in a folder and point IncidentTrail at it; the bundled ones are the templates (`data/incidents/INC-105.json` uses raw Prometheus text, `INC-107.json` a `pg_stat_activity` table).

```json
{
  "id": "INC-2041", "title": "api 5xx after release", "service": "api", "opened_at": "2027-01-20T14:41:00Z",
  "alerts":  [{"name": "http_5xx_rate", "service": "api", "value": "6%", "fired_at": "2027-01-20T14:39:20Z", "severity": "page"}],
  "deploys": [{"service": "api", "version": "v2", "previous": "v1", "at": "2027-01-20T14:22:00Z", "config_diff": {"DB_POOL_MAX": ["24", "4"]}}],
  "config_changes": [],
  "logs": ["... paste the log lines around the page ..."],
  "metrics_text": "... paste a Prometheus scrape ...",
  "db_activity": "... optional: psql output of pg_stat_activity ...",
  "after_fix": {"origin_5xx_percent": 0.1}
}
```

```sh
export INCIDENT_TRAIL_INCIDENTS=~/my-incidents     # ':'-separated folders, searched after the bundled folders
python3 -m incident_trail seed                       # runbooks into Meko (add your own .md runbooks to data/runbooks first)
python3 -m incident_trail --model claude run INC-2041   # asks you before the (simulated) fix
python3 -m incident_trail learnings INC-2041            # review the proposed lessons; --approve <id> promotes them
python3 -m incident_trail explain INC-2041 4            # why any decision was made
```

Required: `id`, `title`, `service`, `opened_at`, `alerts`, `logs` and `after_fix.origin_5xx_percent` (what the simulated fix reports); the rest is optional evidence, and `truth` is optional (it is used only by `scores`). With `--model claude`, Claude reads your raw logs and metrics itself; the rule engine only knows common pool, deploy and database shapes. Remediation stays simulated: IncidentTrail never touches your systems.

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

## Tests

```sh
python3 -m unittest discover -s tests -v
```

36 tests. Unit tests cover the Alertmanager `ingest` mapping and refusals, the three public postmortem replays (no lesson fires, the rule engine escalates, the source stays hidden),  signal detection on all eight incidents (including raw Prometheus text and a `pg_stat_activity` table), the two held-out incidents (repeat reused, look-alike rejected and escalated), the disk-full family (lesson learned once, reused on the repeat, never crossed with the pool lesson), lesson matching over the whole sequence against the ground truth (no wrong and no missed reuse), plans for each cause, the hash covering plan and cited text, the SQL lesson scores, the ledger summary (no scoring labels leak into Meko), the doctor's advice for a Meko started through its link, and the MCP client. End-to-end tests run against a real Meko in throwaway datapacks: lesson reuse and rejection with the reason in the trace, the track record's memory history, the ledger summary found by `context_search`, tampering breaking the chain, reject-then-resume, and a team in the same Meko project reusing another team's lesson while a team outside it does not. They skip themselves when no Meko is running; CI runs them all.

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

## Honest notes

- **Most data is synthetic.** 12 incidents are synthetic; 3 replay published postmortems from their public timelines (not raw production logs). Nothing touches real infrastructure: "execute" is simulated and the after-fix metrics come from the incident file.
- **In Claude mode the model reads the raw evidence.** Claude names the signals from the logs, Prometheus text, config audit and `pg_stat_activity` itself; a small code detector runs beside it and the trace records both and any disagreement. Matching lessons, ruling out alerts, diagnosing, planning and writing lessons are Claude's answers. The rule engine is the offline fallback for CI; its detector knows the metric and log shapes used in these synthetic incidents, so its perfect score says little on its own; the held-out incidents (above) are the fairer test of it.
- **The ground truth is ours.** Each incident file names its true cause for scoring. The agents never see it (a test checks this). Eight incidents is a small set: the scores show the mechanism works, not how often it would work in production.
- **Minutes are illustrative.** They come from a fixed cost per step type (ruling out alerts 9 minutes, checking a lesson 1), so they show which steps ran, not a measurement. The measured numbers are model tokens, model calls and wall-clock seconds.
- **Claude tokens are the API's own counts**, sent through a local proxy that adds a small fixed prompt to every call; both arms pay it. Rule-engine tokens are prompt characters / 4.
- **Checking lessons is not free.** On a look-alike the check, and the track record that comes with each lesson, cost more tokens than the control. That is the price of not reusing a wrong lesson.
- **The approvals in `demo` and `benchmark` are automatic**, and the trace says so (`--yes`). `run` without `--yes` asks a person; `learnings` without `--approve` only lists.
- **Meko's memory history is read through its REST API** (`/api/v1/memories/<id>/history`); the local Meko 1.20261215.0 has no MCP tool for it yet. If the call fails, the client says so on stderr instead of showing an empty history. It also does not list `track_token_usage`, so that path is not exercised in the recorded runs.
- **Meko's extractor is optional, and its output varies.** In one recorded run it proposed 5 candidates, one with the wrong incident id; a later run over 118 turns proposed none. That is why its candidates go through the same human review, are only approved by id, and the demo does not depend on them.
- The hash chain lives in Meko: it catches edits inside the log, not someone who rewrites the whole datapack.

## License

MIT
