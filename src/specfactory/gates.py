"""Deterministic gates, cheapest first. Each gate runs in a fresh container on a COPY of
the task clone, so nothing the agent left running can influence the result.

Failure messages are what the next attempt sees. The scenario gate's messages name a
category and a count only, never scenario text or output.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class GateResult:
    gate: str
    passed: bool
    message: str = ""               # agent-safe feedback
    failed_category: str | None = None


DEFAULT_COMMANDS = {
    "setup": "uv sync --offline --frozen --all-groups -q",
    "test": "uv run pytest -q -rf -p no:cacheprovider",
    "lint": "ruff",           # built-in: ruff, failing on NEW problems only; "" disables
    "scenarios": "uv run pytest -q -p no:cacheprovider --rootdir /scenarios /scenarios",
}


@dataclass
class LineConfig:
    name: str
    image: str
    protected: list[str]
    max_diff_lines: int = 200
    max_files_changed: int = 5
    commands: dict = field(default_factory=dict)
    scenarios_dir: Path | None = None
    scenario_output: Path = field(default_factory=lambda: Path(
        "~/.local/share/specfactory/scenario-output").expanduser())
    cpus: int = 2
    memory: str = "8g"

    def cmd(self, name: str) -> str:
        return self.commands.get(name, DEFAULT_COMMANDS[name])


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def changed_files(ws: Path, base: str) -> list[str]:
    out = _git(ws, "diff", "--name-only", base, "HEAD")
    return [f for f in out.splitlines() if f]


def _limits(cfg: LineConfig | None) -> list[str]:
    cpus, mem = (cfg.cpus, cfg.memory) if cfg else (2, "8g")
    return ["--cpus", str(cpus), "--memory", mem, "--pids-limit", "512", "--cap-drop", "ALL"]


def run_in_sandbox(image: str, ws: Path, script: str, timeout: int = 900,
                   cfg: LineConfig | None = None) -> subprocess.CompletedProcess:
    """Run a shell script in a throwaway, offline container on a copy of the workspace."""
    with tempfile.TemporaryDirectory(prefix="gate-") as tmp:
        copy = Path(tmp) / "ws"
        shutil.copytree(ws, copy, symlinks=True)
        return subprocess.run(
            ["docker", "run", "--rm", "--network", "none", *_limits(cfg),
             "-v", f"{copy}:/workspace", image, "bash", "-c", script],
            capture_output=True, text=True, timeout=timeout, check=False)


# ---- gate 1: diff budget -------------------------------------------------------------

def gate_diff_budget(ws: Path, base: str, cfg: LineConfig) -> GateResult:
    if _git(ws, "status", "--porcelain", "--untracked-files=no").strip():
        return GateResult("diff_budget", False, "Uncommitted changes. Commit all your work.")
    files = changed_files(ws, base)
    if not files:
        return GateResult("diff_budget", False, "No changes were committed.")
    hit = [f for f in files if any(f == p.rstrip("/") or f.startswith(p) for p in cfg.protected)]
    if hit:
        return GateResult("diff_budget", False,
                          f"Protected paths changed: {', '.join(hit)}. Revert those changes.")
    numstat = _git(ws, "diff", "--numstat", base, "HEAD")
    lines = sum(int(a) + int(d) for a, d, _ in
                (row.split("\t") for row in numstat.splitlines()) if a != "-")
    if len(files) > cfg.max_files_changed or lines > cfg.max_diff_lines:
        return GateResult("diff_budget", False,
                          f"Diff too large: {len(files)} files, {lines} changed lines "
                          f"(limits {cfg.max_files_changed} files, {cfg.max_diff_lines} lines). "
                          "Make a smaller change.")
    return GateResult("diff_budget", True, f"{len(files)} files, {lines} lines")


# ---- gate 2: build -------------------------------------------------------------------

def gate_build(ws: Path, base: str, cfg: LineConfig) -> GateResult:
    if not cfg.cmd("setup"):
        return GateResult("build", True, "skipped (no setup command)")
    r = run_in_sandbox(cfg.image, ws, cfg.cmd("setup"), cfg=cfg)
    if r.returncode:
        return GateResult("build", False, "Project failed to build/install offline:\n"
                          + (r.stderr or r.stdout)[-1500:])
    return GateResult("build", True)


# ---- gate 3: lint (new problems only) -------------------------------------------------

def _ruff_count(image: str, ws: Path, py: list[str], cfg: LineConfig | None = None
                ) -> tuple[int, str]:
    files = " ".join(f"'{f}'" for f in py)
    r = run_in_sandbox(image, ws, f"ruff check --isolated --output-format json {files} "
                       "2>/dev/null; true", cfg=cfg)
    try:
        items = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return -1, r.stdout[-500:]
    return len(items), "\n".join(f"{i['filename'].split('/workspace/')[-1]}:"
                                 f"{i['location']['row']}: {i['code']} {i['message']}"
                                 for i in items[:15])


def gate_lint(ws: Path, base: str, cfg: LineConfig) -> GateResult:
    """Fail only on lint problems the change introduces (old lint debt never blocks)."""
    if cfg.cmd("lint") != "ruff":
        return GateResult("lint", True, "skipped (lint disabled)")
    py = [f for f in changed_files(ws, base) if f.endswith(".py") and (ws / f).exists()]
    if not py:
        return GateResult("lint", True, "no python files")
    after, detail = _ruff_count(cfg.image, ws, py, cfg)
    with tempfile.TemporaryDirectory(prefix="lintbase-") as tmp:
        b = Path(tmp) / "b"
        subprocess.run(["git", "clone", "-q", str(ws), str(b)], check=True)
        subprocess.run(["git", "checkout", "-q", base], cwd=b, check=True)
        before, _ = _ruff_count(cfg.image, b, [f for f in py if (b / f).exists()], cfg)
    if after < 0:
        return GateResult("lint", False, "ruff crashed:\n" + detail)
    if after > before:
        return GateResult("lint", False, f"Your change adds {after - before} ruff problem(s) "
                          f"in changed files:\n{detail}")
    return GateResult("lint", True, f"{after} pre-existing, 0 new")


# ---- gate 4: public tests ------------------------------------------------------------

def gate_public_tests(ws: Path, base: str, cfg: LineConfig) -> GateResult:
    r = run_in_sandbox(cfg.image, ws, f"{cfg.cmd('test')} 2>&1", cfg=cfg)
    if r.returncode:
        failed = [ln for ln in r.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))]
        return GateResult("public_tests", False,
                          "Public tests failed:\n" + ("\n".join(failed[:20]) or r.stdout[-2000:]))
    summary = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    return GateResult("public_tests", True, summary)


# ---- gate 5: hidden scenarios --------------------------------------------------------

def gate_scenarios(ws: Path, base: str, cfg: LineConfig) -> GateResult:
    """Run the line's hidden scenarios, mounted read-only only for this gate. The suite must
    write {"categories": {name: {"passed": n, "failed": m}}} to $SCENARIO_REPORT. The
    agent-facing message names categories and counts only; the full output is kept in
    cfg.scenario_output, which no agent container ever mounts."""
    scen = cfg.scenarios_dir
    if scen is None:
        return GateResult("scenarios", True, "skipped (no hidden scenario suite configured)")
    if not scen.is_dir():
        return GateResult("scenarios", False, "scenario suite missing (factory misconfigured)")
    out_dir = cfg.scenario_output
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{ws.name}-{int(time.time())}"
    with tempfile.TemporaryDirectory(prefix="scen-") as tmp:
        copy = Path(tmp) / "ws"
        shutil.copytree(ws, copy, symlinks=True)
        out = Path(tmp) / "out"
        out.mkdir(mode=0o777)
        out.chmod(0o777)
        r = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", *_limits(cfg),
             "-v", f"{copy}:/workspace", "-v", f"{scen}:/scenarios:ro", "-v", f"{out}:/out",
             "-e", "SCENARIO_REPORT=/out/report.json", cfg.image, "bash", "-c",
             f"{cfg.cmd('scenarios')} 2>&1"],
            capture_output=True, text=True, timeout=1800, check=False)
        (out_dir / f"{stamp}.log").write_text(r.stdout + r.stderr)
        try:
            report = json.loads((out / "report.json").read_text())
        except (OSError, json.JSONDecodeError):
            return GateResult("scenarios", False, "The package could not be imported or the "
                              "scenario suite crashed. Check that the package imports cleanly.",
                              failed_category="crash")
    failed = {c: v["failed"] for c, v in report["categories"].items() if v["failed"]}
    total = sum(v["passed"] + v["failed"] for v in report["categories"].values())
    if failed:
        worst = max(failed, key=failed.get)
        msg = "Hidden scenarios failed: " + ", ".join(f"{c} ({n})" for c, n in failed.items())
        return GateResult("scenarios", False, msg, failed_category=worst)
    return GateResult("scenarios", True, f"{total} scenarios passed")


DETERMINISTIC_GATES: list[Callable[[Path, str, LineConfig], GateResult]] = [
    gate_diff_budget, gate_build, gate_lint, gate_public_tests, gate_scenarios,
]


def run_gates(ws: Path, base: str, cfg: LineConfig,
              extra: list[Callable[[Path, str, LineConfig], GateResult]] = ()
              ) -> list[GateResult]:
    """Run gates in order; stop at the first failure (cheap checks first)."""
    results: list[GateResult] = []
    for gate in [*DETERMINISTIC_GATES, *extra]:
        res = gate(ws, base, cfg)
        results.append(res)
        if not res.passed:
            break
    return results
