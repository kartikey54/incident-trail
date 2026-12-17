# IncidentTrail

**SRE agents that show their work, and never solve the same incident twice.**

[![Meko context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

Built for ContextCon "Remember Everything". Themes: **Show Your Work** (auditability), with **Never Solve It Twice** as the payoff. Built on **Meko** for context and **YugabyteDB** for the incident ledger.

Demo video (3:15): [youtu.be/gB_J8a3tBmA](https://youtu.be/gB_J8a3tBmA) (mp4 on the [v2.0 release](https://github.com/kartikey54/incident-trail/releases/tag/v2.0)) · Live audit reports: [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/) · [Slides (PDF)](docs/IncidentTrail-deck.pdf)

---

## Can you explain why the agent rolled back production, in under two minutes?

With IncidentTrail you can. Every decision is a Meko conversation turn with what the agent was given, what it decided, why, the exact context it relied on, the evidence hashes, the human sign-off and what it cost. One command turns any decision into plain English:

```
$ python3 -m incident_trail explain INC-102 6
Decision #6 of INC-102: the remediation agent chose a fix.

  It decided:     chosen: Roll back payments-api from v3.2.0 to the previous version v3.1.4, which restores
                  maximumPoolSize to 40, as prescribed by the approved learning for this cause
  It relied on:
    - shared memory (memory:9bebfef9-4a8c): INC-102 hypothesis (96%): Deploy v3.2.0 cut
      spring.datasource.hikari.maximumPoolSize from 40 to 4, saturating the HikariCP pool ...
    - approved team lesson (learning:414e54b8-f5): When 5xx errors begin shortly after a deploy, logs show
      'timeout acquiring connection from pool' with active equal to max, and the database is healthy ...
  Human sign-off: APPROVED by on-call engineer (--yes)
  Cost:           1199 model input tokens, 201 output (measured by the model API); model claude-sonnet-5-5
  Integrity:      turn hash ce5ff34cf8469627... chained to the previous decision
  Meko record:    conversation d6f3fc4451c7972813e4a35d069f66dc, message a6da4d00fcf7046ea1e9f4bf60e934a8
```

## The story

It is 2 PM. `checkout-api` starts returning 5xx. On-call asks an AI agent, it finds the cause, someone rolls back. A week later `payments-api` breaks the same way. Nobody remembers, and the investigation starts from zero. Then `orders-api` throws the *same* pool timeout errors for a completely different reason, and a careless memory would roll back the wrong thing.

And when the auditor asks *"why did the agent roll back production?"*, the only answer is a chat log nobody saved.

IncidentTrail runs three agents (triage, remediation, postmortem) on one shared Meko datapack:

1. **Three agents, one memory.** The agents hand work to each other through Meko memory, not through code.
2. **Every decision is traced** as a Meko conversation turn, with a hash chained to the previous turn so later edits show up.
3. **Humans approve what matters.** Production changes need an on-call approval. Lessons need a human review before they become team knowledge.
4. **The team learns, carefully.** Approved lessons are promoted to collective memory. Before reusing one, triage checks it against the evidence and writes down why it fits, or why it does not.
5. **Anyone can audit it.** A separate process rebuilds the decision log from Meko alone, re-hashes the evidence and explains any decision. Any MCP client can ask the same datapack questions.

## Results: a fair A/B over four incidents

Same agents, same runbooks, same incidents, same model (Claude Sonnet 5.5). The only difference: in the **with lessons** arm a human approved the lessons and Meko promoted them; in the **control** arm the lessons were written but never promoted. Run it yourself with `python3 -m incident_trail --model claude benchmark`.

| Incident | What it is | Sim. minutes to mitigate (with / control) | Model input tokens, measured (with / control) | What memory did |
|---|---|---|---|---|
| INC-101 `checkout-api` | first time: a deploy lowered `DB_POOL_MAX` | 32 / 32 | 6,150 / 6,090 | nothing to reuse yet; 2 lessons proposed and approved |
| INC-102 `payments-api` | repeat, other service, Hikari config key | **13 / 32** | **5,695 / 7,143** (-20%) | lesson accepted; alert triage and option weighing skipped |
| INC-103 `orders-api` | **look-alike**: same pool timeouts, but a runaway batch query | 33 / 32 | 10,180 / 9,395 (+8%) | **lesson rejected, with the reason**; correct fix (terminate the session, not roll back) |
| INC-104 `inventory-api` | repeat, Python stack, new log text | **13 / 32** | **6,008 / 9,056** (-34%) | lesson accepted again; no duplicate lesson written |
| Total | | 91 / 128 | 28,033 / 31,684 (-12%) | 0 wrong reuses, 0 duplicate lessons, 0 model fallbacks |

The look-alike is the point. Pool timeout errors appear in INC-103 too, and the pool lesson comes back on the first search. The triage agent checks it, sees a saturated database, 37 lock waits and no recent deploy, and rejects it in writing:

![The lesson rejection in the audit report](docs/screenshots/audit-inc103-match.png)

Raw results: [docs/benchmark-claude.json](docs/benchmark-claude.json) and the reproducible rule-engine run [docs/benchmark-rules.json](docs/benchmark-rules.json) (same shape: 13 vs 32 minutes on repeats, lesson rejected on the look-alike, 12,984 vs 15,386 estimated tokens).

## Built on YugabyteDB

The incident ledger runs on **YugabyteDB** (YSQL, local `yugabyted`, version 2026.1.3.3). Meko holds the meaning; YugabyteDB holds the numbers an SRE lead queries, and every row points at the Meko message that explains it. This is the auditor's question as one SQL join (`python3 -m incident_trail audit-sql`):

```sql
SELECT i.incident_id, i.service, a.summary AS approval, i.minutes_to_mitigate AS sim_min,
       i.model_tokens_in AS tokens_in, COALESCE(i.known_pattern, '-') AS reused_lesson,
       p.summary AS plan, p.meko_message_id AS plan_message, a.meko_message_id AS approval_message
FROM it_incidents i
JOIN it_decisions a ON a.arm = i.arm AND a.incident_id = i.incident_id AND a.step = 'approval'
JOIN it_decisions p ON p.arm = i.arm AND p.incident_id = i.incident_id AND p.step = 'plan'
WHERE i.arm = 'main' ORDER BY i.incident_id
```

```
  INC-102  payments-api   APPROVED by on-call engineer (--yes)
           plan: chosen: Roll back payments-api from v3.2.0 to the previous version v3.1.4, which restores maximumPoo
           13 sim. min, 5,180 model tokens, reused lesson learning:414e54b8; Meko messages: plan a6da4d00, approval a1cf0a5d
  INC-103  orders-api     APPROVED by on-call engineer (--yes)
           plan: chosen: Terminate the runaway nightly-reconcile session (pid 48121) that holds row locks and blocks
           33 sim. min, 10,147 model tokens, reused lesson -; Meko messages: plan 7be5e9a8, approval 7cd93117
  (yugabytedb: PostgreSQL 15.12-YB-2026.1.3.3-b0)
```

The same code runs on plain Postgres, and on SQLite when `DATABASE_URL` is not set.

## One memory, any client

The agents are Python, but the datapack is plain Meko, so an off-the-shelf MCP client can read the same context. `scripts/ask-with-claude-code.sh` points Claude Code at Meko (MCP only, no other tools) and asks why `payments-api` was rolled back. Its answer ([docs/claude-code-answer.txt](docs/claude-code-answer.txt)), built only from Meko:

> **Why:** The payments-api v3.2.0 deploy cut Hikari `maximumPoolSize` from 40 to 4 ... Triage hypothesis is memory 9bebfef9 (INC-102, 96% confidence). We rolled back to v3.1.4.
> **Approved by:** The on-call engineer ... (message a1cf0a5d) ...
> **Lesson reused:** `learning:414e54b8-...` ... Remediation chose the rollback "as prescribed by the approved learning" (message a6da4d00).

## Screenshots

| INC-103 in Meko: the lesson check is a traced turn | Meko collective memory: lessons a human approved |
|---|---|
| ![INC-103 triage conversation in Meko](docs/screenshots/meko-inc103-lesson-rejected.png) | ![Collective memory](docs/screenshots/meko-collective-lessons.png) |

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
        KB[("Knowledge base<br/>runbooks + promoted lessons")]
        MEM[("Memory<br/>hypotheses, outcomes, proposed lessons")]
        CONV[("Conversations<br/>one per agent per incident<br/>= decision traces")]
        ART[("Artifacts<br/>evidence + postmortems, by sha256")]
    end

    T -- "artifact_put, context_search, memory_add" --> meko
    R -- "memory_search + filters, context_search, memory_add" --> meko
    P -- "memory_search + filters, artifact_put, memory_add" --> meko
    H -- "memory_promote (per lesson)" --> MEM
    T & R & P -- "conversation_add_message<br/>(input, output, reasoning, plan, citations, lesson checks, evidence, tokens)" --> CONV

    YB[("YugabyteDB ledger (YSQL)<br/>incidents, decisions<br/>each row points at a Meko message")]
    T & R & P --> YB

    AUD["Auditor process<br/>replay · explain · ask · resume"] -- "conversation_get, artifact_get, context_search" --> meko
    CC["Any MCP client<br/>(Claude Code)"] -- "MCP" --> meko
```

### How each part of Meko is used

| Meko part | In IncidentTrail |
|---|---|
| **Knowledge** | 7 runbooks uploaded with `knowledgebase_upload_file`; indexing is awaited and a timeout is an error, not a silent pass. |
| **Memory** | Triage writes its hypothesis with `memory_add` (metadata: incident, kind, cause type, signals, matched lesson). Remediation and postmortem read it back with `memory_search` and metadata `filters`. No hand-off in code. |
| **Learning** | The postmortem agent proposes lessons, each built from that incident's own evidence and tagged with a symptom signature. A human approves or rejects each one (`learnings INC-103 --approve <id> --reject <id>`). `memory_promote` makes the approved ones collective memory. |
| **Sharing context to improve it** | Triage runs `context_search` twice (the page as written, and the symptoms as named signals). Each approved lesson that comes back is checked against the evidence and accepted or rejected, with the reason traced. |
| **Conversations + decision traces** | One conversation per agent per incident, plus one per human review. Each step is a `conversation_add_message` with `input`, `output`, `reasoning`, `plan` and metadata: citations with their text, lesson checks, evidence hashes, model tokens, and a hash over all of it chained to the previous turn. |
| **Artifacts** | Alerts, logs, deploys, metrics and the postmortem, stored with `artifact_put`; the auditor re-fetches each with `artifact_get` and re-hashes it. |
| **Datapacks** | One datapack per team; the benchmark keeps two side by side. |
| **Postgres** | The incident ledger on YugabyteDB YSQL. |
| **Metrics** | `report` adds Meko's own `datapack_metrics` (searches, context size, Meko's token-savings estimate, relevance). If the Meko server offers `track_token_usage`, every model call reports its measured tokens through it. |

A full demo run makes about 190 Meko calls across 17 tools.

## Quick start

You need Python 3.9+ and Meko. The core uses only the standard library.

```sh
# 1. Meko, locally (Apple Silicon Mac or Linux)
curl -fsSL https://mekodata.ai/install.sh | sh
meko start                      # starts Meko and its context engine; check with `meko status`

# 2. IncidentTrail
git clone https://github.com/kartikey54/incident-trail && cd incident-trail
python3 -m incident_trail doctor   # 1-2 s: Meko, context engine, indexing, ledger
python3 -m incident_trail demo     # about 10 s with the rule engine
```

`doctor` (also run at the start of `demo` and `benchmark`) stops with one plain sentence when something is wrong, for example when Meko runs without its context engine.

**With Claude (the recorded demo):**

```sh
export ANTHROPIC_API_KEY=...                 # optional: ANTHROPIC_BASE_URL for a proxy, INCIDENT_TRAIL_MODEL
python3 -m incident_trail --model claude demo        # about 1 minute
python3 -m incident_trail --model claude benchmark   # about 2 minutes, writes docs/benchmark-claude.json
```

**With YugabyteDB (or Postgres):**

```sh
pip install "psycopg[binary]"
./bin/yugabyted start --advertise_address=127.0.0.1    # from the YugabyteDB tarball, no Docker needed
export DATABASE_URL=postgresql://yugabyte:yugabyte@127.0.0.1:5433/yugabyte
python3 -m incident_trail demo && python3 -m incident_trail audit-sql
```

**Meko Cloud instead of local:** set `MEKO_MCP_URL=https://mcp.mekodata.ai/mcp` and `MEKO_API_KEY`. (The recorded runs used local Meko.)

## Commands

```sh
python3 -m incident_trail doctor
python3 -m incident_trail seed
python3 -m incident_trail run INC-101                # asks you to approve the fix
python3 -m incident_trail run INC-101 --resume --yes # continue a stopped run from its Meko trace
python3 -m incident_trail learnings INC-101 --approve            # or --approve <id> --reject <id>
python3 -m incident_trail report                     # SQL ledger + Meko datapack_metrics
python3 -m incident_trail audit-sql                  # approvals joined to Meko message ids
python3 -m incident_trail replay INC-103 --html audit.html
python3 -m incident_trail explain INC-103 3          # why the pool lesson was rejected
python3 -m incident_trail ask "why did we roll back payments-api?"
python3 -m incident_trail benchmark                  # the A/B above
python3 -m incident_trail reset
```

### Stop and resume

Say no at the approval prompt. The run stops and the rejection is recorded. `run INC-101 --resume` rebuilds the run state from the Meko trace, skips the agents that already finished and continues the hash chain. A test covers this.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

18 tests. Unit tests cover signal detection on all four incidents, lesson matching (accepts the repeats, rejects the look-alike, never matches a guardrail), diagnosis and plans per cause, lessons built from the incident's own data, the hash covering plan and cited text, the ledger's audit join, and the MCP client. End-to-end tests run against a real Meko in throwaway datapacks: lesson reuse on a repeat and rejection on the look-alike with the reason in the trace, tampering with a cited text or a plan breaking the chain, and reject-then-resume. They skip themselves when no Meko is running.

## Project layout

```
incident_trail/
  meko.py       MCP client (stdlib only, local or Cloud)
  agents.py     the three agents, lesson checks, the trace, resume, human review
  reasoner.py   evidence -> named signals; Claude reasoner + rule reasoner, one prompt builder
  ledger.py     SQL ledger (YugabyteDB / Postgres / SQLite) and the audit query
  replay.py     replay, evidence check, hash chain, explain, ask, HTML audit report
  __main__.py   CLI: doctor, demo, benchmark, report, audit-sql, ...
data/
  runbooks/     7 synthetic runbooks
  incidents/    4 synthetic incidents (alerts, logs, deploys, metrics)
docs/           audit reports, benchmark results, screenshots
scripts/        ask-with-claude-code.sh
tests/
```

## Honest notes

- **All data is synthetic** and nothing touches real infrastructure: "execute" is simulated and the after-fix metrics come from the incident file.
- **Evidence extraction is code; judgment is the model.** `detect_signals` turns logs, metrics and deploys into named signals. In Claude mode, matching lessons, ruling out alerts, diagnosing, planning and writing lessons are Claude's answers. The rule engine is a transparent fallback for offline runs and CI; it gives the same shape of result.
- **Minutes to mitigate are simulated** from a fixed cost per step type (ruling out alerts costs 9 minutes, checking a lesson 1). They show where time goes, not a measurement.
- **Claude tokens are the API's own counts**, sent through a local proxy that adds a small fixed prompt to every call; both arms pay it. Rule-engine tokens are prompt characters / 4.
- **Checking lessons is not free.** On the look-alike, the check costs one extra step and about 8% more tokens than the control. That is the price of not reusing a wrong lesson.
- **The approvals in `demo` and `benchmark` are automatic**, and the trace says so (`--yes`). `run` without `--yes` asks a person; `learnings` without `--approve` only lists.
- **The local Meko used here (1.20261215.0) does not list `track_token_usage`**, so that path is not exercised in the recorded runs; token numbers come from the model API and from Meko's `datapack_metrics`.
- **If `memory_search` finds nothing above Meko's similarity floor**, the agents list memories and filter on the same metadata instead, print a "fallback" line and record it in the trace. No fallback fired in the recorded runs.
- The hash chain lives in Meko: it catches edits inside the log, not someone who rewrites the whole datapack.

## License

MIT
