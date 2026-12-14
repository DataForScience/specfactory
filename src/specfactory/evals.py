"""Gate evaluation with planted bugs (mutants): do the gates catch known-bad changes?

    specfactory eval mutants <line> mutants.toml

mutants.toml holds [[mutant]] tables with name, file, old, new: each replaces exactly one
occurrence of `old` in `file`, commits it on a fresh clone, and runs the gates. Reports
which gate caught each mutant, and which ones ONLY the hidden scenarios caught.
"""
from __future__ import annotations

import subprocess
import tempfile
import tomllib
from pathlib import Path

from specfactory.config import Config
from specfactory.gates import gate_public_tests, gate_scenarios, run_gates


def _sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def mutants(cfg: Config, line_name: str, mutants_file: Path) -> tuple[int, int, int]:
    from specfactory.dispatcher import gate_config
    line = cfg.lines[line_name]
    gc = gate_config(cfg, line)
    bugs = tomllib.loads(mutants_file.read_text())["mutant"]
    caught = hidden_only = 0
    for m in bugs:
        with tempfile.TemporaryDirectory(prefix=f"mutant-{m['name']}-") as tmp:
            ws = Path(tmp) / "ws"
            _sh(Path(tmp), "git", "clone", "-q", "--branch", line.base_branch,
                str(line.checkout), str(ws))
            base = _sh(ws, "git", "rev-parse", "HEAD").strip()
            f = ws / m["file"]
            text = f.read_text()
            if text.count(m["old"]) != 1:
                print(f"{m['name']:28} SETUP-ERROR (pattern found {text.count(m['old'])}x)")
                continue
            f.write_text(text.replace(m["old"], m["new"]))
            _sh(ws, "git", "-c", "user.name=mutant", "-c", "user.email=m@m", "commit", "-qam",
                m["name"])
            first = next((r for r in run_gates(ws, base, gc) if not r.passed), None)
            pub = gate_public_tests(ws, base, gc).passed
            scen = gate_scenarios(ws, base, gc)
            caught += first is not None
            hidden_only += pub and not scen.passed
            print(f"{m['name']:28} {'CAUGHT' if first else 'MISSED':7} "
                  f"first={first.gate if first else '-':13} "
                  f"public={'pass' if pub else 'FAIL'} "
                  f"scenarios={'pass' if scen.passed else 'FAIL'}", flush=True)
    print(f"\ncaught {caught}/{len(bugs)}; caught only by hidden scenarios: {hidden_only}")
    return caught, len(bugs), hidden_only
