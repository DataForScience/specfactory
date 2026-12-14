"""Spec -> task graph (schema-checked JSON). Rejects plans that break the diff budget."""
from __future__ import annotations

import fnmatch
import json
import sqlite3
import subprocess
import tomllib

from specfactory.config import Config, Line
from specfactory.llm import chat_json

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {"type": "array", "items": {"type": "string"}},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "files_in_play": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": "array", "items": {"type": "integer"}},
                    "estimated_changed_lines": {"type": "integer"},
                },
                "required": ["title", "instructions", "files_in_play", "depends_on",
                             "estimated_changed_lines"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["questions", "tasks"],
    "additionalProperties": False,
}


class PlanRejected(Exception):
    pass


def validate_plan(plan: dict, line: Line) -> list[str]:
    errs = []
    lim = line.limits
    n = len(plan["tasks"])
    for i, t in enumerate(plan["tasks"]):
        if len(t["files_in_play"]) > lim["max_files_changed"]:
            errs.append(f"task {i}: {len(t['files_in_play'])} files > {lim['max_files_changed']}")
        if t["estimated_changed_lines"] > lim["max_diff_lines"]:
            errs.append(f"task {i}: ~{t['estimated_changed_lines']} lines > "
                        f"{lim['max_diff_lines']}")
        for f in t["files_in_play"]:
            if any(f == p.rstrip("/") or f.startswith(p) for p in line.protected):
                errs.append(f"task {i}: protected path {f}")
        for d in t["depends_on"]:
            if not 0 <= d < i:
                errs.append(f"task {i}: depends_on {d} must point to an earlier task")
    if not n and not plan["questions"]:
        errs.append("empty plan with no questions")
    return errs


def installed_packages(line: Line) -> str:
    """Top-level packages in the line's lockfile (what the sandbox can import)."""
    lock_file = line.checkout / "uv.lock"
    if not lock_file.exists():
        return ("(no uv.lock: assume only what the repository's own manifests and lockfiles "
                "already declare)")
    lock = tomllib.loads(lock_file.read_text())
    names = sorted({p["name"] for p in lock.get("package", [])})
    return ", ".join(names) + ", plus the Python standard library"


SOURCE_BUDGET = 400_000      # characters (~100k tokens) of real source for the planner


def source_context(line: Line, text: str, first: list[str] = (),
                   budget: int = SOURCE_BUDGET) -> str:
    """Full text of the files the planner must ground its plan in: `first` (e.g. a failed
    task's files in play), then every tracked path the spec names, then the line's
    `planner_context` globs. Without this the planner guesses at internals from file
    names alone and invents internals that do not exist."""
    tracked = subprocess.run(["git", "ls-files"], cwd=line.checkout, capture_output=True,
                             text=True, check=True).stdout.split()
    named = [f for f in tracked if f in text]
    def match(f: str, g: str) -> bool:     # `**/` may also match zero directories
        return fnmatch.fnmatch(f, g) or fnmatch.fnmatch(f, g.replace("**/", ""))
    globbed = [f for g in line.planner_context for f in sorted(tracked) if match(f, g)]
    out, seen, skipped = [], set(), []
    for f in [*first, *named, *globbed]:
        p = line.checkout / f
        if f in seen or not p.is_file():
            continue
        seen.add(f)
        body = p.read_text(errors="replace")
        if len(body) > budget:
            skipped.append(f)
            continue
        budget -= len(body)
        out.append(f"## Current source: {f}\n```\n{body}\n```")
    if skipped:
        out.append("(Not shown, over the context budget: " + ", ".join(skipped) + ")")
    return "\n\n".join(out)


def plan_spec(cfg: Config, conn: sqlite3.Connection, spec_id: int) -> dict:
    spec = conn.execute("SELECT * FROM specs WHERE id=?", (spec_id,)).fetchone()
    line = cfg.lines[spec["line"]]
    files = subprocess.run(["git", "ls-files"], cwd=line.checkout, capture_output=True,
                           text=True, check=True).stdout
    system = cfg.prompt("planner").format(
        max_files=line.limits["max_files_changed"], max_lines=line.limits["max_diff_lines"],
        protected=", ".join(line.protected), file_list=files,
        dependencies=installed_packages(line))
    user = spec["body"] + "\n\n# Repository source (ground every instruction in this)\n\n" \
        + source_context(line, spec["body"])
    feedback = ""
    for _ in range(2):
        plan = chat_json(cfg, "planner", system, user + feedback, PLAN_SCHEMA, conn,
                         max_tokens=32000)
        errs = validate_plan(plan, line)
        if not errs:
            return plan
        feedback = ("\n\nYour previous plan was rejected:\n- " + "\n- ".join(errs)
                    + "\nSplit or shrink the tasks and try again.")
    raise PlanRejected("; ".join(errs))


def store_plan(conn: sqlite3.Connection, spec_id: int, plan: dict) -> list[int]:
    """Write tasks; depends_on indexes become task ids. Spec waits for human approval."""
    ids: list[int] = []
    conn.execute("BEGIN IMMEDIATE")
    for t in plan["tasks"]:
        deps = [ids[d] for d in t["depends_on"]]
        cur = conn.execute(
            "INSERT INTO tasks (spec_id, title, instructions, files_in_play, depends_on, state)"
            " VALUES (?,?,?,?,?, 'planned')",
            (spec_id, t["title"], t["instructions"], json.dumps(t["files_in_play"]),
             json.dumps(deps)))
        ids.append(cur.lastrowid)
    status = "needs_answers" if plan["questions"] and not ids else "awaiting_approval"
    conn.execute("UPDATE specs SET status=?, questions=? WHERE id=?",
                 (status, json.dumps(plan["questions"]), spec_id))
    conn.execute("COMMIT")
    return ids


SPLIT_RULES = """

## You are re-planning ONE task that failed
A coding agent ran out of steps/time on the task below {tries} time(s) without finishing.
Split it into 2-4 smaller SEQUENTIAL tasks that replace it:
- Each must be finishable by the agent in about {steps} tool calls: read a few files, make
  one focused change, add its tests, run them, commit.
- Each must leave the WHOLE test suite passing on its own (the next one builds on it after
  merge), and each keeps code + its tests together.
- The first task is the smallest useful core; later tasks extend it.
- The original instructions were written WITHOUT seeing the code and may describe
  internals that do not exist. The current source of the files in play is included below:
  base every instruction on what the code ACTUALLY does, name the real functions to change,
  and drop or correct any requirement that contradicts it.
- Cover ONLY the failed task's scope. The spec's other tasks (listed below) already exist
  and will run after yours: never plan work they cover.
- `depends_on` indexes refer to your new list. Return no questions unless truly blocked.
"""


def split_task(cfg: Config, conn: sqlite3.Connection, task_id: int,
               source_budget: int = 400_000) -> dict:
    t = conn.execute("SELECT t.*, s.line, s.body FROM tasks t JOIN specs s ON s.id=t.spec_id "
                     "WHERE t.id=?", (task_id,)).fetchone()
    line = cfg.lines[t["line"]]
    files = subprocess.run(["git", "ls-files"], cwd=line.checkout, capture_output=True,
                           text=True, check=True).stdout
    attempts = conn.execute("SELECT n, steps, minutes, feedback FROM attempts WHERE task_id=? "
                            "ORDER BY n", (task_id,)).fetchall()
    system = cfg.prompt("planner").format(
        max_files=line.limits["max_files_changed"], max_lines=line.limits["max_diff_lines"],
        protected=", ".join(line.protected), file_list=files,
        dependencies=installed_packages(line)) + SPLIT_RULES.format(
        tries=len(attempts), steps=max(20, line.limits["max_agent_steps"] // 2))
    user = (f"## Spec\n{t['body']}\n\n## Failed task t{task_id}: {t['title']}\n"
            f"{t['instructions']}\n\n## Attempts\n") + "\n".join(
               f"- attempt {a['n']}: {a['steps']} steps, {a['minutes']} min: "
               f"{(a['feedback'] or '').strip()[:300]}" for a in attempts)
    others = conn.execute("SELECT id, title FROM tasks WHERE spec_id=? AND id!=? AND state "
                          "!='superseded'", (t["spec_id"], task_id)).fetchall()
    if others:
        user += "\n\n## Other tasks of this spec (NOT yours to plan)\n" + "\n".join(
            f"- t{o['id']}: {o['title']}" for o in others)
    user += "\n\n" + source_context(line, t["body"] + t["instructions"],
                                     first=json.loads(t["files_in_play"]),
                                     budget=source_budget)
    feedback = ""
    for _ in range(2):
        plan = chat_json(cfg, "planner", system, user + feedback, PLAN_SCHEMA, conn,
                         max_tokens=32000)
        errs = validate_plan(plan, line)
        if not plan["tasks"]:
            errs.append("a split must return 2-4 tasks")
        if not errs:
            return plan
        feedback = ("\n\nYour previous split was rejected:\n- " + "\n- ".join(errs)
                    + "\nFix it and try again.")
    raise PlanRejected("; ".join(errs))


def store_split(conn: sqlite3.Connection, task_id: int, plan: dict) -> list[int]:
    """New tasks replace `task_id` (queued: the spec is already approved). Tasks that
    depended on it now depend on all of the new ones. The old task becomes 'superseded'."""
    old = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    old_deps = json.loads(old["depends_on"])
    ids: list[int] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for t in plan["tasks"]:
            deps = old_deps + [ids[d] for d in t["depends_on"]]
            ids.append(conn.execute(
                "INSERT INTO tasks (spec_id, title, instructions, files_in_play, depends_on, "
                "state) VALUES (?,?,?,?,?,'queued')",
                (old["spec_id"], t["title"], t["instructions"],
                 json.dumps(t["files_in_play"]), json.dumps(deps))).lastrowid)
        for d in conn.execute("SELECT id, depends_on FROM tasks WHERE spec_id=? AND id NOT IN "
                              f"({','.join('?' * len(ids))})",
                              (old["spec_id"], *ids)).fetchall():
            deps = json.loads(d["depends_on"])
            if task_id in deps:
                deps = [x for x in deps if x != task_id] + ids
                conn.execute("UPDATE tasks SET depends_on=? WHERE id=?",
                             (json.dumps(deps), d["id"]))
        conn.execute("UPDATE tasks SET state='superseded', updated_at=datetime('now') "
                     "WHERE id=?", (task_id,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return ids
