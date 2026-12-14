# Daily use

## Write a spec

Local intake: one Markdown file per spec in `~/specfactory/specs/<line>/`. With Linear
enabled, an issue labeled `factory` (plus the line's name as a label, if you have more
than one line) works the same way. Template:

```markdown
## Goal
One sentence.

## Behavior
Inputs, outputs, edge cases, errors.

## Acceptance checks
Public tests the agent should add or pass.
Hidden scenario categories that apply.

## Out of scope

## Files in play
src/pkg/module.py, tests/test_module.py

## Risk class
low
```

Good specs are small and concrete. A missing risk class counts as **high**. Anything that
needs a new dependency or a protected file comes back as a question, not a plan.

## Plan, answer, approve

The planner reads the spec **and the repository source**, then either posts a plan
(tasks with files, dependencies and instructions) or asks questions.

```sh
specfactory specs              # plans and questions
specfactory replan s3          # after editing the spec to answer questions
specfactory approve s3         # queue the tasks
```

In Linear: questions arrive as comments (reply, or edit the description, and it
re-plans), the plan arrives as sub-issues, and **moving the parent issue to Ready
approves it**. Commenting before that asks for a new plan.

## Watch

```sh
specfactory status             # service, specs in flight, tasks, live agent containers
specfactory show t7            # attempts, gate results, feedback, trace paths
journalctl --user -u specfactory -f
tail -f ~/specfactory/traces/t7-a1.jsonl
```

Task states: `planned → queued → running → gated → reviewed → pr_open → merged`, plus
`needs_human` (escalated) and `superseded` (split into smaller tasks).

## Review

PRs carry the spec link, a change note, the gate table, the hidden-scenario count, the
review verdict and the run numbers (and a `specfactory gates` check with the GitHub App).

- **Comment on the PR** (as anyone with write access) to get a follow-up attempt. Each
  round of comments gets a fresh 3-attempt budget.
- **Merge** when satisfied; the factory notices within a poll and unblocks dependent tasks.

## When a task gets stuck

After `max_attempts` failed attempts a task goes to `needs_human` (Linear: **Needs
Human**, with the reason and the trace). Options:

```sh
specfactory split t7           # re-plan it into 2–4 smaller tasks, from the real source
specfactory retry t7           # try again (keeps feedback); --fresh starts clean
specfactory kill t7            # stop its container and park it
```

In Linear, comment guidance on the sub-issue and move it back to **Ready** to retry with
your comment as feedback.

A failed attempt usually means the task was too big or the spec described code that does
not exist. `split` fixes both.

## Control

```sh
specfactory pause | resume     # stop/start dispatch; running attempts finish
specfactory digest             # the day's metrics, PRs awaiting you, blocked tasks
```

The digest tracks first-attempt pass rate, pass rate within 3 attempts, escalation rate,
output tokens per merged PR, minutes per attempt, and attempts that passed the public
tests but failed the hidden scenarios.

## CLI reference

| Command | Does |
| --- | --- |
| `init [--backend local\|openrouter] [--model M]` | create a factory home |
| `line add NAME --repo URL --checkout PATH` | add a product line |
| `scenarios init LINE` | scaffold the hidden scenario suite |
| `serving up\|down\|render` | the role proxy |
| `sandbox build LINE\|all` | build sandbox images |
| `doctor` | check tools, secrets, proxy, models, lines |
| `bench throughput\|toolcalls` | model throughput / tool-call reliability |
| `try LINE TASK.md` | one sandboxed attempt, no gates, no PR |
| `eval mutants LINE FILE` | planted-bug evaluation of the gates |
| `systemd install\|uninstall\|show` | run as a user service + daily digest |
| `github-app create --org ORG` | create the factory's GitHub App |
| `linear setup` | create Linear states, labels, the Factory Log issue |
| `run [--anytime] [--once]` | the orchestrator loop |
| `status`, `specs`, `show`, `approve`, `replan`, `split`, `retry`, `kill`, `pause`, `resume`, `digest` | daily use |

Every command takes `--home DIR` (default `$SPECFACTORY_HOME` or `~/specfactory`).
