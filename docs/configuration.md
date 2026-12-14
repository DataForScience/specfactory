# Configuration

## Files

| Path | Holds |
| --- | --- |
| `~/specfactory/specfactory.toml` | global settings, backends, roles, sandbox, integrations |
| `~/specfactory/lines/<line>.toml` | one product line |
| `~/specfactory/lines/<line>.AGENTS.md` | rules the agent reads in that repo |
| `~/specfactory/prompts/{planner,reviewer}.md` | optional prompt overrides |
| `~/specfactory/specs/<line>/*.md` | local spec intake |
| `~/specfactory/state/` | SQLite database, rendered agent model config, loop lock |
| `~/specfactory/traces/` | one JSONL trace per attempt |
| `~/specfactory/serving/` | rendered Caddyfile and compose.yaml |
| `~/.config/specfactory/` | secrets: `secrets.env`, `linear.env`, `github-app.{json,pem}` (mode 600) |
| `~/.local/share/specfactory/` | task workspaces, full hidden-scenario logs |

Environment overrides: `SPECFACTORY_HOME`, `SPECFACTORY_SECRETS`, `SPECFACTORY_CACHE`.

## specfactory.toml

### [factory]

| Key | Default | |
| --- | --- | --- |
| `poll_interval_seconds` | 60 | loop period |
| `proxy_port` | 8080 | host port of the role proxy (127.0.0.1) |
| `work_dir` | `~/.local/share/specfactory/work` | task clones |
| `scenario_output_dir` | `~/.local/share/specfactory/scenario-output` | full scenario logs; never mounted into agents |

### [backends.NAME]

| Key | |
| --- | --- |
| `base_url` | OpenAI-compatible base URL **as seen from a container** (`host.docker.internal` for the host) |
| `api_key_env` | env var holding the key (read from the environment or `secrets.env`); the proxy injects it |
| `reasoning_style` | `auto` (OpenRouter → `reasoning.effort`, else `reasoning_effort`), `reasoning_effort`, `openrouter`, `none` |
| `headers` | extra headers for the upstream, e.g. `{ "X-Org" = "..." }` |

### [roles.implementer|planner|reviewer]

| Key | |
| --- | --- |
| `backend` | a `[backends.*]` name |
| `model` | model id at that backend |
| `reasoning_effort` | `low`/`medium`/`high`, or `""` to omit |
| `context_window` | tokens; the agent compacts history beyond this |
| `max_output_tokens` | per response |
| `structured_output` | `json_schema` (default), `json_object`, or `none` (schema in the prompt) |

### [sandbox]

`network` (default `specfactory-internal`), `cpus`, `memory`, `pi_version`.

### [linear], [github]

See [integrations.md](integrations.md).

## lines/LINE.toml

```toml
[line]
name = "myrepo"
repo = "https://github.com/org/myrepo.git"
local_checkout = "~/src/myrepo"
base_branch = "main"

[commands]            # all run offline in a fresh container on a copy of the workspace
setup = "uv sync --offline --frozen --all-groups -q"   # gate 2 ("" skips)
test = "uv run pytest -q -rf -p no:cacheprovider"       # gate 4
lint = "ruff"                                           # gate 3: "ruff" or ""
scenarios = "uv run pytest -q -p no:cacheprovider --rootdir /scenarios /scenarios"  # gate 5

[scenarios]
dir = "~/specfactory-scenarios/myrepo"     # "" skips gate 5 (not recommended)

[limits]
timezone = "UTC"
night_window = "00:00-24:00"   # when new attempts may start; e.g. "22:00-06:00"
nightly_task_cap = 8           # new tasks per window
max_live_tasks = 2             # attempts at once
max_attempts = 3               # per round of feedback, then needs_human
max_agent_steps = 80           # tool calls per attempt
max_minutes_per_attempt = 60
max_diff_lines = 200
max_files_changed = 5

[paths]
protected = [".github/", "pyproject.toml", "uv.lock"]   # agents may never change these
low_risk = ["docs/", "README.md"]
planner_context = ["src/**/*.py"]    # source the planner reads in full (budget ~400k chars)

[sandbox]
dockerfile = ""                      # custom Dockerfile for non-Python/uv stacks
```

## Prompts

The planner and reviewer prompts ship with the package. To customize, copy them from the
installed package (`python -c "import specfactory, pathlib; print(pathlib.Path(specfactory.__file__).parent / 'assets/prompts')"`)
into `~/specfactory/prompts/` and edit. The planner prompt is a Python format string with
`{max_files}`, `{max_lines}`, `{protected}`, `{dependencies}` and `{file_list}`.
