# IncidentTrail

**SRE agents that show their work, and never solve the same incident twice.**

[![ci](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml/badge.svg)](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml) [![Meko context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

**In 20 seconds:** three AI SRE agents (triage, remediation, postmortem) share memory in Meko. When an alert looks like an old one, they reuse the team's approved lesson only if the evidence fits, and write down why. Every decision is a Meko conversation turn that an auditor can replay and explain in one command. Teams share approved lessons through a Meko project, and the incident ledger runs on YugabyteDB.

![Same error, different cause: the lesson is accepted on the repeat and rejected on the look-alike](docs/hero.png)

| **12 / 12** | **0** | **-32%** | **2 teams** |
|---|---|---|---|
| repeats reused the right lesson (4 repeats x 3 Claude runs) | wrong lessons accepted: every look-alike was rejected in writing | model input tokens on repeats vs a fair control (all eight: -11%; look-alikes cost +8 to +24%) | share lessons through one Meko project; the other team's checks flow back into the owner's lesson history |

Scope: 8 synthetic incidents with a hidden ground-truth cause, plus 2 held-out incidents and a second failure family ([below](#beyond-the-eight-held-out-incidents-and-a-second-failure-family)), and **3 real public postmortems replayed as incidents** ([below](#three-real-public-postmortems-replayed)); and **a live alert from a running service**, end to end through Prometheus and Alertmanager ([below](#a-live-alert-end-to-end)). Remediation is simulated. Built for ContextCon "Remember Everything", theme **Show Your Work**, with **Never Solve It Twice** as the payoff.

Demo video (3:26, plays in the browser): [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/#video) · Live audit reports: [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/) · [Slides (PDF)](docs/IncidentTrail-deck.pdf) · [CI run: fresh Linux, Meko installed from scratch, demo and all tests](https://github.com/kartikey54/incident-trail/actions/workflows/ci.yml)

**Jump to:** [Meko parts](#how-each-part-of-meko-is-used) · [Explain a decision](#can-you-explain-why-the-agent-rolled-back-production-in-under-two-minutes) · [Results](#results) · [Held-out and a second failure family](#beyond-the-eight-held-out-incidents-and-a-second-failure-family) · [Real public postmortems](#three-real-public-postmortems-replayed) · [Live alert](#a-live-alert-end-to-end) · [Shared memory across teams](#shared-memory-across-teams-through-a-meko-project) · [YugabyteDB](#built-on-yugabytedb-blended-into-meko) · [Quick start](#quick-start) · [Use it on your own incidents](#use-it-on-your-own-incidents) · [Honest notes](#honest-notes) · [All the details](docs/DETAILS.md)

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

The full 45-line output (input, both rejected lessons with their Meko track records, cost, hash, Meko ids) is in [docs/DETAILS.md](docs/DETAILS.md#full-explain-inc-106-4-output). The track record under each lesson is Meko's own memory history: one memory per lesson, updated after every incident that checked it.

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

**What did it cost?** A fair A/B: same agents, runbooks, incidents and model. In the **with lessons** arm a human approved the lessons and Meko promoted them; in the **control** arm the lessons were never promoted. Model input tokens are the API's own counts, mean of 3 runs:

| | With lessons | Control | Change |
|---|---|---|---|
| **Repeats** (102, 104, 105, 107) | **28,970** | 42,876 | **-32%** |
| Look-alikes (103, 106, 108) | 38,851 | 33,568 | +8 to +24% each |
| All eight | 75,359 | 84,231 | -11% |

Per-incident numbers with ranges: [docs/DETAILS.md](docs/DETAILS.md#model-input-tokens-per-incident-3-claude-runs). Raw results: [docs/benchmark-claude.json](docs/benchmark-claude.json); the rule engine's: [docs/benchmark-rules.json](docs/benchmark-rules.json).

The look-alikes are the point. On INC-106 a person lowered the pool by hand with `kubectl`, two days after the last deploy. The pool lesson comes back on the first search; triage checks it, sees no recent deploy and a hand-made config change, and rejects it in writing. The fix is to undo that hand change, not to roll back a deploy that had nothing to do with it.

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


Rule engine over all twelve: 31 checks, **0 wrong accepts, 0 missed**; diagnosis 11 of 12 (INC-110 has no runbook, so triage says "unknown, escalate"). Re-recorded at the current code in [docs/beyond-the-eight-rules.txt](docs/beyond-the-eight-rules.txt): two fixes made after the freeze, both found on the public postmortems below, changed no lesson decision on 109 or 110. `HeldOutTest` and `BeyondPoolsTest` pin this.

**With Claude Sonnet 5.5** (one run after a Claude demo, [docs/beyond-the-eight-claude.txt](docs/beyond-the-eight-claude.txt)): INC-109 pool lesson accepted and rolled back to `chart-3.3.1`; INC-110 all lessons rejected, and Claude named the real cause the rule engine could not (the deploy tripled replicas, 4 to 12, against an unchanged pool of 16, so the database saturated); INC-111 diagnosed and fixed, disk lesson approved; INC-112 disk lesson **accepted** and reused. Over all twelve: 23 lesson checks, **0 wrong accepts, 0 missed**, diagnosis **12 of 12**.

An earlier Claude run missed the INC-112 reuse: the disk lesson, promoted seconds before, was not yet indexed, so `context_search` did not return it. Now `memory_promote` waits (bounded, 30 s) until `knowledgebase_search` returns each promoted lesson, and triage adds a `knowledgebase_search` pass over its own datapack. A test pins the wait. Four incidents is still a small set.

## Three real public postmortems, replayed

Everything above is synthetic. To see what IncidentTrail does with incidents it was not written for, three well-known published postmortems are replayed as incident files in `data/public-postmortems/`. Times, numbers and quoted error text come from each post; only the JSON layout (alert and metric names, log prefixes) is ours, and lines marked `[post]` paraphrase the published timeline. Each file links its source. The agents never see the source, the company or the published fix (a test checks this); those fields are there for you.

| Incident | Published postmortem | What happened (per the post) | Published fix |
|---|---|---|---|
| PUB-201 | GitHub, [October 21 post-incident analysis](https://github.blog/news-insights/company-news/oct21-post-incident-analysis/) (2018) | 43 s network partition during optical-equipment maintenance; Orchestrator failed MySQL primaries over to the other data center; 24 h 11 min degraded | restore from backups, resync both sites, fail back, drain queued jobs |
| PUB-202 | Cloudflare, [Details of the outage on July 2, 2019](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/) | a WAF rule with a backtracking regular expression, pushed globally at 13:42, drove edge CPU to nearly 100%; 502s everywhere | global WAF terminate at 14:07, rule rolled back, WAF re-enabled 14:52 |
| PUB-203 | Cloudflare, [Outage on November 18, 2025](https://blog.cloudflare.com/18-november-2025-outage/) | a database permissions change made a generated bot-management feature file double past a 200-feature limit; the proxy panicked (`called Result::unwrap() on an Err value`) | stop the bad file, push a known-good one, restart the proxy |

**Rule engine** (local Meko, fresh datapack; a human approved the INC-101 pool lesson and the INC-111 disk lesson first; [docs/public-postmortems-rules.txt](docs/public-postmortems-rules.txt)): both lessons **rejected in writing** on all three (6 checks, 0 wrong, 0 missed), and remediation **escalated to a human** each time instead of rolling something back. Diagnosis 0 of 3: the rule engine knows two failure families, so this shows the checks fail safe, not that they discriminate.

**Claude Sonnet 5.5** (same setup, one run; [docs/public-postmortems-claude.txt](docs/public-postmortems-claude.txt)) reads the raw evidence itself. Diagnosis **3 of 3**, compared by hand with each post's published fix (the agents never see it):

| Incident | Claude's diagnosis | Claude's chosen fix | vs the published fix |
|---|---|---|---|
| PUB-201 | 43 s partition, Orchestrator failed MySQL primaries over to the other site | read-only check of each failed-over cluster, hold changes; failback after review was its second option | right cause; more cautious than the post (which restored, resynced and failed back) |
| PUB-202 | the WAF XSS rule pushed 3 min earlier has a backtracking regex, edge CPU ~100% | revert the rule globally; a global WAF kill switch as the fallback | matches (the post killed the WAF globally, then rolled the rule back) |
| PUB-203 | a database permissions change duplicated rows, the feature file doubled past the 200 limit, the proxy panics | stop the generator, push the last known-good file, restart the proxy | matches |

The pool lesson came back on PUB-203 and was **rejected in writing** (only `recent_deploy` agreed); no lesson was wrongly reused (2 checks, 0 wrong).

**Two bugs real data found, both fixed:** `db_healthy` fired with no database metrics (PUB-201, a database failover, read "database healthy"); and after an escalation without a diagnosis the postmortem agent still proposed a lesson with root cause "unknown". `PublicPostmortemTest` pins the rule-engine behaviour (no lesson fires, it escalates, the source is hidden).

## A live alert, end to end

The incidents above are files. This one is not: a real service breaks, Prometheus notices, Alertmanager pages, and IncidentTrail takes the webhook. One command (Docker and a running Meko):

```sh
examples/live-alert/run.sh            # rule engine
examples/live-alert/run.sh claude     # Claude reads the evidence
```

`examples/live-alert/docker-compose.yml` starts four containers on 127.0.0.1: **exports-api**, a small service with a real bug (it writes export files to a 16 MiB tmpfs volume and never deletes them), a load generator, **Prometheus** (scrapes every 5 s; `VolumeAlmostFull` and `HighErrorRate` rules) and **Alertmanager**, whose webhook points at `python3 -m incident_trail receive` on the host. When the page arrives, the receiver scrapes the service's `/metrics` and reads its container logs at that moment, saves the raw webhook, scrape and logs next to the incident file, and runs the three agents. The stack stops when the run ends.

**Recorded run** (Claude Sonnet 5.5, local Meko, 2026-12-21; [docs/live-alert-claude.txt](docs/live-alert-claude.txt); raw evidence in [examples/live-alert/recorded/](examples/live-alert/recorded/)):

| Time (UTC) | What happened |
|---|---|
| 10:47:28 | the volume fills; `POST /v1/exports` goes 201 -> 500 with `OSError: [Errno 28] No space left on device` |
| 10:47:37 | Prometheus fires `VolumeAlmostFull` (warning) |
| 10:47:52 | Prometheus fires `HighErrorRate` (critical, 5xx 12.7%) |
| 10:47:57 | Alertmanager posts one grouped webhook; the receiver attaches the scrape and 95 log lines |
| by 10:48:47 | the whole run, 50 s: triage: volume 100% full, ENOSPC on writes, reads unaffected, no deploy (95%); it kept `VolumeAlmostFull` as related instead of ruling it out; remediation chose "free space on the volume" over a rollback or a restart |

What it found about IncidentTrail: a human had approved the disk lesson from INC-111 (the same failure family on another service) just before, but Meko's search for this page returned that incident's hypothesis and outcome memories, not the promoted lesson, so the lesson check did not run; the remediation agent took INC-111's fix from those memories. Retrieval for lessons written in a different voice than the new page is the next thing to fix. The fix and the verify step stay simulated, and the output says so. With the rule engine, the same path names the same cause (`tests/test_receive.py` replays the recorded webhook, scrape and logs without Docker; CI also runs the whole stack).

## Shared memory across teams, through a Meko project

One team's hard-won lesson should help the next team, and the next team's experience should flow back. `python3 -m incident_trail share` runs three teams, each with its own Meko datapack and its own agents:

- **team-payments** has INC-101 (the first pool failure). A human approves its lessons and Meko promotes them.
- **team-storefront** is filed in the same Meko project (`project_create`, `project_add_datapack`). Its triage finds the other datapacks through `datapack_describe` and `project_describe`, and searches their approved lessons with `knowledgebase_search` beside its own `context_search`.
- **team-isolated** gets the same incidents, but its datapack is not in the project.

Recorded with Claude Sonnet 5.5 ([docs/share-claude.json](docs/share-claude.json); the output is in [docs/DETAILS.md](docs/DETAILS.md#recorded-share-output-claude-sonnet-55)):

| Team | Incident | Approved lesson available | Outcome |
|---|---|---|---|
| team-storefront (in the project) | INC-102, a repeat | team-payments' pool lesson | **accepted**, cited in the plan, rollback approved |
| team-storefront (in the project) | INC-106, a look-alike | the same lesson | **rejected in writing**; the fix is to revert the hand change |
| team-isolated (outside) | INC-102 and INC-106 | none | investigated from scratch both times |

Sharing goes both ways: the reusing team writes its verdicts into the **owning** team's track record (`memory_update` on a memory in team-payments' datapack), so team-payments sees in Meko's memory history where its lesson held on another team's service and where it did not. A test covers this (`SharedAcrossTeamsTest`), and CI runs `share` on every push. One recorded Claude run, so we report the behaviour, not a token saving: on this single repeat the shared lesson saved only 2% of input tokens (6,965 vs 7,142), and the look-alike check cost 19% more than investigating without it.

## Built on YugabyteDB, blended into Meko

The incident ledger runs on **YugabyteDB** (YSQL, local `yugabyted` 2026.1.3.3). It works both ways:

- **SQL points at Meko.** Every ledger row (incident, decision, lesson, lesson check) carries the Meko conversation or message id that explains it. The auditor's question is one join (`python3 -m incident_trail audit-sql`).
- **Meko reads the SQL.** After every incident, a summary computed from the ledger (incidents per diagnosed cause, how fast, which lesson was reused) is uploaded to the Meko knowledge base, replacing the previous one. So one `context_search` answers a numbers question next to the decisions themselves.
- **The scores are SQL.** `scores` joins `it_lesson_checks` to `it_lessons` and `it_incidents` to count right and wrong lesson decisions. `lesson <id>` joins the ledger's citations to Meko's memory history.

The SQL and its output, `ask` and `lesson` are in [docs/DETAILS.md](docs/DETAILS.md#yugabytedb-the-audit-sql-and-its-output). The same code runs on plain Postgres, and on SQLite when `DATABASE_URL` is not set. Also there: [Claude Code reading the same datapack over MCP](docs/DETAILS.md#one-memory-any-client), [Meko's own memory extractor behind the same human gate](docs/DETAILS.md#mekos-own-memory-extractor-behind-the-same-human-gate), the [architecture diagram](docs/DETAILS.md#architecture), [all commands](docs/DETAILS.md#commands) and the [project layout](docs/DETAILS.md#project-layout).

## Screenshots

| INC-106 in Meko: the lesson check is a traced turn | Track records: Meko memories updated after each incident |
|---|---|
| ![INC-106 triage conversation in Meko](docs/screenshots/meko-inc106-triage.png) | ![Track record memories](docs/screenshots/meko-track-records.png) |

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

**Live, from Alertmanager.** `receive` is a webhook receiver: point an Alertmanager `webhook_configs` URL at it and every firing notification becomes an incident with the evidence taken when it arrived ([the live example](#a-live-alert-end-to-end) wires this up):

```sh
python3 -m incident_trail --model claude receive --port 9095 \
    --metrics-url http://my-service:8080/metrics \
    --logs-cmd "kubectl logs deploy/my-service --since=15m" --run
```

It answers Alertmanager with 200 before the agents start, ignores resolved-only notifications, binds 127.0.0.1 unless told otherwise, and writes a failed scrape or logs command into the evidence instead of hiding it. Without `--yes` it asks you before the (simulated) fix.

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

## Tests

```sh
python3 -m unittest discover -s tests -v
```

42 tests: signal detection on every incident (including raw Prometheus text and `pg_stat_activity`), the held-out pair, the disk-full family, the three public postmortems, lesson matching over the whole sequence against the ground truth, the Alertmanager `ingest` mapping, the live `receive` path on the recorded webhook, scrape and logs, the hash chain, SQL scores, and the wait for a promoted lesson to become searchable. End-to-end tests run against a real Meko in throwaway datapacks (reuse and rejection in the trace, track-record history, tampering, reject-then-resume, sharing across teams); they skip themselves when no Meko is running, and CI runs them all. Full list: [docs/DETAILS.md](docs/DETAILS.md#tests-in-detail).

## Honest notes

- **Most data is synthetic.** 12 incidents are synthetic; 3 replay published postmortems from their public timelines (not raw production logs); 1 is a live alert from a small service built to fail (its alert, scrape and logs are real; the service is a toy). Nothing touches real infrastructure: "execute" is simulated and the after-fix metrics come from the incident file.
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
