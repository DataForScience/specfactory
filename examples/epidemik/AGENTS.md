# AGENTS.md — epidemik

You are working on **epidemik**, a Python library for compartmental epidemic models
(deterministic and stochastic), on networks and metapopulations.

## Environment
- You are in a sandbox with **no internet**. Do not try to install packages, download
  models, or call `EpiModel.download_model` / `list_models` (they need the network).
- Dependencies are preinstalled. Run Python through uv: `uv run python ...`.
- You have four tools: `read`, `bash`, `edit`, `write`.

## Layout
| Path | What |
| --- | --- |
| `src/epidemik/EpiModel.py` | Core `EpiModel`: transitions, `simulate()` (stochastic, discrete time), `integrate()` (ODE), `R0()`, `save_model`/`load_model` (YAML) |
| `src/epidemik/NetworkEpiModel.py` | `NetworkEpiModel` — the model on a networkx graph |
| `src/epidemik/MetaEpiModel.py` | `MetaEpiModel` — metapopulation with travel between patches |
| `src/epidemik/utils.py` | Helpers |
| `models/` | Ready-made model definitions (YAML) |
| `tests/tests_*.py` | Public tests, one file per module |
| `docs/` | Sphinx docs (rst) |

## Commands
- Tests: `uv run pytest -q` (whole suite takes a few seconds; run it before you finish).
- One file: `uv run pytest -q tests/tests_EpiModel.py`
- Lint: `ruff check <files you changed>` and `ruff format --check <files you changed>`.

## Rules
1. **Stay small.** At most 5 files and 200 changed lines. Touch only the files the task names
   unless a test forces otherwise.
2. **Never edit protected paths:** `tests/protected/`, `.github/`, `pyproject.toml`, `uv.lock`.
   If the task seems to need a new dependency, stop and say so in your final message.
3. **Do not weaken tests.** Never delete, skip, or loosen an existing assertion to make it pass.
   Add new tests next to the existing ones in `tests/tests_<module>.py`.
4. **Keep the public API stable.** Add parameters with defaults; don't rename or remove.
5. **Stochastic code takes a seed.** Use the model's `rng` / `seed` plumbing, never global
   `np.random` state. Tests must be deterministic.
6. **Conserve population.** In closed models, compartments must sum to N at every step and
   never go negative. Your change will be checked against hidden scenarios that test
   epidemiological correctness (conservation, thresholds, final size, R0, ...).
7. Match the existing style: type hints on public functions, NumPy-style docstrings.
8. Commit your work with `git commit -am "<short message>"` (add new files first) when done.

## Finishing
End with a short message: what you changed, which tests you added, and anything you were
unsure about. If you could not finish, say exactly what blocks you.
