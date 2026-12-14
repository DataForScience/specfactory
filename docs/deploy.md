# Deploying on a new machine

Two paths: **local models** (everything on the box) or **OpenRouter** (hosted models, no
GPU needed). You can mix them per role later.

## 0. Prerequisites

Linux (tested on Ubuntu 24.04, x86_64 and aarch64) with:

| Tool | Why | Install |
| --- | --- | --- |
| Docker Engine + Compose plugin | sandboxes, role proxy | https://docs.docker.com/engine/install/ |
| git | clones, branches | `apt install git` |
| GitHub CLI `gh`, logged in | pushes, PRs, comments | https://cli.github.com, then `gh auth login` |
| uv (or pipx) | installs specfactory | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

Add yourself to the `docker` group (`sudo usermod -aG docker $USER`). specfactory re-runs
itself under `sg docker` if your current session predates that change.

`scripts/bootstrap.sh` checks and installs all of this on Ubuntu/Debian.

## 1. Install

```sh
uv tool install specfactory        # puts `specfactory` on PATH (~/.local/bin)
```

## 2a. Local models (Ollama)

Install Ollama (https://ollama.com/download) and pull a coding model with tool calling:

```sh
ollama pull qwen3-coder:30b
```

Let Ollama serve several agents at once and keep the model loaded. Create
`/etc/systemd/system/ollama.service.d/zz-specfactory.conf`:

```ini
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_NUM_PARALLEL=4"
Environment="OLLAMA_CONTEXT_LENGTH=131072"
Environment="OLLAMA_KEEP_ALIVE=-1"
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
```

```sh
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

`OLLAMA_HOST=0.0.0.0` lets the proxy container reach Ollama via `host.docker.internal`.
If the machine is on an untrusted network, firewall port 11434 to the Docker bridge.
Memory: each parallel slot reserves KV cache for the full context; lower
`OLLAMA_CONTEXT_LENGTH` or `OLLAMA_NUM_PARALLEL` if the model no longer fits.

Then:

```sh
specfactory init --backend local --model qwen3-coder:30b
```

Other OpenAI-compatible servers (vLLM, llama.cpp `llama-server`, SGLang, LM Studio): set
`base_url` in `[backends.local]` to their `/v1` URL as seen from a container, e.g.
`http://host.docker.internal:8000/v1`.

## 2b. OpenRouter

```sh
specfactory init --backend openrouter
$EDITOR ~/.config/specfactory/secrets.env     # OPENROUTER_API_KEY=sk-or-...
```

Pick models in `~/specfactory/specfactory.toml` (https://openrouter.ai/models). The
implementer must support tool calling; the planner and reviewer must return JSON (set
`structured_output = "json_object"` or `"none"` for models without JSON-schema support).
Using a different model family for the reviewer than the implementer is worth it.

The key is only ever read by the role proxy and by the CLI on the host. Sandboxes reach
the proxy, never OpenRouter directly, and never see the key.

## 3. Start the role proxy

```sh
specfactory serving up       # renders ~/specfactory/serving/{Caddyfile,compose.yaml}
```

It listens on `127.0.0.1:8080` (change `proxy_port` if taken) and creates two Docker
networks: `specfactory-internal` (internal-only: sandboxes join it and can reach only the
proxy) and `specfactory-egress`. Re-run it after changing backends or roles.

## 4. Add a product line

```sh
git clone https://github.com/<org>/<repo>.git ~/src/<repo>
specfactory line add myrepo --repo https://github.com/<org>/<repo>.git --checkout ~/src/<repo>
```

Edit `~/specfactory/lines/myrepo.toml` (commands, protected paths, limits) and
`~/specfactory/lines/myrepo.AGENTS.md` (what an engineer new to the repo must know).

Write the hidden exam (see [hidden-scenarios.md](hidden-scenarios.md)):

```sh
specfactory scenarios init myrepo      # ~/specfactory-scenarios/myrepo
```

Build the sandbox image (re-run when the lockfile changes):

```sh
specfactory sandbox build myrepo
```

The packaged image targets Python + uv (`uv.lock` required). For other stacks, set
`[sandbox] dockerfile` in the line file to your own Dockerfile (same contract: user 1000,
`/workspace`, `pi` on PATH, dependencies installed for offline use) and adjust
`[commands]`.

## 5. Check and try

```sh
specfactory doctor                    # tools, secrets, proxy, every role's model, lines
specfactory bench toolcalls -n 50     # malformed tool-call rate; aim for < 2%
specfactory try myrepo task.md        # one agent attempt in the sandbox; no gates, no PR
specfactory eval mutants myrepo mutants.toml   # do the gates catch planted bugs?
```

## 6. Run it as a service

```sh
specfactory systemd install           # specfactory.service + daily digest timer
loginctl enable-linger $USER          # keep running after logout
journalctl --user -u specfactory -f
```

## 7. Optional integrations

- **GitHub App** so PRs come from a bot you can formally approve, with a check run per
  PR: `specfactory github-app create --org <org>` ([integrations.md](integrations.md)).
- **Linear** as the spec queue: [integrations.md](integrations.md).

## Moving or upgrading

- Upgrade: `uv tool upgrade specfactory`, then `specfactory systemd install` (re-renders
  units) and `specfactory serving up`.
- Everything machine-specific is in `~/specfactory` (config, state, traces) and
  `~/.config/specfactory` (secrets). Copy both to move a factory.
