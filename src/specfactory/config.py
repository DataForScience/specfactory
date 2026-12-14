"""Configuration: the factory home, model backends and roles, and product lines.

Layout of a factory home ($SPECFACTORY_HOME, default ~/specfactory)::

    specfactory.toml          global settings, backends, roles, integrations
    lines/<name>.toml         one product line (repo, commands, limits, paths)
    lines/<name>.AGENTS.md    rules the coding agent reads in that repo
    prompts/<role>.md         optional overrides of the packaged planner/reviewer prompts
    specs/<line>/*.md         local spec intake (Linear is optional)
    state/specfactory.db      SQLite state
    traces/                   one JSONL trace per agent attempt
    serving/                  rendered proxy config (specfactory serving render)

Secrets live outside the home in ~/.config/specfactory (mode 600) and never enter a
sandbox container.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_HOME = "~/specfactory"
ROLES = ("implementer", "planner", "reviewer")


def home_dir(home: str | Path | None = None) -> Path:
    return Path(home or os.environ.get("SPECFACTORY_HOME") or DEFAULT_HOME).expanduser()


def secrets_dir() -> Path:
    return Path(os.environ.get("SPECFACTORY_SECRETS") or "~/.config/specfactory").expanduser()


def cache_dir() -> Path:
    return Path(os.environ.get("SPECFACTORY_CACHE") or "~/.cache/specfactory").expanduser()


def asset(*parts: str) -> Path:
    """Path of a file shipped inside the package (prompts, Dockerfile, templates)."""
    return Path(str(resources.files("specfactory").joinpath("assets", *parts)))


def read_secret_env(name: str) -> str | None:
    """`name` from the environment or ~/.config/specfactory/secrets.env."""
    if os.environ.get(name):
        return os.environ[name]
    f = secrets_dir() / "secrets.env"
    if f.exists():
        for ln in f.read_text().splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
    return None


@dataclass
class Backend:
    name: str
    base_url: str                     # OpenAI-compatible base, e.g. https://openrouter.ai/api/v1
    api_key_env: str = ""             # injected by the proxy; sandboxes never see it
    reasoning_style: str = "auto"     # auto | reasoning_effort | openrouter | none
    headers: dict = field(default_factory=dict)

    @property
    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url

    @property
    def style(self) -> str:
        if self.reasoning_style != "auto":
            return self.reasoning_style
        return "openrouter" if self.is_openrouter else "reasoning_effort"

    @property
    def upstream(self) -> tuple[str, str]:
        """(scheme://host[:port], base path) for the proxy."""
        u = urlparse(self.base_url)
        return f"{u.scheme}://{u.netloc}", u.path.rstrip("/")


@dataclass
class Role:
    name: str
    backend: str
    model: str
    reasoning_effort: str = ""
    context_window: int = 131072
    max_output_tokens: int = 16000
    structured_output: str = "json_schema"     # json_schema | json_object | none


@dataclass
class Line:
    name: str
    repo: str
    checkout: Path
    base_branch: str
    commands: dict
    limits: dict
    protected: list[str]
    low_risk: list[str] = field(default_factory=list)
    planner_context: list[str] = field(default_factory=lambda: ["src/**/*.py"])
    scenarios_dir: Path | None = None
    dockerfile: Path | None = None
    home: Path = field(default_factory=home_dir)

    @property
    def test_command(self) -> str:
        return self.commands.get("test", "uv run pytest -q -rf -p no:cacheprovider")

    @property
    def image(self) -> str:
        return f"specfactory-sandbox-{self.name}:pinned"

    @property
    def agents_md(self) -> Path:
        return self.home / "lines" / f"{self.name}.AGENTS.md"


@dataclass
class Config:
    home: Path
    db_path: Path
    traces_dir: Path
    work_dir: Path
    specs_dir: Path
    scenario_output_dir: Path
    proxy_port: int
    poll_interval: int
    backends: dict[str, Backend]
    roles: dict[str, Role]
    lines: dict[str, Line]
    sandbox: dict = field(default_factory=dict)
    linear: dict = field(default_factory=dict)
    github: dict = field(default_factory=dict)

    @property
    def host_proxy(self) -> str:
        """How the HOST reaches the role proxy (containers use http://proxy:8080)."""
        return f"http://127.0.0.1:{self.proxy_port}"

    @property
    def network(self) -> str:
        return self.sandbox.get("network", "specfactory-internal")

    def role_url(self, role: str, host: bool = False) -> str:
        base = self.host_proxy if host else "http://proxy:8080"
        return f"{base}/{role}/v1"

    def prompt(self, name: str) -> str:
        override = self.home / "prompts" / f"{name}.md"
        return (override if override.exists() else asset("prompts", f"{name}.md")).read_text()

    def backend_for(self, role: str) -> Backend:
        return self.backends[self.roles[role].backend]


def _path(v: str | None, base: Path) -> Path | None:
    if not v:
        return None
    p = Path(v).expanduser()
    return p if p.is_absolute() else base / p


def load(home: str | Path | None = None) -> Config:
    home = home_dir(home)
    cfg_file = home / "specfactory.toml"
    if not cfg_file.exists():
        raise SystemExit(f"no {cfg_file}; run `specfactory init` first "
                         "(or set SPECFACTORY_HOME)")
    g = tomllib.loads(cfg_file.read_text())
    f = g.get("factory", {})
    backends = {k: Backend(name=k, **v) for k, v in g.get("backends", {}).items()}
    roles = {k: Role(name=k, **v) for k, v in g.get("roles", {}).items()}
    for r in ROLES:
        if r not in roles:
            raise SystemExit(f"specfactory.toml: missing [roles.{r}]")
        if roles[r].backend not in backends:
            raise SystemExit(f"[roles.{r}] uses unknown backend {roles[r].backend!r}")
    lines = {}
    for p in sorted((home / "lines").glob("*.toml")):
        d = tomllib.loads(p.read_text())
        ln = d["line"]
        paths = d.get("paths", {})
        lines[ln["name"]] = Line(
            name=ln["name"], repo=ln["repo"],
            checkout=Path(ln["local_checkout"]).expanduser(),
            base_branch=ln.get("base_branch", "main"),
            commands=d.get("commands", {}), limits=d["limits"],
            protected=paths.get("protected", []), low_risk=paths.get("low_risk", []),
            planner_context=paths.get("planner_context", ["src/**/*.py"]),
            scenarios_dir=_path(d.get("scenarios", {}).get("dir"), home),
            dockerfile=_path(d.get("sandbox", {}).get("dockerfile"), home),
            home=home)
    return Config(
        home=home, db_path=home / "state" / "specfactory.db", traces_dir=home / "traces",
        work_dir=Path(f.get("work_dir", "~/.local/share/specfactory/work")).expanduser(),
        specs_dir=home / "specs",
        scenario_output_dir=Path(f.get("scenario_output_dir",
                                       "~/.local/share/specfactory/scenario-output")
                                 ).expanduser(),
        proxy_port=int(f.get("proxy_port", 8080)),
        poll_interval=int(f.get("poll_interval_seconds", 60)),
        backends=backends, roles=roles, lines=lines, sandbox=g.get("sandbox", {}),
        linear=g.get("linear", {}), github=g.get("github", {}))
