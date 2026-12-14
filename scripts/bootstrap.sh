#!/usr/bin/env bash
# Bootstrap specfactory on a fresh Ubuntu/Debian machine.
#
#   curl -fsSL https://raw.githubusercontent.com/DataForScience/specfactory/main/scripts/bootstrap.sh | bash -s -- --backend local
#   ... | bash -s -- --backend openrouter
#
# Installs (if missing): Docker Engine + Compose plugin, git, GitHub CLI, uv, and
# specfactory; for --backend local also Ollama and a coding model. Then creates the
# factory home and starts the role proxy. Re-running is safe.
set -euo pipefail

BACKEND=local
MODEL=""
WITH_OLLAMA=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend) BACKEND="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --no-ollama) WITH_OLLAMA=0; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[[ "$BACKEND" == local || "$BACKEND" == openrouter ]] || { echo "--backend local|openrouter" >&2; exit 2; }
[[ -z "$MODEL" && "$BACKEND" == local ]] && MODEL="qwen3-coder:30b"

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

say "System packages"
sudo apt-get update -qq
sudo apt-get install -y -qq git curl ca-certificates gnupg >/dev/null

if ! have docker; then
  say "Docker Engine"
  curl -fsSL https://get.docker.com | sudo sh
fi
if ! id -nG "$USER" | grep -qw docker; then
  sudo usermod -aG docker "$USER"
  echo "added $USER to the docker group (specfactory handles the current session via sg)"
fi

if ! have gh; then
  say "GitHub CLI"
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
  sudo apt-get update -qq && sudo apt-get install -y -qq gh >/dev/null
fi

if ! have uv; then
  say "uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

say "specfactory"
uv tool install --upgrade specfactory
export PATH="$HOME/.local/bin:$PATH"

if [[ "$BACKEND" == local && "$WITH_OLLAMA" == 1 ]]; then
  if ! have ollama; then
    say "Ollama"
    curl -fsSL https://ollama.com/install.sh | sh
  fi
  say "Ollama settings for parallel agents"
  sudo mkdir -p /etc/systemd/system/ollama.service.d
  sudo tee /etc/systemd/system/ollama.service.d/zz-specfactory.conf >/dev/null <<'CONF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_NUM_PARALLEL=4"
Environment="OLLAMA_CONTEXT_LENGTH=131072"
Environment="OLLAMA_KEEP_ALIVE=-1"
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
CONF
  sudo systemctl daemon-reload && sudo systemctl restart ollama
  say "Pulling $MODEL (this can take a while)"
  ollama pull "$MODEL"
fi

say "Factory home"
if [[ ! -f "${SPECFACTORY_HOME:-$HOME/specfactory}/specfactory.toml" ]]; then
  specfactory init --backend "$BACKEND" ${MODEL:+--model "$MODEL"}
fi

if [[ "$BACKEND" == openrouter ]] && ! grep -q '^OPENROUTER_API_KEY=.\+' "$HOME/.config/specfactory/secrets.env" 2>/dev/null; then
  read -rsp "OpenRouter API key (sk-or-...): " KEY </dev/tty; echo
  sed -i "s|^#\? *OPENROUTER_API_KEY=.*|OPENROUTER_API_KEY=$KEY|" "$HOME/.config/specfactory/secrets.env"
fi

say "Role proxy"
specfactory serving up

if ! gh auth status >/dev/null 2>&1; then
  say "GitHub login"
  gh auth login </dev/tty
fi

cat <<'NEXT'

Done. Next:
  git clone https://github.com/<org>/<repo>.git ~/src/<repo>
  specfactory line add <name> --repo https://github.com/<org>/<repo>.git --checkout ~/src/<repo>
  specfactory scenarios init <name>     # then write the hidden exam
  specfactory sandbox build <name>
  specfactory doctor
  specfactory systemd install && loginctl enable-linger $USER
Docs: https://github.com/DataForScience/specfactory/blob/main/docs/deploy.md
NEXT
