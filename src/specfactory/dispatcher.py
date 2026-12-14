"""The factory loop: intake -> plan -> (human approves) -> dispatch -> attempt -> gates ->
review -> publish. Retries carry the last failure reason. Restart-safe."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from specfactory import db
from specfactory.agent import AgentSpec, AttemptLimits, run_attempt
from specfactory.config import Config, Line, load
from specfactory.gates import LineConfig, run_gates
from specfactory.planner import PlanRejected, plan_spec, store_plan
from specfactory.publisher import (
    comment,
    find_pr,
    human_feedback,
    pr_body,
    publish,
    repo_slug,
)
from specfactory.reviewer import review
from specfactory.sandbox import PI_PROVIDER, write_pi_models

log = logging.getLogger("specfactory")
LIVE = {"running", "gated", "reviewed"}


# ---- helpers -------------------------------------------------------------------------

def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def in_window(line: Line, now: dt.datetime | None = None) -> bool:
    start, end = line.limits["night_window"].split("-")
    now = now or dt.datetime.now(ZoneInfo(line.limits["timezone"]))
    t = now.strftime("%H:%M")
    return (start <= t < end) if start < end else (t >= start or t < end)


def window_start(line: Line) -> dt.datetime:
    tz = ZoneInfo(line.limits["timezone"])
    now = dt.datetime.now(tz)
    h, m = map(int, line.limits["night_window"].split("-")[0].split(":"))
    s = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return s if s <= now else s - dt.timedelta(days=1)


def parse_spec(text: str) -> tuple[str, str]:
    title = next((ln.strip("# ").strip() for ln in text.splitlines() if ln.strip()), "untitled")
    m = re.search(r"^## Goal\s*\n+(.+)$", text, re.MULTILINE)
    title = m.group(1).strip() if m else title
    r = re.search(r"^## Risk class\s*\n+\s*(low|medium|high)", text, re.MULTILINE | re.IGNORECASE)
    return title[:120], (r.group(1).lower() if r else "high")


def gate_config(cfg: Config, line: Line) -> LineConfig:
    return LineConfig(name=line.name, image=line.image, protected=line.protected,
                      max_diff_lines=line.limits["max_diff_lines"],
                      max_files_changed=line.limits["max_files_changed"],
                      commands=line.commands, scenarios_dir=line.scenarios_dir,
                      scenario_output=cfg.scenario_output_dir,
                      cpus=int(cfg.sandbox.get("cpus", 2)),
                      memory=str(cfg.sandbox.get("memory", "8g")))


def agent_spec(cfg: Config) -> AgentSpec:
    return AgentSpec(model=cfg.roles["implementer"].model, models_json=write_pi_models(cfg),
                     network=cfg.network, provider=PI_PROVIDER)


# ---- intake & planning ---------------------------------------------------------------

def intake_folder(cfg: Config, conn: sqlite3.Connection) -> None:
    """Local stand-in for the Linear poller: specs/<line>/*.md become spec records."""
    for line in cfg.lines:
        for p in sorted((cfg.specs_dir / line).glob("*.md")):
            key = f"{line}/{p.stem}"
            if conn.execute("SELECT 1 FROM specs WHERE issue_id=?", (key,)).fetchone():
                continue
            text = p.read_text()
            title, risk = parse_spec(text)
            conn.execute("INSERT INTO specs (issue_id, line, risk_class, title, body, "
                         "source_path) VALUES (?,?,?,?,?,?)",
                         (key, line, risk, title, text, str(p)))
            log.info("intake: %s (%s)", key, risk)


def plan_new_specs(cfg: Config, conn: sqlite3.Connection) -> None:
    for spec in conn.execute("SELECT id, issue_id FROM specs WHERE status='new'").fetchall():
        conn.execute("UPDATE specs SET status='planning' WHERE id=?", (spec["id"],))
        try:
            plan = plan_spec(cfg, conn, spec["id"])
            ids = store_plan(conn, spec["id"], plan)
            log.info("planned %s: %d tasks, %d questions", spec["issue_id"], len(ids),
                     len(plan["questions"]))
        except (PlanRejected, Exception) as e:  # noqa: BLE001 - park any planner failure
            conn.execute("UPDATE specs SET status='needs_answers', questions=? WHERE id=?",
                         (json.dumps([f"planner failed: {e}"]), spec["id"]))
            log.warning("plan failed %s: %s", spec["issue_id"], e)


# ---- one task attempt ------------------------------------------------------------------

def prepare_workspace(cfg: Config, line: Line, task: sqlite3.Row) -> tuple[Path, str]:
    if task["workspace"] and Path(task["workspace"]).is_dir():
        return Path(task["workspace"]), task["base_sha"]
    ws = cfg.work_dir / line.name / f"t{task['id']}"
    if ws.exists():
        shutil.rmtree(ws)
    ws.parent.mkdir(parents=True, exist_ok=True)
    # A clone, not a worktree: a worktree's .git points outside the container mount.
    subprocess.run(["git", "clone", "-q", "--branch", line.base_branch, str(line.checkout),
                    str(ws)], check=True)
    base = git(ws, "rev-parse", "HEAD")
    if not (ws / "AGENTS.md").exists():
        shutil.copy(line.agents_md, ws / "AGENTS.md")
        with (ws / ".git" / "info" / "exclude").open("a") as f:
            f.write("AGENTS.md\n")
    return ws, base


def build_prompt(task: sqlite3.Row) -> str:
    p = (f"# Task t{task['id']}: {task['title']}\n\n{task['instructions']}\n\n"
         f"Files in play: {', '.join(json.loads(task['files_in_play']))}\n")
    if task["feedback"]:
        p += ("\n## Your previous attempt was rejected\nYour earlier commits are still in "
              f"the repo. Fix this and commit again:\n\n{task['feedback']}\n")
    return p


def run_task(cfg: Config, task_id: int) -> None:
    conn = db.connect(cfg.db_path)
    task = conn.execute("SELECT t.*, s.line, s.issue_id FROM tasks t JOIN specs s "
                        "ON s.id=t.spec_id WHERE t.id=?", (task_id,)).fetchone()
    line = cfg.lines[task["line"]]
    lim = line.limits
    try:
        ws, base = prepare_workspace(cfg, line, task)
        conn.execute("UPDATE tasks SET workspace=?, base_sha=? WHERE id=?",
                     (str(ws), base, task_id))
        n = conn.execute("SELECT COALESCE(MAX(n),0)+1 FROM attempts WHERE task_id=?",
                         (task_id,)).fetchone()[0]
        trace = cfg.traces_dir / f"t{task_id}-a{n}.jsonl"
        att = conn.execute("INSERT INTO attempts (task_id, n, model, trace_path) "
                           "VALUES (?,?,?,?)", (task_id, n, cfg.roles["implementer"].model,
                                                str(trace))).lastrowid
        res = run_attempt(build_prompt(task), ws, trace, image=line.image,
                          agent=agent_spec(cfg),
                          limits=AttemptLimits(max_steps=lim["max_agent_steps"],
                                               max_minutes=lim["max_minutes_per_attempt"],
                                               cpus=int(cfg.sandbox.get("cpus", 2)),
                                               memory=str(cfg.sandbox.get("memory", "8g"))),
                          thinking=cfg.roles["implementer"].reasoning_effort,
                          label=f"specfactory.task={task_id}")
        conn.execute("UPDATE attempts SET steps=?, output_tokens=?, minutes=?, result=? "
                     "WHERE id=?", (res.steps, res.output_tokens, res.minutes,
                                    res.status, att))
        conn.execute("INSERT INTO model_calls (attempt_id, role, input_tokens, output_tokens,"
                     " latency_ms) VALUES (?,?,?,?,?)", (att, "implementer", res.input_tokens,
                                                         res.output_tokens,
                                                         int(res.minutes * 60000)))
        if res.status == "crashed":
            return _fail(conn, task_id, att, n - task["round_base"], lim,
                         "The agent process crashed: "
                         + res.stderr_tail[-500:], result="error")

        gates = run_gates(ws, base, gate_config(cfg, line))
        for g in gates:
            conn.execute("INSERT INTO gate_results (attempt_id, gate, result, failed_category,"
                         " detail) VALUES (?,?,?,?,?)", (att, g.gate,
                                                         "pass" if g.passed else "fail",
                                                         g.failed_category, g.message))
        failed = next((g for g in gates if not g.passed), None)
        if failed:
            extra = (" (you stopped early: step or time limit)"
                     if res.status.startswith("aborted") else "")
            return _fail(conn, task_id, att, n - task["round_base"], lim,
                         f"Gate `{failed.gate}` failed{extra}:\n{failed.message}",
                         result="gate_fail")
        db.transition(conn, task_id, "gated")

        verdict = review(cfg, conn, att, build_prompt(task), ws, base, gates)
        if verdict["verdict"] != "approve":
            return _fail(conn, task_id, att, n - task["round_base"], lim, "Code review requested changes:\n- "
                         + "\n- ".join(verdict["blocking_issues"]), result="review_fail")
        db.transition(conn, task_id, "reviewed")
        conn.execute("UPDATE attempts SET result='pass' WHERE id=?", (att,))

        spec = conn.execute("SELECT * FROM specs WHERE id=?", (task["spec_id"],)).fetchone()
        attempt = conn.execute("SELECT * FROM attempts WHERE id=?", (att,)).fetchone()
        num, url = publish(conn, task_id, line.repo, line.base_branch, ws,
                           pr_body(task, spec, gates, verdict, attempt),
                           check=(gates, verdict))
        db.transition(conn, task_id, "pr_open")
        conn.execute("UPDATE tasks SET feedback=NULL WHERE id=?", (task_id,))
        log.info("t%d: PR #%d %s", task_id, num, url)
    except Exception:
        log.exception("t%d crashed in orchestrator", task_id)
        state = conn.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        if state in LIVE:
            conn.execute("UPDATE tasks SET state='needs_human', feedback=? WHERE id=?",
                         ("orchestrator error; see log", task_id))
    finally:
        conn.close()


def _fail(conn, task_id, att, n, lim, reason, result) -> None:
    conn.execute("UPDATE attempts SET result=?, feedback=? WHERE id=?", (result, reason, att))
    conn.execute("UPDATE tasks SET feedback=? WHERE id=?", (reason, task_id))
    nxt = "needs_human" if n >= lim["max_attempts"] else "queued"
    db.transition(conn, task_id, nxt)
    log.info("t%d attempt %d: %s -> %s", task_id, n, result, nxt)


# ---- recovery, merge sync, dispatch ------------------------------------------------------

def recover(cfg: Config, conn: sqlite3.Connection) -> None:
    """After a crash/restart: never leave tasks stranded, never open a duplicate PR."""
    n = conn.execute("UPDATE specs SET status='new' WHERE status='planning'").rowcount
    if n:
        log.info("recovered %d spec(s) interrupted mid-planning", n)
    for t in conn.execute("SELECT t.*, s.line FROM tasks t JOIN specs s ON s.id=t.spec_id "
                          "WHERE t.state IN ('running','gated','reviewed')").fetchall():
        line = cfg.lines[t["line"]]
        pr = find_pr(repo_slug(line.repo), t["branch"]) if t["branch"] else None
        if pr and pr["state"] == "OPEN":
            conn.execute("UPDATE tasks SET state='pr_open', pr_number=?, pr_url=? WHERE id=?",
                         (pr["number"], pr["url"], t["id"]))
        else:
            conn.execute("UPDATE attempts SET result=COALESCE(result,'interrupted') "
                         "WHERE task_id=? AND result IS NULL", (t["id"],))
            conn.execute("UPDATE tasks SET state='queued' WHERE id=?", (t["id"],))
        log.info("recovered t%d from %s", t["id"], t["state"])


def sync_prs(cfg: Config, conn: sqlite3.Connection) -> None:
    for t in conn.execute("SELECT t.id, t.branch, t.pr_number, t.updated_at, s.line FROM "
                          "tasks t JOIN specs s ON s.id=t.spec_id WHERE t.state='pr_open'"
                          ).fetchall():
        repo = repo_slug(cfg.lines[t["line"]].repo)
        pr = find_pr(repo, t["branch"])
        if pr and pr["state"] == "MERGED":
            db.transition(conn, t["id"], "merged")
            log.info("t%d merged", t["id"])
            continue
        if not pr or pr["state"] != "OPEN":
            continue
        # A human comment on the PR becomes a follow-up attempt (does not count toward
        # the 3-attempt cap for the original run: the cap is per round of feedback).
        since = t["updated_at"].replace(" ", "T") + "Z"
        notes = human_feedback(repo, pr["number"], since)
        if notes:
            fb = "Reviewer (human) comments on your pull request:\n\n" + "\n\n---\n\n".join(notes)
            conn.execute("UPDATE tasks SET feedback=?, round_base=(SELECT COALESCE(MAX(n),0) "
                         "FROM attempts WHERE task_id=?) WHERE id=?", (fb, t["id"], t["id"]))
            db.transition(conn, t["id"], "queued")
            comment(repo, pr["number"], "Got it — queued a follow-up attempt.")
            log.info("t%d: PR comment -> follow-up attempt", t["id"])
    conn.execute("UPDATE specs SET status='done' WHERE status='approved' AND NOT EXISTS "
                 "(SELECT 1 FROM tasks WHERE spec_id=specs.id AND state NOT IN ('merged','superseded'))")


def ready_tasks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    out = []
    for t in conn.execute("SELECT t.*, s.line FROM tasks t JOIN specs s ON s.id=t.spec_id "
                          "WHERE t.state='queued' ORDER BY t.id").fetchall():
        deps = json.loads(t["depends_on"])
        if all(conn.execute("SELECT state FROM tasks WHERE id=?", (d,)).fetchone()[0]
               == "merged" for d in deps):
            out.append(t)
    return out


def started_tonight(conn: sqlite3.Connection, line: Line) -> int:
    since = window_start(line).astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M:%S")
    return conn.execute("SELECT COUNT(DISTINCT a.task_id) FROM attempts a JOIN tasks t ON "
                        "t.id=a.task_id JOIN specs s ON s.id=t.spec_id WHERE s.line=? AND "
                        "a.n=1 AND a.started_at>=?", (line.name, since)).fetchone()[0]


def dispatch(cfg: Config, conn: sqlite3.Connection, threads: dict[int, threading.Thread],
             anytime: bool = False) -> None:
    for tid in [t for t, th in threads.items() if not th.is_alive()]:
        del threads[tid]
    if db.is_paused(conn):
        return
    for t in ready_tasks(conn):
        line = cfg.lines[t["line"]]
        if not anytime and not in_window(line):
            continue
        if len(threads) >= line.limits["max_live_tasks"]:
            break
        first = not conn.execute("SELECT 1 FROM attempts WHERE task_id=?", (t["id"],)).fetchone()
        if first and started_tonight(conn, line) >= line.limits["nightly_task_cap"]:
            continue
        db.transition(conn, t["id"], "running")
        th = threading.Thread(target=run_task, args=(cfg, t["id"]), daemon=True,
                              name=f"t{t['id']}")
        threads[t["id"]] = th
        th.start()
        log.info("dispatched t%d: %s", t["id"], t["title"])


def fetch_lines(cfg: Config) -> None:
    for line in cfg.lines.values():
        b = line.base_branch
        subprocess.run(["git", "fetch", "-q", "origin", b], cwd=line.checkout, check=False)
        subprocess.run(["git", "merge", "-q", "--ff-only", f"origin/{b}"], cwd=line.checkout,
                       check=False)


def linear_pass(cfg: Config, conn: sqlite3.Connection, state: dict) -> None:
    """Linear outages must never stop the factory: log and try again next poll."""
    from specfactory import linear
    try:
        if "client" not in state:
            state["client"] = linear.client(cfg)
        if state["client"] is not None:
            linear.sync(cfg, conn, state["client"])
    except (linear.LinearError, OSError, KeyError) as e:
        log.warning("linear sync failed: %s", e)
        state.pop("client", None)


def single_instance(cfg: Config):
    """Exclusive lock: two loops would race on git, Linear, and task state."""
    import fcntl
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    f = (cfg.db_path.parent / "loop.lock").open("w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another specfactory loop is already running for this home "
                         "(systemctl --user status specfactory); stop it first") from None
    f.write(str(__import__("os").getpid()))
    f.flush()
    return f


def main_loop(anytime: bool = False, once: bool = False, poll: int | None = None) -> None:
    cfg = load()
    poll = poll or cfg.poll_interval
    _lock = single_instance(cfg)  # held for the life of the process
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg.db_path)
    recover(cfg, conn)
    threads: dict[int, threading.Thread] = {}
    lin: dict = {}
    log.info("factory loop started (lines: %s, linear: %s, anytime: %s)",
             ", ".join(cfg.lines), "on" if cfg.linear.get("enabled") else "off", anytime)
    passes = 0
    while True:
        passes += 1
        if passes % 60 == 1:                 # hourly heartbeat at the default 60s poll
            log.info("heartbeat: pass %d, %d live task(s), paused=%s", passes, len(threads),
                     db.is_paused(conn))
        fetch_lines(cfg)
        intake_folder(cfg, conn)
        linear_pass(cfg, conn, lin)          # intake + mirror plans/questions/approvals
        plan_new_specs(cfg, conn)
        sync_prs(cfg, conn)
        dispatch(cfg, conn, threads, anytime=anytime)
        linear_pass(cfg, conn, lin)          # push fresh plans and task states right away
        if once:
            for th in list(threads.values()):
                th.join()
            return
        # pause takes effect within `poll` seconds; check more often than that
        for _ in range(poll // 5):
            time.sleep(5)
            if any(not th.is_alive() for th in threads.values()):
                break
