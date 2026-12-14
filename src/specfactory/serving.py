"""The role proxy: one stable URL per role, in front of any OpenAI-compatible backends.

    sandbox --(specfactory-internal, no internet)--> proxy --(egress)--> Ollama / OpenRouter / vLLM

The proxy (Caddy) is the only thing a sandbox can reach. It
  * routes /<role>/v1/{chat/completions,models} to that role's backend,
  * blocks every other path (e.g. Ollama's /api/delete),
  * injects the backend's API key, so keys never enter a sandbox.

`render()` writes serving/Caddyfile and serving/compose.yaml from specfactory.toml.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from specfactory.config import ROLES, Config, read_secret_env, secrets_dir

PROJECT = "specfactory"


def caddyfile(cfg: Config) -> str:
    blocks = []
    for role in ROLES:
        be = cfg.backend_for(role)
        origin, base = be.upstream
        host = origin.split("://", 1)[1]
        hdrs = [f"header_up Host {host.split(':')[0] if origin.startswith('https') else host}"]
        if be.api_key_env:
            hdrs.append(f'header_up Authorization "Bearer {{env.{be.api_key_env}}}"')
        if be.is_openrouter:
            hdrs += ['header_up HTTP-Referer "https://github.com/DataForScience/specfactory"',
                     "header_up X-Title specfactory"]
        hdrs += [f'header_up {k} "{v}"' for k, v in be.headers.items()]
        hdrs.append("flush_interval -1")
        inner = "".join(f"\t\t\t\t{h}\n" for h in hdrs)
        # `route` keeps the written order (a bare `handle` would run rewrite before uri).
        blocks.append(f"""\t@{role} path_regexp ^/{role}/v1/(chat/completions|models)$
\thandle @{role} {{
\t\troute {{
\t\t\turi strip_prefix /{role}/v1
\t\t\trewrite * {base}{{uri}}
\t\t\treverse_proxy {origin} {{
{inner}\t\t\t}}
\t\t}}
\t}}""")
    return ("# Rendered by `specfactory serving render` from specfactory.toml. Do not edit.\n"
            "{\n\tadmin off\n\tauto_https off\n}\n\n:8080 {\n"
            + "\n\n".join(blocks)
            + "\n\n\thandle {\n\t\trespond \"not allowed\" 404\n\t}\n}\n")


def compose(cfg: Config) -> str:
    keys = sorted({b.api_key_env for b in cfg.backends.values() if b.api_key_env})
    env = ""
    if keys:
        env = "    environment:\n" + "".join(f"      {k}: ${{{k}:-}}\n" for k in keys)
    internal = cfg.network
    return f"""# Rendered by `specfactory serving render`. Start with `specfactory serving up`.
name: {PROJECT}

services:
  proxy:
    image: caddy:2.10-alpine
    restart: unless-stopped
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
    extra_hosts:
      - host.docker.internal:host-gateway
{env}    ports:
      - 127.0.0.1:{cfg.proxy_port}:8080
    networks:
      {internal}:
        aliases: [proxy]
      {PROJECT}-egress: {{}}

networks:
  {internal}:
    name: {internal}
    internal: true          # sandboxes on this network can reach ONLY the proxy
  {PROJECT}-egress:
    name: {PROJECT}-egress
"""


def render(cfg: Config) -> Path:
    d = cfg.home / "serving"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Caddyfile").write_text(caddyfile(cfg))
    (d / "compose.yaml").write_text(compose(cfg))
    return d


def _compose_env(cfg: Config) -> dict:
    import os
    env = dict(os.environ)
    for b in cfg.backends.values():
        if b.api_key_env:
            v = read_secret_env(b.api_key_env)
            if v:
                env[b.api_key_env] = v
    return env


def up(cfg: Config) -> None:
    d = render(cfg)
    missing = [b.api_key_env for r in ROLES for b in [cfg.backend_for(r)]
               if b.api_key_env and not read_secret_env(b.api_key_env)]
    if missing:
        raise SystemExit(f"missing {', '.join(sorted(set(missing)))}: add it to "
                         f"{secrets_dir() / 'secrets.env'} (chmod 600)")
    subprocess.run(["docker", "compose", "-f", str(d / "compose.yaml"), "up", "-d",
                    "--force-recreate"], check=True, env=_compose_env(cfg))


def down(cfg: Config) -> None:
    subprocess.run(["docker", "compose", "-f", str(cfg.home / "serving" / "compose.yaml"),
                    "down"], check=True)
