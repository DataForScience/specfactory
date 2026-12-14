"""Gate 6: second-pass model review of spec + diff + gate report."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from specfactory.config import Config
from specfactory.gates import GateResult
from specfactory.llm import chat_json

FULL_FILE_BUDGET = 400_000  # characters of full-file context for the reviewer (262k-token window)

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "request_changes"]},
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "blocking_issues", "summary"],
    "additionalProperties": False,
}


def review(cfg: Config, conn: sqlite3.Connection, attempt_id: int, instructions: str,
           ws: Path, base: str, gates: list[GateResult]) -> dict:
    diff = subprocess.run(["git", "diff", base, "HEAD"], cwd=ws, capture_output=True,
                          text=True, check=True).stdout
    report = "\n".join(f"- {g.gate}: {'pass' if g.passed else 'FAIL'} {g.message}"
                       for g in gates)
    user = f"## Spec\n{instructions}\n\n## Gate report\n{report}\n\n## Diff\n```diff\n{diff}\n```"
    # The diff alone hides what was already fine; show full post-change files when small.
    # (Without this the reviewer rejected a complete type-hint pass, assuming the
    # untouched methods also lacked hints.)
    files = subprocess.run(["git", "diff", "--name-only", base, "HEAD"], cwd=ws,
                           capture_output=True, text=True, check=True).stdout.split()
    budget = FULL_FILE_BUDGET
    for f in files:
        path = ws / f
        if path.is_file() and path.stat().st_size <= budget:
            text = path.read_text(errors="replace")
            budget -= len(text)
            user += f"\n\n## Full file after the change: {f}\n```\n{text}\n```"
    v = chat_json(cfg, "reviewer", cfg.prompt("reviewer"), user,
                  VERDICT_SCHEMA, conn, attempt_id)
    if v["verdict"] == "request_changes" and not v["blocking_issues"]:
        v["verdict"] = "approve"            # no concrete issue -> not blocking
    conn.execute("INSERT INTO reviews (attempt_id, verdict, blocking_issues) VALUES (?,?,?)",
                 (attempt_id, v["verdict"], json.dumps(v["blocking_issues"])))
    return v
