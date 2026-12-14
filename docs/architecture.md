# Architecture

One Python process, one SQLite file, Docker, and a reverse proxy. No agent framework, no
workflow engine.

```
                       ┌──────────── host ────────────────────────────────────────┐
 Linear / specs/*.md ─>│ orchestrator loop (specfactory run)                      │
                       │   intake → planner → [human approves] → dispatcher       │
                       │   → agent attempt → gates → reviewer → publisher → PR    │──> GitHub
                       │          │                 │                             │
                       │   SQLite state, JSONL traces, scenario logs              │
                       └──────────┼─────────────────┼─────────────────────────────┘
                                  │ docker run      │ docker run --network none
                    ┌─────────────▼──────┐   ┌──────▼──────────────┐
                    │ agent sandbox      │   │ gate sandboxes      │
                    │ pi coding agent    │   │ build, lint, tests, │
                    │ /workspace = clone │   │ hidden scenarios    │
                    └─────────┬──────────┘   └─────────────────────┘
          specfactory-internal│ (internal network: proxy only)
                    ┌─────────▼──────────┐
                    │ role proxy (Caddy) │──> Ollama / vLLM on the host
                    │ /implementer/v1    │──> OpenRouter (key injected here)
                    │ /planner/v1        │
                    │ /reviewer/v1       │
                    └────────────────────┘
```

## Components

| Module | Role |
| --- | --- |
| `dispatcher` | the loop: intake, planning, merge/comment sync, dispatch, restart recovery, single-instance lock |
| `planner` | spec → task graph as schema-checked JSON, grounded in the repo source; `split` re-plans a failed task |
| `agent` | runs the pi coding agent in a container over its JSONL RPC; counts steps, enforces step/time caps, writes traces |
| `gates` | diff budget, build, lint (new problems only), public tests, hidden scenarios; each in a fresh offline container on a copy of the workspace |
| `reviewer` | model review of spec + gate report + diff + full changed files; blocking issues only |
| `publisher` | pushes from the host (sandboxes hold no credentials), opens/updates PRs idempotently, reads PR feedback, posts the check run |
| `github_app` | installation tokens for the factory's GitHub App |
| `linear` | Linear intake, plan sub-issues, approval, state mirroring, escalation, digest |
| `serving` | renders the role proxy (Caddy) and its Docker networks from config |
| `sandbox` | builds per-line images; renders the agent's model config |
| `db` | schema, migrations, the task state machine |

## The state machine

```
planned ──approve──> queued ──> running ──> gated ──> reviewed ──> pr_open ──merge──> merged
                       ▲           │          │           │           │
                       └── retry ──┴──────────┴───────────┘     PR comment
                       │                                              │
                needs_human <── max attempts                  queued (new round)
                superseded  <── split
```

Every transition goes through a checked table under `BEGIN IMMEDIATE`. On restart,
`recover()` requeues interrupted attempts, adopts PRs that were opened before a crash, and
resets specs interrupted mid-planning. Publishing looks up the branch's PR before creating
one, so a crash between push and PR creation never produces a duplicate.

## Security model

- **Sandboxes have no internet.** The only reachable host is the proxy on an
  `internal: true` Docker network. Gate containers run with `--network none`.
- **No credentials in sandboxes.** The host pushes; the proxy holds model API keys.
- **The proxy allows two paths per role** (`chat/completions`, `models`); everything else
  (e.g. Ollama's model-management API) returns 404.
- **Least privilege:** non-root user, `--cap-drop ALL`, `no-new-privileges`, CPU, memory
  and process limits.
- **Hidden scenarios are never mounted into agent containers**, and their output is
  stored where no agent can read it.
- **Agents cannot change protected paths** (CI, dependency manifests, lockfiles): the diff
  budget gate rejects it.

## Design choices that came from failures

- *The reviewer sees whole changed files, not just the diff.* Diff-only review rejected a
  complete change because untouched code looked unfinished.
- *The planner reads the source.* Planning from file names alone produced instructions
  for internals that did not exist; agents burned their step budget looking for them.
- *Reasoning effort drops on truncation.* At high effort a model can spend its whole
  output budget thinking and never answer; on `finish_reason=length` the call retries at
  low effort.
- *Feedback only from repo writers.* Integration bots comment on PRs too.
- *One loop per home.* A stray second loop raced the first on git and state; a file lock
  now prevents it.
