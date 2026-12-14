"""Run one hand-written task in a sandbox: fresh clone -> agent attempt -> diff summary.
No gates, no PR. Use it to check a new deployment end to end:

    specfactory try <line> task.md
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

from specfactory.agent import AgentSpec, AttemptLimits, run_attempt
from specfactory.config import Config
from specfactory.sandbox import PI_PROVIDER, write_pi_models


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def run(cfg: Config, line_name: str, task_file: Path) -> dict:
    line = cfg.lines[line_name]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ws = cfg.work_dir / "adhoc" / f"{line.name}-{stamp}"
    ws.parent.mkdir(parents=True, exist_ok=True)
    # A clone, not a worktree: a worktree's .git file points outside the container mount.
    subprocess.run(["git", "clone", "-q", "--branch", line.base_branch, str(line.checkout),
                    str(ws)], check=True)
    if line.agents_md.exists() and not (ws / "AGENTS.md").exists():
        shutil.copy(line.agents_md, ws / "AGENTS.md")
        with (ws / ".git" / "info" / "exclude").open("a") as f:
            f.write("AGENTS.md\n")
    base = git(ws, "rev-parse", "HEAD").strip()
    lim = line.limits
    res = run_attempt(
        task_file.read_text(), ws, cfg.traces_dir / f"adhoc-{line.name}-{stamp}.jsonl",
        image=line.image,
        agent=AgentSpec(model=cfg.roles["implementer"].model, models_json=write_pi_models(cfg),
                        network=cfg.network, provider=PI_PROVIDER),
        limits=AttemptLimits(max_steps=lim.get("max_agent_steps", 80),
                             max_minutes=lim.get("max_minutes_per_attempt", 60)),
        thinking=cfg.roles["implementer"].reasoning_effort)
    out = {**{k: v for k, v in res.__dict__.items() if k != "stderr_tail"},
           "workspace": str(ws),
           "commits": git(ws, "log", "--oneline", f"{base}..HEAD").strip().splitlines(),
           "diff": git(ws, "diff", "--shortstat", base).strip()}
    print(json.dumps(out, indent=2))
    if res.status == "crashed":
        print(res.stderr_tail)
    return out
