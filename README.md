# specfactory

**Specs in, tested pull requests out.** specfactory is a small, self-hosted software
factory: you write a spec (in Linear or a Markdown file), a planner model splits it into
small tasks, you approve the plan, and coding agents implement each task in an offline
sandbox. Every attempt must pass six gates, including a *hidden exam* the agent never
sees, before a pull request is opened for you to review and merge.

It runs on one machine, with local models (Ollama, vLLM, llama.cpp, LM Studio) or hosted
ones through [OpenRouter](https://openrouter.ai), or a mix of the two.

```
spec ──> planner ──> you approve ──> agent in sandbox ──> 6 gates ──> PR ──> you merge
          (JSON,                      (no internet,       diff budget, build, lint,
       budget-checked,                 no credentials)    public tests, hidden scenarios,
       asks questions)                                    model review
```

## Why

Coding agents are good at small, well-specified changes and bad at knowing when they are
wrong. specfactory leans on that:

- **Trust the gates, not the agent.** "Done" means the checks passed, not that the agent
  said so.
- **A hidden exam.** A scenario suite the agent cannot read. Failures are reported by
  category only ("conservation (2)"), so agents fix the behavior instead of the test.
- **Small diffs.** 200 lines / 5 files per task by default, so human review stays fast.
- **Restart-safe.** State lives in SQLite; killing the process never duplicates a PR.
- **Humans approve plans and merge PRs.** The factory never merges.
- **Outbound only.** No webhooks, no open ports: it polls Linear and GitHub.

## Requirements

- Linux with Docker Engine (and the Compose plugin), git, the GitHub CLI (`gh`)
- Python 3.11+ (`uv tool install specfactory` or `pipx install specfactory`)
- A model backend: Ollama (or any OpenAI-compatible server) on the machine, **or** an
  OpenRouter API key
- For local models: a GPU or unified-memory box that runs a coding model with tool calls
  (e.g. `qwen3-coder:30b`); 64 GB+ memory is comfortable for 2–4 parallel agents

## Quick start

```sh
uv tool install specfactory            # or: pipx install specfactory

# 1. a factory home (~/specfactory) wired to local models, or --backend openrouter
specfactory init --backend local --model qwen3-coder:30b

# 2. the role proxy (the only thing sandboxes can reach)
specfactory serving up

# 3. a product line: the repo the factory works on
git clone https://github.com/<org>/<repo>.git ~/src/<repo>
specfactory line add myrepo --repo https://github.com/<org>/<repo>.git --checkout ~/src/<repo>
specfactory scenarios init myrepo      # scaffold the hidden exam, then write real scenarios
specfactory sandbox build myrepo       # offline image with the repo's dependencies

# 4. check everything, try one task, then run it as a service
specfactory doctor
specfactory try myrepo task.md
specfactory systemd install
```

Then write a spec in `~/specfactory/specs/myrepo/001-my-feature.md` (template in
[docs/daily-use.md](docs/daily-use.md)), and:

```sh
specfactory specs                # read the plan or the planner's questions
specfactory approve s1           # queue it
specfactory status               # watch it work
```

On a fresh Ubuntu machine, [`scripts/bootstrap.sh`](scripts/bootstrap.sh) installs the
prerequisites and walks through these steps. See [docs/deploy.md](docs/deploy.md).

## Model backends

Each role (implementer, planner, reviewer) picks a backend and a model in
`specfactory.toml`. The role proxy injects API keys, so keys never enter a sandbox.

```toml
[backends.local]
base_url = "http://host.docker.internal:11434/v1"     # Ollama; vLLM etc. work too

[backends.openrouter]
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"                   # in ~/.config/specfactory/secrets.env

[roles.implementer]
backend = "local"
model = "qwen3-coder:30b"

[roles.reviewer]                                     # a different model reviews better
backend = "openrouter"
model = "<provider>/<model>"
```

## Documentation

- [Deploying on a new machine](docs/deploy.md): local models or OpenRouter, step by step
- [Daily use](docs/daily-use.md): specs, approval, PR review, escalation, CLI reference
- [Configuration](docs/configuration.md): every setting in `specfactory.toml` and line files
- [Hidden scenarios](docs/hidden-scenarios.md): writing the exam; planted-bug evaluation
- [Integrations](docs/integrations.md): Linear and the GitHub App
- [Architecture](docs/architecture.md): how the pieces fit, and why

## Status

Alpha. Built and run against one real Python library; the default sandbox image targets
Python projects managed with uv. Other stacks work with a custom Dockerfile and commands.

## License

MIT
