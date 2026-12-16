# IncidentTrail

**SRE agents that show their work, and never solve the same incident twice.**

[![Meko context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

Built for ContextCon "Remember Everything". Themes: **Show Your Work** (auditability), with **Never Solve It Twice** as the payoff.

Demo video: see the [latest release](https://github.com/kartikey54/incident-trail/releases/latest) · Live audit report: [kartikey54.github.io/incident-trail](https://kartikey54.github.io/incident-trail/)

---

## The story

It is 2 PM. `checkout-api` starts returning 5xx. Three alerts fire at once.

On-call opens a chat with an AI agent. It finds the cause. Someone rolls back. Everyone goes home.

A week later, `payments-api` breaks the same way. A different agent, a different engineer. Nobody remembers. The investigation starts from zero.

And when the auditor asks *"why did the agent roll back production?"*, the only answer is a chat log that nobody saved.

IncidentTrail fixes both problems with one shared Meko datapack:

1. **Three agents, one memory.** A triage agent, a remediation agent and a postmortem agent hand work to each other through Meko, not through code.
2. **Every decision is traced.** Each step is a Meko conversation turn with its input, output, reasoning, plan, the exact context it used, the evidence hashes, tokens and latency.
3. **Humans approve what matters.** Production changes need an on-call approval. Lessons need a human review before they become team knowledge.
4. **The team learns.** Approved lessons are promoted to collective memory. The next similar incident finds them on the first search.
5. **Anyone can audit it.** A separate process rebuilds the whole decision log from Meko alone, re-hashes every piece of evidence, and explains any decision in plain English.

## What happens in the demo

| | INC-101 `checkout-api` (first time) | INC-102 `payments-api` (a week later) |
|---|---|---|
| What the agents know | 7 runbooks | 7 runbooks **+ 1 approved lesson from INC-101** |
| Triage | stores evidence, searches, rules out 2 noisy alerts, diagnoses | finds the lesson on its first search, diagnoses at once |
| Remediation | weighs 3 options, picks rollback, asks a human | one option, backed by the lesson, asks a human |
| Postmortem | writes it, proposes 2 lessons | writes it, records a *confirmation* instead of a duplicate lesson |
| Agent steps | 12 | 11 |
| Simulated minutes to mitigate | 32 | 12 |
| Context tokens sent to the reasoner | 2,237 | 1,663 |
| Same calls with no memory (every runbook + all data + past traces) | 10,504 | 15,801 |

Numbers come from `python -m incident_trail report` after `demo`. Read [the honest notes](#honest-notes) before quoting them.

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
| **Conversations + decision traces** | One conversation per agent per incident. Each step is a `conversation_add_message` with `input`, `output`, `reasoning`, `plan` and metadata: citations with the cited text, evidence hashes, tokens, latency, simulated clock. |
| **Artifacts** | Alerts, logs, deploys, metrics and the postmortem are stored with `artifact_put`. The audit re-fetches each with `artifact_get` and re-hashes it. |
| **Datapacks** | One datapack per team (`incident-trail`). `datapack_create`, `datapack_update`, `datapack_list`, `datapack_delete`. |
| **Postgres** | The incident ledger (`DATABASE_URL=postgresql://...`). YugabyteDB's YSQL speaks the same protocol. |

The demo makes about 100 Meko tool calls across 16 tools.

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

```
$ python3 -m incident_trail explain INC-101 6
Decision #6 of INC-101: the remediation agent chose a fix.

  It was given:   hypothesis + runbooks + learnings
  It decided:     chosen: roll back checkout-api to v2.13.2 (deployctl rollback checkout-api --to v2.13.2);
                  rejected: raise the pool size by hand (runbook says not to: hides the real change and drifts from git);
                  rejected: restart pods (no leak suspected; the low pool size would come straight back)
  It relied on:
    - shared memory (memory:e241ffac-3162): (triage-agent) INC-101 hypothesis (95%): Connection pool exhausted:
      v2.14.0 lowered DB_POOL_MAX from 50 to 5 ...
    - runbook (kb:0f708853-1cf3-427): ... Mitigation - If a deploy in the last 30 minutes changed the pool size, roll back ...
  Next it planned: deployctl rollback checkout-api --to v2.13.2
  Human sign-off: APPROVED by on-call engineer (--yes)
  Meko record:    conversation 27b90c2e..., message ...
```

### Stop and resume

Say no at the approval prompt. The run stops and the rejection is recorded. `run INC-101 --resume` reads the trace back from Meko, skips the agents that already finished, restores the evidence hashes and the step counter, and continues. The audit shows the rejected attempt and the approved one.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Unit tests cover the reasoner, the ledger and the MCP client (JSON and event-stream replies, in-band errors). The end-to-end test runs both incidents against a real Meko in a throwaway datapack and checks that INC-102 uses the promoted lesson, takes fewer steps and tokens, and that every evidence hash verifies. It skips itself when no Meko is running.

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
- **The default reasoner is a small rule engine**, so the demo is reproducible and needs no model key. The Claude reasoner sends the same prompt and gets the same JSON shape back. Both write the same traces.
- **Minutes to mitigate are simulated** from a fixed cost per step type (for example, ruling out alerts costs 9 minutes). They show the shape of the gain, not a measurement.
- **Tokens are estimates**: prompt characters divided by 4 for the rule reasoner, and the API's reported input tokens for Claude. The baseline is what the same calls would send with no memory: every runbook, all incident data and all past traces. It is one deterministic run, not a benchmark.
- **The approvals in `demo` are automatic** (the rollback and the lessons), and the trace records them as automatic. `run` without `--yes` asks a person; `learnings` without `--approve` only lists.

## License

MIT
