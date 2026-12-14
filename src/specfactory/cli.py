"""specfactory: specs in, tested pull requests out.

Setup:     init, line add, scenarios init, serving up, sandbox build, doctor, systemd install
Daily use: status, specs, approve, show, split, retry, pause/resume, digest
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from specfactory import __version__, db
from specfactory.config import load, secrets_dir


def cmd_status(conn, _a) -> None:
    paused = db.is_paused(conn)
    svc = subprocess.run(["systemctl", "--user", "is-active", "specfactory"],
                         capture_output=True, text=True, check=False).stdout.strip() or "n/a"
    print(f"service: {svc}   dispatch: {'PAUSED' if paused else 'running'}")
    specs = conn.execute("SELECT id, issue_id, status, title FROM specs WHERE status NOT IN "
                         "('done','failed') ORDER BY id").fetchall()
    if specs:
        print("specs:")
        for sp in specs:
            print(f"  s{sp['id']:<3} {sp['status']:<18} {sp['issue_id']:<14} {sp['title'][:55]}")
    live = subprocess.run(["docker", "ps", "--filter", "label=specfactory.task", "--format",
                           '{{.Label "specfactory.task"}}\t{{.RunningFor}}'],
                          capture_output=True, text=True, check=False).stdout.split("\n")
    live = [ln.split("\t") for ln in live if ln.strip()]
    if live:
        print("agent containers:  " + "  ".join(f"t{t} ({age})" for t, age in live))
    rows = conn.execute("SELECT state, COUNT(*) n FROM tasks GROUP BY state").fetchall()
    print("tasks:  " + ("  ".join(f"{r['state']}={r['n']}" for r in rows) or "none"))
    print()
    for t in conn.execute(
            "SELECT t.id, t.state, t.title, t.pr_url, (SELECT COUNT(*) FROM attempts a WHERE "
            "a.task_id=t.id) AS tries FROM tasks t WHERE t.state NOT IN ('merged', "
            "'superseded') ORDER BY t.id").fetchall():
        print(f"  t{t['id']:<4} {t['state']:<12} tries={t['tries']}  {t['title'][:60]}"
              + (f"  {t['pr_url']}" if t["pr_url"] else ""))


def cmd_specs(conn, _a) -> None:
    for s in conn.execute("SELECT * FROM specs ORDER BY id").fetchall():
        n = conn.execute("SELECT COUNT(*) FROM tasks WHERE spec_id=?", (s["id"],)).fetchone()[0]
        print(f"s{s['id']:<3} {s['status']:<18} {s['risk_class']:<6} {s['issue_id']}  "
              f"({n} tasks)  {s['title'][:60]}")
        for q in json.loads(s["questions"]):
            print(f"      ? {q}")
        if s["status"] == "awaiting_approval":
            for t in conn.execute("SELECT * FROM tasks WHERE spec_id=?", (s["id"],)):
                print(f"      t{t['id']} {t['title']}  files={json.loads(t['files_in_play'])}"
                      f"  deps={json.loads(t['depends_on'])}")


def cmd_show(conn, a) -> None:
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (a.task,)).fetchone()
    print(f"t{t['id']} [{t['state']}] {t['title']}\n\n{t['instructions']}\n")
    for at in conn.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY n", (a.task,)):
        print(f"attempt {at['n']}: {at['result']} steps={at['steps']} "
              f"out_tokens={at['output_tokens']} min={at['minutes']}  {at['trace_path']}")
        for g in conn.execute("SELECT * FROM gate_results WHERE attempt_id=?", (at["id"],)):
            print(f"    {g['gate']:<13} {g['result']}  {(g['detail'] or '')[:100]}")
        if at["feedback"]:
            print("    feedback: " + at["feedback"][:300].replace("\n", "\n              "))


def cmd_approve(conn, a) -> None:
    sid = int(a.spec.lstrip("s"))
    n = db.approve_spec(conn, sid)
    print(f"s{sid}: {n} tasks queued")


def cmd_replan(conn, a) -> None:
    sid = int(a.spec.lstrip("s"))
    n = conn.execute("DELETE FROM tasks WHERE spec_id=? AND state='planned'", (sid,)).rowcount
    conn.execute("UPDATE specs SET status='new', questions='[]' WHERE id=?", (sid,))
    print(f"s{sid}: dropped {n} planned tasks; will re-plan on the next pass")


def cmd_split(conn, a) -> None:
    from specfactory.planner import split_task, store_split
    old = conn.execute("SELECT state, title FROM tasks WHERE id=?", (a.task,)).fetchone()
    if old["state"] not in ("needs_human", "queued"):
        sys.exit(f"t{a.task} is {old['state']}; only needs_human or queued tasks can be split")
    print(f"asking the planner to split t{a.task}: {old['title']} ...")
    plan = split_task(load(), conn, a.task)
    ids = store_split(conn, a.task, plan)
    print(f"t{a.task} superseded by " + ", ".join(f"t{i}" for i in ids) + " (queued):")
    for i, t in zip(ids, plan["tasks"], strict=True):
        print(f"  t{i} ~{t['estimated_changed_lines']} lines  {t['title']}\n"
              f"       files={t['files_in_play']}")


def cmd_pause(conn, _a) -> None:
    db.set_paused(conn, True)
    print("paused: no new dispatch (running attempts finish)")


def cmd_resume(conn, _a) -> None:
    db.set_paused(conn, False)
    print("resumed")


def cmd_retry(conn, a) -> None:
    db.transition(conn, a.task, "queued")
    if a.fresh:
        conn.execute("UPDATE tasks SET workspace=NULL, feedback=NULL WHERE id=?", (a.task,))
    print(f"t{a.task} queued")


def cmd_kill(conn, a) -> None:
    ids = subprocess.run(["docker", "ps", "-q", "--filter", f"label=specfactory.task={a.task}"],
                         capture_output=True, text=True, check=False).stdout.split()
    if ids:
        subprocess.run(["docker", "kill", *ids], capture_output=True, check=False)
    conn.execute("UPDATE tasks SET state='needs_human', feedback='killed by operator' "
                 "WHERE id=?", (a.task,))
    print(f"t{a.task}: killed {len(ids)} container(s), parked in needs_human")


def cmd_run(_conn, a) -> None:
    from specfactory.dispatcher import main_loop
    main_loop(anytime=a.anytime, once=a.once)


def cmd_digest(_conn, a) -> None:
    import datetime as dt

    from specfactory.digest import digest
    cfg = load()
    text = digest(cfg, hours=a.hours)
    print(text)
    if a.save:
        out = cfg.home / "digests" / f"{dt.date.today()}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
    if a.post:
        from specfactory import linear
        lin = linear.client(cfg)
        if lin is None:
            sys.exit("linear is disabled in specfactory.toml")
        lin.comment(lin.log_issue_id, "\n" + text)
        print("posted to Linear:", lin.log_title)


def cmd_linear_setup(_conn, _a) -> None:
    from specfactory import linear
    lin = linear.client(load())
    if lin is None:
        sys.exit("linear is disabled in specfactory.toml ([linear] enabled = true)")
    print(f"team {lin.team_key}: states {sorted(lin.state_ids)}")
    print(f"label `{lin.label}` ready; log issue id {lin.log_issue_id}")


# ---- setup & operations ----------------------------------------------------------------

def cmd_init(_conn, a) -> None:
    from specfactory import admin
    home = admin.init(a.home, a.backend, a.model, a.force)
    print(f"created {home}/specfactory.toml ({a.backend} backend)\n\nnext:")
    if a.backend == "openrouter":
        print(f"  1. put OPENROUTER_API_KEY in {secrets_dir() / 'secrets.env'}")
    else:
        print("  1. make sure Ollama (or another OpenAI-compatible server) serves the models "
              "in specfactory.toml")
    print("  2. specfactory serving up\n"
          "  3. specfactory line add <name> --repo https://github.com/<org>/<repo>.git "
          "--checkout ~/src/<repo>\n"
          "  4. specfactory sandbox build <name>\n  5. specfactory doctor")


def cmd_line_add(_conn, a) -> None:
    from specfactory import admin
    f = admin.add_line(a.home, a.name, a.repo, a.checkout, a.base, a.scenarios)
    print(f"created {f} and {f.with_suffix('.AGENTS.md').name}; edit both, then "
          f"`specfactory sandbox build {a.name}`")


def cmd_scenarios_init(_conn, a) -> None:
    from specfactory import admin
    cfg = load(a.home)
    line = cfg.lines[a.line]
    target = Path(a.dir).expanduser() if a.dir else line.scenarios_dir
    if target is None:
        sys.exit(f"set [scenarios] dir in lines/{a.line}.toml or pass --dir")
    print(f"hidden scenario suite scaffolded in {admin.scenarios_init(target)}; keep it out of "
          "every repo the agents can read")


def cmd_serving(_conn, a) -> None:
    from specfactory import serving
    cfg = load(a.home)
    if a.action == "render":
        print(f"rendered {serving.render(cfg)}/Caddyfile and compose.yaml")
    elif a.action == "up":
        serving.up(cfg)
        print(f"role proxy on 127.0.0.1:{cfg.proxy_port}; sandboxes reach it as http://proxy:8080")
    else:
        serving.down(cfg)


def cmd_sandbox(_conn, a) -> None:
    from specfactory import sandbox
    cfg = load(a.home)
    names = list(cfg.lines) if a.line == "all" else [a.line]
    for n in names:
        print(f"built {sandbox.build(cfg, cfg.lines[n])} -> {cfg.lines[n].image}")


def cmd_systemd(_conn, a) -> None:
    from specfactory import admin
    if a.action == "install":
        units = admin.systemd_install(a.home, start=not a.no_start)
        print("installed " + ", ".join(units) + "\nlogs: journalctl --user -u specfactory -f")
        print("tip: `loginctl enable-linger $USER` keeps it running after you log out")
    elif a.action == "uninstall":
        admin.systemd_uninstall()
        print("removed specfactory units")
    else:
        for name, text in admin.systemd_units(load(a.home).home).items():
            print(f"# {name}\n{text}")


def cmd_doctor(_conn, a) -> None:
    from specfactory import admin
    sys.exit(0 if admin.doctor(a.home) else 1)


def cmd_github_app(_conn, a) -> None:
    from specfactory import github_app_setup
    print(f"open http://localhost:{a.port} in a browser on this machine, or tunnel it:\n"
          f"  ssh -L {a.port}:localhost:{a.port} <this-host>")
    github_app_setup.main(a.org, a.name, a.port)


def cmd_linear(_conn, a) -> None:
    cmd_linear_setup(_conn, a)


def cmd_bench(_conn, a) -> None:
    import asyncio

    from specfactory import bench
    cfg = load(a.home)
    url = cfg.role_url(a.role, host=True)
    model = cfg.roles[a.role].model
    if a.mode == "throughput":
        asyncio.run(bench.throughput(url, model, a.streams))
    else:
        asyncio.run(bench.toolcalls(url, model, a.n))


def cmd_eval(_conn, a) -> None:
    from specfactory import evals
    caught, total, _ = evals.mutants(load(a.home), a.line, Path(a.file))
    sys.exit(0 if total and caught >= 0.9 * total else 1)


def cmd_try(_conn, a) -> None:
    from specfactory import adhoc
    adhoc.run(load(a.home), a.line, Path(a.task_file))


NEEDS_DB = {"status", "specs", "show", "approve", "replan", "split", "pause", "resume",
            "retry", "kill"}
NEEDS_DOCKER = {"run", "kill", "status", "sandbox", "serving", "doctor", "try", "systemd",
                "eval"}


def task_id(s: str) -> int:
    return int(s.lstrip("t"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specfactory", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"specfactory {__version__}")
    ap.add_argument("--home", help="factory home (default: $SPECFACTORY_HOME or ~/specfactory)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, help_, **kw):
        return sub.add_parser(name, help=help_, **kw)

    # setup
    p = add("init", "create a factory home")
    p.add_argument("--backend", choices=["local", "openrouter"], default="local")
    p.add_argument("--model", help="use this model for every role")
    p.add_argument("--force", action="store_true")
    p = add("line", "manage product lines")
    p.add_argument("action", choices=["add"])
    p.add_argument("name")
    p.add_argument("--repo", required=True, help="https://github.com/<org>/<repo>.git")
    p.add_argument("--checkout", required=True, help="local clone path")
    p.add_argument("--base", default="main")
    p.add_argument("--scenarios", help="hidden scenario dir (default ~/specfactory-scenarios/<name>)")
    p = add("scenarios", "scaffold a hidden scenario suite")
    p.add_argument("action", choices=["init"])
    p.add_argument("line")
    p.add_argument("--dir")
    p = add("serving", "role proxy in front of the model backends")
    p.add_argument("action", choices=["up", "down", "render"])
    p = add("sandbox", "sandbox images")
    p.add_argument("action", choices=["build"])
    p.add_argument("line", help="line name or `all`")
    p = add("systemd", "run as a user service")
    p.add_argument("action", choices=["install", "uninstall", "show"])
    p.add_argument("--no-start", action="store_true")
    add("doctor", "check the whole setup")
    p = add("github-app", "create the factory's GitHub App")
    p.add_argument("action", choices=["create"])
    p.add_argument("--org", required=True)
    p.add_argument("--name", help="app name (default <org>-specfactory)")
    p.add_argument("--port", type=int, default=8765)
    p = add("linear", "Linear integration")
    p.add_argument("action", choices=["setup"])
    p = add("bench", "benchmark a role's model")
    p.add_argument("mode", choices=["throughput", "toolcalls"])
    p.add_argument("--role", default="implementer", choices=["implementer", "planner",
                                                              "reviewer"])
    p.add_argument("--streams", type=int, nargs="+", default=[1, 2, 4])
    p.add_argument("-n", type=int, default=50)
    p = add("eval", "check that the gates catch planted bugs")
    p.add_argument("action", choices=["mutants"])
    p.add_argument("line")
    p.add_argument("file", help="mutants.toml ([[mutant]] name/file/old/new)")
    p = add("try", "run one hand-written task in a sandbox (no gates, no PR)")
    p.add_argument("line")
    p.add_argument("task_file")
    # daily use
    add("status", "what is running")
    add("specs", "specs, plans and planner questions")
    p = add("show", "one task: attempts, gates, feedback, traces")
    p.add_argument("task", type=task_id)
    p = add("approve", "queue a planned spec")
    p.add_argument("spec")
    p = add("replan", "drop a spec's planned tasks and plan again")
    p.add_argument("spec")
    p = add("split", "re-plan a failed task into smaller ones")
    p.add_argument("task", type=task_id)
    add("pause", "stop dispatching new attempts")
    add("resume", "resume dispatch")
    p = add("retry", "queue a task again")
    p.add_argument("task", type=task_id)
    p.add_argument("--fresh", action="store_true", help="discard workspace and feedback")
    p = add("kill", "stop a task's container and park it")
    p.add_argument("task", type=task_id)
    p = add("run", "the orchestrator loop")
    p.add_argument("--anytime", action="store_true", help="ignore the dispatch window")
    p.add_argument("--once", action="store_true", help="one pass, wait for attempts, exit")
    p = add("digest", "metrics, PRs awaiting review, blocked tasks")
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--post", action="store_true", help="post to the Linear Factory Log")
    p.add_argument("--save", action="store_true", help="write <home>/digests/<date>.md")
    return ap


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    a = build_parser().parse_args(argv)
    if a.home:
        os.environ["SPECFACTORY_HOME"] = str(Path(a.home).expanduser())
    if a.cmd in NEEDS_DOCKER and (wrapped := admin_wrap([sys.executable, "-m", "specfactory",
                                                         *argv])):
        os.execvp(wrapped[0], wrapped)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect(load().db_path) if a.cmd in NEEDS_DB else None
    name = {"line": "line_add", "scenarios": "scenarios_init", "github-app": "github_app"
            }.get(a.cmd, a.cmd.replace("-", "_"))
    globals()[f"cmd_{name}"](conn, a)


def admin_wrap(argv: list[str]) -> list[str] | None:
    from specfactory.admin import docker_group_wrap
    return docker_group_wrap(argv)


if __name__ == "__main__":
    main()
