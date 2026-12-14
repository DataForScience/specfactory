"""Act as the factory's own GitHub App instead of the operator's account.

App JWT (10 min, RS256 with the app key) -> installation access token for the line's repo
(1 h, cached in memory, refreshed 5 min early). gh gets it as GH_TOKEN; git push gets it as
an HTTP header via the environment, so it never appears in argv, remotes or logs.

If ~/.config/specfactory/github-app.json is absent, everything falls back to the operator's gh
login (env() returns None)."""
from __future__ import annotations

import base64
import json
import os
import threading
import time

import httpx
import jwt

from specfactory.config import secrets_dir

CONF = secrets_dir()
_lock = threading.Lock()
_tokens: dict[str, tuple[str, float]] = {}     # repo -> (token, expires_at)


def configured() -> bool:
    return (CONF / "github-app.json").exists() and (CONF / "github-app.pem").exists()


def app_info() -> dict:
    return json.loads((CONF / "github-app.json").read_text())


def _app_jwt() -> str:
    now = int(time.time())
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(app_info()["app_id"])},
                      (CONF / "github-app.pem").read_text(), algorithm="RS256")


def _api(method: str, path: str, token: str, **kw) -> httpx.Response:
    r = httpx.request(method, f"https://api.github.com{path}", timeout=30, **kw,
                      headers={"Authorization": f"Bearer {token}",
                               "Accept": "application/vnd.github+json"})
    r.raise_for_status()
    return r


def installation_token(repo: str) -> str:
    with _lock:
        tok, exp = _tokens.get(repo, ("", 0.0))
        if time.time() < exp - 300:
            return tok
        j = _app_jwt()
        inst = _api("GET", f"/repos/{repo}/installation", j).json()["id"]
        d = _api("POST", f"/app/installations/{inst}/access_tokens", j).json()
        # expires_at is ISO; installation tokens live 1 h
        _tokens[repo] = (d["token"], time.time() + 3600)
        return d["token"]


def env(repo: str) -> dict[str, str] | None:
    """Environment for gh/git subprocesses acting as the app on `repo`, or None."""
    if not configured():
        return None
    tok = installation_token(repo)
    basic = base64.b64encode(f"x-access-token:{tok}".encode()).decode()
    e = dict(os.environ)
    e["GH_TOKEN"] = tok
    # git reads extra config from GIT_CONFIG_* env vars (git >= 2.31): no token in argv.
    e["GIT_CONFIG_COUNT"] = "1"
    e["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    e["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return e


def bot_login() -> str | None:
    return f"{app_info()['slug']}[bot]" if configured() else None
