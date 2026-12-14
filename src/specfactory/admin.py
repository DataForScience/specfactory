"""Setup and operations: init a home, add lines, scaffold scenarios, systemd units, doctor."""
from __future__ import annotations

import grp
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from string import Template

import httpx

from specfactory.config import ROLES, Config, asset, home_dir, load, read_secret_env, secrets_dir

PRESETS = {
    # backend, implementer, planner, reviewer, context window
    "local": ("local", "qwen3-coder:30b", "qwen3-coder:30b", "qwen3-coder:30b", 131072),
    "openrouter": ("openrouter", "qwen/qwen3-coder", "qwen/qwen3-coder",
                   "qwen/qwen3-coder", 131072),
}


# ---- init -----------------------------------------------------------------------------

def init(home: Path, backend: str, model: str | None = None, force: bool = False) -> Path:
    home = home_dir(home)
    cfg_file = home / "specfactory.toml"
    if cfg_file.exists() and not force:
        raise SystemExit(f"{cfg_file} exists (use --force to overwrite)")
    be, impl, plan, rev, ctx = PRESETS[backend]
    if model:
        impl = plan = rev = model
    for d in ("lines", "specs", "state", "traces", "prompts"):
        (home / d).mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(Template(asset("templates", "specfactory.toml").read_text()).substitute(
        backend=be, implementer_model=impl, planner_model=plan, reviewer_model=rev,
        context_window=ctx))
    sec = secrets_dir()
    sec.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = sec / "secrets.env"
    if not env.exists():
        env.touch(mode=0o600)
        env.write_text("# specfactory secrets (chmod 600). Read by the role proxy and the CLI.\n"
                       + ("OPENROUTER_API_KEY=\n" if backend == "openrouter" else
                          "# OPENROUTER_API_KEY=\n"))
    return home


def add_line(home: Path | None, name: str, repo: str, checkout: str, base: str = "main",
             scenarios: str | None = None) -> Path:
    home = home_dir(home)
    if not (home / "specfactory.toml").exists():
        raise SystemExit("run `specfactory init` first")
    f = home / "lines" / f"{name}.toml"
    if f.exists():
        raise SystemExit(f"{f} exists")
    scen = scenarios if scenarios is not None else f"~/specfactory-scenarios/{name}"
    f.write_text(Template(asset("templates", "line.toml").read_text()).substitute(
        name=name, repo=repo, checkout=checkout, base=base, scenarios=scen))
    agents = home / "lines" / f"{name}.AGENTS.md"
    if not agents.exists():
        shutil.copy(asset("templates", "AGENTS.md"), agents)
    (home / "specs" / name).mkdir(parents=True, exist_ok=True)
    return f


def scenarios_init(target: Path) -> Path:
    target = target.expanduser()
    target.mkdir(parents=True, exist_ok=True)
    for name in ("conftest.py", "test_example.py"):
        if not (target / name).exists():
            shutil.copy(asset("templates", "scenarios", name), target / name)
    return target


# ---- docker group ----------------------------------------------------------------------

def docker_group_wrap(argv: list[str]) -> list[str] | None:
    """If the user is in the `docker` group but this process isn't (a session that predates
    `usermod -aG docker`), return argv re-run under `sg docker`. Else None."""
    try:
        g = grp.getgrnam("docker")
    except KeyError:
        return None
    if g.gr_gid in os.getgroups():
        return None
    user = pwd.getpwuid(os.getuid()).pw_name
    if user not in g.gr_mem or not shutil.which("sg"):
        return None
    return ["sg", "docker", "-c", shlex.join(argv)]


# ---- systemd ---------------------------------------------------------------------------

UNIT_DIR = Path("~/.config/systemd/user").expanduser()


def systemd_units(home: Path) -> dict[str, str]:
    cmd = [sys.executable, "-m", "specfactory"]
    wrap = docker_group_wrap(cmd) is not None or _in_docker_group()

    def exec_line(args: list[str]) -> str:
        inner = shlex.join(cmd + args)
        return f"/usr/bin/sg docker -c {shlex.quote(inner)}" if wrap else inner

    env = f"Environment=SPECFACTORY_HOME={home}\nEnvironment=PATH={service_path()}"
    return {
        "specfactory.service": f"""[Unit]
Description=specfactory orchestrator ({home})
After=default.target

[Service]
Type=simple
{env}
WorkingDirectory={home}
ExecStart={exec_line(["run"])}
Restart=on-failure
RestartSec=30
KillSignal=SIGTERM
TimeoutStopSec=60

[Install]
WantedBy=default.target
""",
        "specfactory-digest.service": f"""[Unit]
Description=specfactory daily digest

[Service]
Type=oneshot
{env}
WorkingDirectory={home}
ExecStart={exec_line(["digest", "--save"] + (["--post"] if _linear_on(home) else []))}
""",
        "specfactory-digest.timer": """[Unit]
Description=specfactory daily digest

[Timer]
OnCalendar=*-*-* 06:30:00
Persistent=true

[Install]
WantedBy=timers.target
""",
    }


def service_path() -> str:
    """A minimal PATH for the service: where docker/git/gh/uv live, plus the usual dirs
    (systemd's default PATH lacks ~/.local/bin, where uv and gh often are)."""
    dirs = [str(Path(w).parent) for t in ("docker", "git", "gh", "uv", "sg")
            if (w := shutil.which(t))]
    dirs += [str(Path("~/.local/bin").expanduser()), "/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys(dirs))


def _in_docker_group() -> bool:
    try:
        g = grp.getgrnam("docker")
    except KeyError:
        return False
    return pwd.getpwuid(os.getuid()).pw_name in g.gr_mem


def _linear_on(home: Path) -> bool:
    try:
        return bool(load(home).linear.get("enabled"))
    except SystemExit:
        return False


def systemd_install(home: Path | None, start: bool = True) -> list[str]:
    home = home_dir(home)
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    units = systemd_units(home)
    for name, text in units.items():
        (UNIT_DIR / name).write_text(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    if start:
        subprocess.run(["systemctl", "--user", "enable", "--now", "specfactory.service",
                        "specfactory-digest.timer"], check=True)
    return list(units)


def systemd_uninstall() -> None:
    subprocess.run(["systemctl", "--user", "disable", "--now", "specfactory.service",
                    "specfactory-digest.timer"], check=False)
    for name in ("specfactory.service", "specfactory-digest.service",
                 "specfactory-digest.timer"):
        (UNIT_DIR / name).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)


# ---- doctor ----------------------------------------------------------------------------

def _ok(cond: bool, label: str, hint: str = "") -> bool:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}" + (f"\n        -> {hint}" if not cond
                                                       and hint else ""))
    return cond


def doctor(home: Path | None) -> bool:
    from specfactory import github_app
    from specfactory.sandbox import image_exists
    cfg: Config = load(home)
    print(f"home: {cfg.home}")
    good = True
    print("tools")
    for tool, hint in [("docker", "install Docker Engine"), ("git", "apt install git"),
                       ("gh", "https://cli.github.com, then `gh auth login`")]:
        good &= _ok(shutil.which(tool) is not None, tool, hint)
    good &= _ok(subprocess.run(["docker", "info"], capture_output=True, check=False)
                .returncode == 0, "docker daemon reachable",
                "start docker; add yourself to the docker group")
    good &= _ok(subprocess.run(["gh", "auth", "status"], capture_output=True, check=False)
                .returncode == 0, "gh authenticated", "gh auth login")
    print("secrets")
    sec = secrets_dir()
    for f in sec.glob("*") if sec.exists() else []:
        mode = stat.S_IMODE(f.stat().st_mode)
        good &= _ok(mode & 0o077 == 0, f"{f.name} is private ({oct(mode)})", f"chmod 600 {f}")
    for r in ROLES:
        be = cfg.backend_for(r)
        if be.api_key_env:
            good &= _ok(bool(read_secret_env(be.api_key_env)), f"{be.api_key_env} set for {r}",
                        f"add it to {sec / 'secrets.env'}")
    print("serving")
    try:
        models = httpx.get(f"{cfg.role_url('planner', host=True)}/models", timeout=10)
        up = models.status_code < 500
    except httpx.HTTPError:
        up = False
    good &= _ok(up, f"role proxy on 127.0.0.1:{cfg.proxy_port}", "specfactory serving up")
    if up:
        for r in ROLES:
            try:
                resp = httpx.post(f"{cfg.role_url(r, host=True)}/chat/completions", timeout=300,
                                  json={"model": cfg.roles[r].model, "max_tokens": 16,
                                        "messages": [{"role": "user", "content": "Say ok."}]})
                ok = resp.status_code == 200
                detail = "" if ok else f"HTTP {resp.status_code}: {resp.text[:150]}"
            except httpx.HTTPError as e:
                ok, detail = False, str(e)
            good &= _ok(ok, f"{r}: {cfg.roles[r].model} via {cfg.roles[r].backend}", detail)
    print("lines")
    if not cfg.lines:
        _ok(False, "no product lines", "specfactory line add <name> --repo ... --checkout ...")
    for ln in cfg.lines.values():
        good &= _ok(ln.checkout.is_dir(), f"{ln.name}: checkout {ln.checkout}",
                    f"git clone {ln.repo} {ln.checkout}")
        good &= _ok(image_exists(ln.image), f"{ln.name}: sandbox image {ln.image}",
                    f"specfactory sandbox build {ln.name}")
        good &= _ok(ln.agents_md.exists(), f"{ln.name}: {ln.agents_md.name}")
        if ln.scenarios_dir is None:
            print(f"  warn  {ln.name}: no hidden scenarios (gate 5 is skipped)")
        else:
            good &= _ok(ln.scenarios_dir.is_dir(), f"{ln.name}: scenarios {ln.scenarios_dir}",
                        f"specfactory scenarios init {ln.name}")
    print("integrations")
    print(f"  {'ok  ' if github_app.configured() else 'info'}  GitHub App "
          + ("configured" if github_app.configured() else "not set up (PRs use your gh login)"))
    print(f"  info  Linear {'enabled' if cfg.linear.get('enabled') else 'disabled'}")
    print("all good" if good else "some checks failed")
    return good
