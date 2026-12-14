"""One-time GitHub App creation via the manifest flow.

Run on the factory machine:  specfactory github-app create --org <org>
From a machine with a browser (if the factory box is headless):
    ssh -L 8765:localhost:8765 <factory-host>    then open http://localhost:8765

GitHub creates the app, redirects to /callback with a one-time code, and this server trades
the code for the app's private key, written straight to ~/.config/specfactory/ (0600).
Nothing secret passes through the browser or the terminal."""
from __future__ import annotations

import html
import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import httpx

from specfactory.config import secrets_dir

ORG = ""
PORT = 8765
CONF = secrets_dir()
STATE = secrets.token_urlsafe(16)

MANIFEST = {
    "name": "specfactory",
    "url": "https://github.com/DataForScience/specfactory",
    "description": "Local software factory: opens PRs from specs, posts gate results.",
    "hook_attributes": {"url": "https://example.invalid/no-webhooks", "active": False},
    "redirect_url": f"http://localhost:{PORT}/callback",
    "public": False,
    "default_permissions": {"contents": "write", "pull_requests": "write",
                            "issues": "write", "checks": "write", "metadata": "read"},
    "default_events": [],
}

PAGE = """<!doctype html><meta charset=utf-8><title>Create factory GitHub App</title>
<body style="font:16px system-ui;max-width:40em;margin:3em auto">
<h2>Create the factory's GitHub App in {org}</h2>
<p>Permissions: contents, pull requests, issues, checks (write); metadata (read).
No webhooks, private to the org.</p>
<form method=post action="https://github.com/organizations/{org}/settings/apps/new?state={state}">
<input type=hidden name=manifest value="{manifest}">
<button style="font-size:18px;padding:.5em 1em">Create app on GitHub</button></form>"""

DONE = """<!doctype html><meta charset=utf-8><title>App created</title>
<body style="font:16px system-ui;max-width:40em;margin:3em auto">
<h2>Created {slug}</h2><p>Private key saved on the factory machine. Last step: install it on
<b>the repositories of your product lines</b> only.</p>
<p><a style="font-size:18px" href="https://github.com/apps/{slug}/installations/new">
Install the app &rarr;</a></p>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(PAGE.format(org=ORG, state=STATE,
                                          manifest=html.escape(json.dumps(MANIFEST))))
        if u.path == "/callback":
            q = parse_qs(u.query)
            if q.get("state", [""])[0] != STATE or "code" not in q:
                return self._send("bad state or missing code", 400)
            r = httpx.post(f"https://api.github.com/app-manifests/{q['code'][0]}/conversions",
                           headers={"Accept": "application/vnd.github+json"}, timeout=30)
            if r.status_code != 201:
                return self._send(f"conversion failed: {r.status_code}", 502)
            d = r.json()
            CONF.mkdir(parents=True, exist_ok=True)
            pem = CONF / "github-app.pem"
            pem.touch(mode=0o600)
            pem.write_text(d["pem"])
            info = CONF / "github-app.json"
            info.touch(mode=0o600)
            info.write_text(json.dumps({"app_id": d["id"], "slug": d["slug"],
                                        "client_id": d["client_id"], "owner": ORG}, indent=1))
            print(f"created app {d['slug']} (id {d['id']}); key -> {pem}", flush=True)
            self._send(DONE.format(slug=d["slug"]))
            Handler.done = True
            return None
        return self._send("not found", 404)

    def log_message(self, *a) -> None:
        pass


def main(org: str, name: str | None = None, port: int = PORT) -> None:
    global ORG, PORT
    ORG, PORT = org, port
    MANIFEST["name"] = name or f"{org.lower()}-specfactory"
    MANIFEST["redirect_url"] = f"http://localhost:{PORT}/callback"
    if (CONF / "github-app.pem").exists():
        sys.exit(f"{CONF / 'github-app.pem'} already exists; delete it to re-create the app")
    srv = HTTPServer(("127.0.0.1", PORT), Handler)
    Handler.done = False
    print(f"open http://localhost:{PORT} (via: ssh -L {PORT}:localhost:{PORT} <spark>)",
          flush=True)
    while not Handler.done:
        srv.handle_request()


if __name__ == "__main__":
    main(sys.argv[1])
