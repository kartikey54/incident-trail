# IncidentTrail

**SRE agents that show their work, and never solve the same incident twice.**

[![Meko context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

Built for ContextCon "Remember Everything". Themes: **Show Your Work** (auditability), with **Never Solve It Twice** as the payoff.

Demo video (2:33): [youtu.be/vg19_G3QG1E](https://youtu.be/vg19_G3QG1E) (also attached to the [v1.0 release](https://github.com/kartikey54/incident-trail/releases/tag/v1.0)) · Live audit report: [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/) · [Slides (PDF)](docs/IncidentTrail-deck.pdf)

---

## The story

It is 2 PM. `checkout-api` starts returning 5xx. Three alerts fire at once.

On-call opens a chat with an AI agent. It finds the cause. Someone rolls back. Everyone goes home.

A week later, `payments-api` breaks the same way. A different agent, a different engineer. Nobody remembers. The investigation starts from zero.

And when the auditor asks *"why did the agent roll back production?"*, the only answer is a chat log that nobody saved.

IncidentTrail fixes both problems with one shared Meko datapack:

1. **Three agents, one memory.** A triage agent, a remediation agent and a postmortem agent hand work to each other through Meko, not through code.
2. **Every decision is traced.** Each step is a Meko conversation turn with its input, output, reasoning, plan, the exact context it used (with the cited text), the evidence hashes and tokens. Each turn also carries a hash over its content, its citations and evidence, and the previous turn's hash, so edits inside the log are detectable (the chain lives in Meko, so it does not stop someone who can rewrite the whole datapack).
3. **Humans approve what matters.** Production changes need an on-call approval. Lessons need a human review before they become team knowledge.
4. **The team learns.** Approved lessons are promoted to collective memory. The next similar incident finds them on the first search.
5. **Anyone can audit it.** A separate process rebuilds the whole decision log from the Meko datapack alone, re-hashes every piece of evidence, checks the hash chain, and explains any decision in plain English.

## What happens in the demo

| | INC-101 `checkout-api` (first time) | INC-102 `payments-api` (a week later) |
|---|---|---|
| What the agents know | 7 runbooks | 7 runbooks **+ 1 approved lesson from INC-101** |
| Triage | stores evidence, searches, rules out 2 noisy alerts, diagnoses | finds the lesson on its first search, diagnoses at once |
| Remediation | weighs 3 options, picks rollback, asks a human | reads the lesson triage matched, one option, asks a human |
| Postmortem | writes it, proposes 2 lessons | writes it, records a *confirmation* instead of a duplicate lesson |
| Agent steps | 12 | 11 |
| Simulated minutes to mitigate | 32 | 12 |
| Context tokens sent to the reasoner | 2,237 | 1,750 |
| Same calls with no memory (every runbook + all data + past traces) | 10,504 | 16,052 |

Numbers come from `python -m incident_trail report` after `demo`. Read [the honest notes](#honest-notes) before quoting them.

## Screenshots

| Meko conversation view: one trace per agent | Meko collective memory: approved lessons |
|---|---|
| ![Decision trace in Meko](docs/screenshots/meko-conv.png) | ![Promoted lessons](docs/screenshots/meko-memories-promoted.png) |

## Architecture

```mermaid
flowchart LR
    subgraph agents["Agents (Python, any model)"]
        T["Triage agent"] --> R["Remediation agent"] --> P["Postmortem agent"]
        H(["On-call human"])
        R -. "approve change?" .-> H
        P -. "approve lessons?" .-> H
    end

    subgraph meko["Meko datapack: incident-trail"]
        KB[("Knowledge base<br/>runbooks + promoted lessons")]
        MEM[("Memory<br/>hypotheses, outcomes, lessons")]
        CONV[("Conversations<br/>one per agent per incident<br/>= decision traces")]
        ART[("Artifacts<br/>evidence + postmortems, by sha256")]
    end

    T -- "artifact_put, context_search, memory_add" --> meko
    R -- "memory_search, context_search, memory_add" --> meko
    P -- "memory_search, artifact_put, memory_add" --> meko
    H -- "memory_promote" --> MEM
    T & R & P -- "conversation_add_message<br/>(input, output, reasoning, plan, citations, evidence, tokens, latency)" --> CONV

    PG[("Postgres ledger<br/>incidents, decisions<br/>each row points at a Meko message")]
    T & R & P --> PG

    AUD["Auditor process<br/>replay · explain · ask · resume"] -- "conversation_get, artifact_get, context_search" --> meko
```

**Two stores, two jobs.** Meko holds meaning: what the agents saw, said, used and learned. Postgres holds the hard numbers an SRE lead queries: time to mitigate, steps, tokens, approvals. Every Postgres row carries the Meko conversation and message id that explains it.

### How each part of Meko is used

| Meko part | In IncidentTrail |
|---|---|
| **Knowledge** | 7 runbooks uploaded with `knowledgebase_upload_file`. Triage and remediation search them with `context_search`. |
| **Memory** | Triage writes its hypothesis with `memory_add` (metadata: incident, kind, confidence). Remediation reads it back with `memory_search` + metadata `filters`. No hand-off in code. |
| **Learning** | The postmortem agent proposes lessons as memories. A human reviews them. `memory_promote` moves them into collective memory and the knowledge base. |
| **Sharing context to improve it** | INC-102's first `context_search` returns the promoted lesson from INC-101. Triage skips the broad investigation. The postmortem records a confirmation instead of a duplicate. |
| **Conversations + decision traces** | One conversation per agent per incident, plus one for the human review. Each step is a `conversation_add_message` with `input`, `output`, `reasoning`, `plan` and metadata: citations with the cited text, evidence hashes, tokens, elapsed time, simulated clock, and a hash chained to the previous turn. |
| **Artifacts** | Alerts, logs, deploys, metrics and the postmortem are stored with `artifact_put`. The audit re-fetches each with `artifact_get` and re-hashes it. |
| **Datapacks** | One datapack per team (`incident-trail`). `datapack_create`, `datapack_update`, `datapack_list`, `datapack_delete`. |
| **Postgres** | The incident ledger (`DATABASE_URL=postgresql://...`). YugabyteDB's YSQL speaks the same protocol. Tested with PostgreSQL 16. |
| **Metrics** | `report` adds Meko's own `datapack_metrics`: searches, datapack size, Meko's token-savings estimate and relevance. |

The demo makes about 110 Meko tool calls across 17 tools.

## Quick start

You need Python 3.9+ and Meko. Nothing else: the core uses only the standard library.

```sh
# 1. Meko, locally (Apple Silicon Mac or Linux)
curl -fsSL https://mekodata.ai/install.sh | sh
meko start                      # MCP at http://127.0.0.1:7777/mcp

# 2. IncidentTrail
git clone https://github.com/kartikey54/incident-trail && cd incident-trail
python3 -m incident_trail demo  # about 5 seconds
```

`demo` resets the datapack, loads the runbooks, runs INC-101, approves its lessons, runs INC-102, prints the report and replays INC-102 from Meko.

**Meko Cloud instead of local:** set `MEKO_MCP_URL=https://mcp.mekodata.ai/mcp` and `MEKO_API_KEY=<your key>`. The client speaks the same MCP tools and handles Cloud's event-stream replies. (The recorded demo ran on local Meko.)

**Postgres ledger instead of SQLite:**

```sh
pip install "psycopg[binary]"
export DATABASE_URL=postgresql://user:pass@host:5432/db   # Postgres or YugabyteDB YSQL
python3 -m incident_trail demo
```

**A real model instead of the rule engine:**

```sh
export ANTHROPIC_API_KEY=...            # optional: ANTHROPIC_BASE_URL, INCIDENT_TRAIL_MODEL
python3 -m incident_trail --model claude demo
```

## Commands

```sh
python3 -m incident_trail seed                       # datapack + runbooks
python3 -m incident_trail run INC-101                # asks you to approve the rollback
python3 -m incident_trail run INC-101 --resume --yes # continue a stopped run from its Meko trace
python3 -m incident_trail learnings INC-101 --approve
python3 -m incident_trail run INC-102 --yes
python3 -m incident_trail report                     # SQL ledger
python3 -m incident_trail replay INC-101 --html audit.html
python3 -m incident_trail explain INC-101 6          # plain English, one decision
python3 -m incident_trail ask "why did we roll back checkout-api?"
python3 -m incident_trail reset
```

### Explain one decision in under two minutes

This is INC-102's plan step. The lesson from INC-101 is right there, with who approved the change.

```
$ python3 -m incident_trail explain INC-102 5
Decision #5 of INC-102: the remediation agent chose a fix.

  It was given:   hypothesis + runbooks + learnings
  It decided:     chosen: roll back payments-api to v3.1.4 (deployctl rollback payments-api --to v3.1.4)
  Because:        * roll back payments-api to v3.1.4: a deploy in the last 30 minutes lowered the pool size; rollback restores code and config; the same fix was approved as team knowledge after an earlier incident
  It relied on:
    - shared memory (memory:0d7e5766-6776): INC-102 hypothesis (97%): Connection pool exhausted: v3.2.0 lowered spring.datasource.hikari.maximumPoolSize from 40 to 4. Signals: repeated pool timeout errors
    - approved team lesson (learning:8e84e5a1-27): Pattern: API 5xx after a deploy, logs full of connection pool timeouts ('timeout acquiring connection', 'Connection is not available'), pool saturated, database
    - runbook (kb:d952f09e-576f-4f9): Document: db-connection-pool Section: Runbook: database connection pool exhaustion > Mitigation  - If a deploy in the last 30 minutes changed the pool size, rol
  Next it planned: deployctl rollback payments-api --to v3.1.4
  Human sign-off: APPROVED by on-call engineer (--yes)
  Cost:           848 context tokens, reasoner rules
  Integrity:      turn hash 91397d5a95633ff2... chained to the previous decision
  Meko record:    conversation d6f3fc4451c7972813e4a35d069f66dc, message e4e8b6cc03b646af5e4d4f7e7a40fabc
```

### Stop and resume

Say no at the approval prompt. The run stops and the rejection is recorded. `run INC-101 --resume` reads the trace back from Meko, skips the agents that already finished, restores the evidence hashes, step counter, tokens and hash chain, and continues. The audit shows the rejected attempt and the approved one. A test covers this.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Unit tests cover the reasoner, the ledger and the MCP client (JSON and event-stream replies, in-band errors). The end-to-end tests run against a real Meko in throwaway datapacks. One checks that INC-102 finds the promoted lesson, builds its plan on it, takes fewer steps and tokens, that every evidence hash and the hash chain verify, and that the human lesson approval is explainable. The other rejects a rollback, resumes from the trace and checks nothing ran twice. They skip themselves when no Meko is running.

## Project layout

```
incident_trail/
  meko.py       MCP client (stdlib only, local or Cloud)
  agents.py     the three agents, the trace, resume
  reasoner.py   rule reasoner + optional Claude reasoner, one prompt builder
  ledger.py     SQL ledger (SQLite or Postgres)
  replay.py     replay, evidence check, explain, ask, HTML audit report
data/
  runbooks/     7 synthetic runbooks
  incidents/    2 synthetic incidents (alerts, logs, deploys, metrics)
docs/           generated audit reports
tests/
```

## Honest notes

- **All data is synthetic.** Services, alerts, logs and runbooks were written for this demo.
- **Nothing touches real infrastructure.** "Execute" is simulated. The after-fix metrics come from the incident file.
- **The default reasoner is a small rule engine**, so the demo is reproducible and needs no model key. The Claude reasoner sends the same prompt and gets the same JSON shape back. Both write the same trace format. Claude mode was run end to end against both incidents; the recorded demo uses the rule engine. In that Claude run the remediation agent cited the INC-101 outcome memory, but the stricter known-pattern match did not fire, so INC-102 did not get shorter. Tuning that is open work.
- **Minutes to mitigate are simulated** from a fixed cost per step type (for example, ruling out alerts costs 9 minutes). They show the shape of the gain, not a measurement.
- **Tokens are estimates**: prompt characters divided by 4 for the rule reasoner, and the API's reported input tokens for Claude. The baseline is what the same calls would send with no memory: every runbook, all incident data and all past traces. It is one deterministic run, not a benchmark.
- **The approvals in `demo` are automatic** (the rollback and the lessons), and the trace records them as automatic. `run` without `--yes` asks a person; `learnings` without `--approve` only lists.

## License

MIT
