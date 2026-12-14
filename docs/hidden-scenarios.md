# Hidden scenarios

The hidden exam is gate 5: a test suite the coding agent never sees. It is the main
defense against an agent that makes the public tests pass without making the code right.

## How it is isolated

- The suite lives outside every repository agents can read
  (default `~/specfactory-scenarios/<line>`).
- It is mounted read-only **only** into the gate container, which has no network.
- Full output is written to `scenario_output_dir`, which no agent container mounts.
- The agent gets one line back: the failed categories and counts, e.g.
  `Hidden scenarios failed: conservation (2), round_trip (1)`.

## The contract

The gate runs `[commands] scenarios` (default: pytest on `/scenarios`) in the line's
sandbox image, with the agent's workspace at `/workspace` and
`SCENARIO_REPORT=/out/report.json`. The suite must write:

```json
{"categories": {"conservation": {"passed": 12, "failed": 0}, "round_trip": {"passed": 3, "failed": 1}}}
```

No report (import error, crash) fails the gate with a generic "could not be imported"
message. `specfactory scenarios init <line>` writes a pytest `conftest.py` that produces
this report from `@pytest.mark.category("...")` markers, rejects unmarked tests, and
provides fixed `SEEDS` and a `within_band()` helper for stochastic checks.

## Writing good scenarios

- **Test properties, not implementations.** Invariants (conservation, non-negativity),
  closed-form results, known thresholds, round trips (save/load, parse/print).
- **Seed everything** from the fixed `SEEDS` list; compare stochastic means with a
  tolerance in standard errors, not absolute numbers.
- **Add regression fixtures** saved from a trusted commit. In the original deployment the
  statistical checks missed a planted "rates 10% low" bug; only the regression fixtures
  caught it. Layer your checks.
- **Name categories after what broke**, so the one-line feedback is actionable.
- Keep the suite fast (minutes); it runs on every attempt.

## Prove the gates work: planted bugs

Write a `mutants.toml` of realistic bugs and check the gates catch them:

```toml
[[mutant]]
name = "sign_flip"
file = "src/pkg/model.py"
old = "x -= flow"
new = "x += flow"
```

```sh
specfactory eval mutants myrepo mutants.toml
```

Each mutant is applied to a fresh clone, committed and run through all gates. Aim for
≥ 90% caught. The report also counts bugs that **only** the hidden scenarios caught (the
public tests passed), which is the exam earning its keep. Watch for equivalent mutants
(changes that don't change behavior); they are not misses.

`examples/epidemik/mutants.toml` has ten for a scientific library.
