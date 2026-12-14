"""Sandbox images and the coding agent's model configuration.

Images are built per line from the packaged Dockerfile (or the line's own), with the
line's checkout as a named build context, and tagged by a hash of their inputs plus
`:pinned`. pi's models.json is rendered from [roles.implementer] and mounted read-only
at run time.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from specfactory.config import Config, Line, asset

PI_PROVIDER = "specfactory"


def pi_models(cfg: Config) -> dict:
    r = cfg.roles["implementer"]
    return {"providers": {PI_PROVIDER: {
        "name": "specfactory implementer", "baseUrl": cfg.role_url("implementer"),
        "api": "openai-completions", "apiKey": "none",
        "models": [{"id": r.model, "reasoning": bool(r.reasoning_effort),
                    "contextWindow": r.context_window, "maxTokens": r.max_output_tokens,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}]}}}


def write_pi_models(cfg: Config) -> Path:
    p = cfg.home / "state" / "pi-models.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(pi_models(cfg), indent=2))
    p.chmod(0o644)
    return p


def dockerfile(line: Line) -> Path:
    return line.dockerfile or asset("sandbox", "Dockerfile")


def build(cfg: Config, line: Line, pi_version: str | None = None) -> str:
    df = dockerfile(line)
    if not line.checkout.is_dir():
        raise SystemExit(f"{line.checkout} does not exist; clone {line.repo} there first")
    pi_version = pi_version or cfg.sandbox.get("pi_version", "1.5.2")
    h = hashlib.sha256(df.read_bytes() + pi_version.encode())
    for lock in ("uv.lock", "package-lock.json", "requirements.txt"):
        if (line.checkout / lock).exists():
            h.update((line.checkout / lock).read_bytes())
    tag = f"specfactory-sandbox-{line.name}:{h.hexdigest()[:12]}"
    subprocess.run(["docker", "build", "--build-context", f"line={line.checkout}",
                    "--build-arg", f"PI_VERSION={pi_version}",
                    "-f", str(df), "-t", tag, str(df.parent)], check=True)
    subprocess.run(["docker", "tag", tag, line.image], check=True)
    return tag


def image_exists(image: str) -> bool:
    return subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                          check=False).returncode == 0
