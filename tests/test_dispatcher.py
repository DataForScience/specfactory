import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from specfactory import db, dispatcher
from specfactory.config import Line
from specfactory.planner import validate_plan

LIMITS = {"night_window": "22:00-06:00", "timezone": "America/New_York",
          "max_files_changed": 5, "max_diff_lines": 200, "max_live_tasks": 4,
          "nightly_task_cap": 8, "max_attempts": 3}
LINE = Line(name="mylib", repo="https://github.com/o/r.git", checkout=Path("."),
            base_branch="main", commands={"test": "true"}, limits=LIMITS,
            protected=["pyproject.toml", ".github/"], low_risk=[])


def at(h, m=0):
    return dt.datetime(2026, 12, 11, h, m, tzinfo=ZoneInfo("America/New_York"))


@pytest.mark.parametrize("h,expected", [(21, False), (22, True), (23, True), (0, True),
                                        (5, True), (6, False), (12, False)])
def test_night_window_wraps_midnight(h, expected):
    assert dispatcher.in_window(LINE, at(h)) is expected


def test_parse_spec_template():
    text = "## Goal\nAdd a Gillespie mode.\n\n## Risk class\nmedium\n"
    assert dispatcher.parse_spec(text) == ("Add a Gillespie mode.", "medium")
    assert dispatcher.parse_spec("## Goal\nx\n")[1] == "high"    # missing risk -> high


def task(files, deps=(), lines=50):
    return {"title": "t", "instructions": "i", "files_in_play": files,
            "depends_on": list(deps), "estimated_changed_lines": lines}


def test_validate_plan():
    ok = {"questions": [], "tasks": [task(["a.py"]), task(["b.py"], deps=[0])]}
    assert validate_plan(ok, LINE) == []
    bad = {"questions": [], "tasks": [task([f"f{i}.py" for i in range(6)]),
                                      task(["pyproject.toml"], lines=500, deps=[1])]}
    errs = validate_plan(bad, LINE)
    assert len(errs) == 4      # too many files, protected, too many lines, forward dep
    assert validate_plan({"questions": [], "tasks": []}, LINE)
    assert validate_plan({"questions": ["which seed?"], "tasks": []}, LINE) == []


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "f.db")
    c.execute("INSERT INTO specs (issue_id, line, risk_class, body) VALUES ('x','mylib',"
              "'low','b')")
    return c


def add_task(conn, state="queued", deps=(), branch=None):
    return conn.execute("INSERT INTO tasks (spec_id, title, files_in_play, depends_on, state,"
                        " branch) VALUES (1,'t','[]',?,?,?)",
                        (json.dumps(list(deps)), state, branch)).lastrowid


def test_ready_tasks_respects_deps(conn):
    a = add_task(conn)
    b = add_task(conn, deps=[a])
    assert [t["id"] for t in dispatcher.ready_tasks(conn)] == [a]
    conn.execute("UPDATE tasks SET state='merged' WHERE id=?", (a,))
    assert [t["id"] for t in dispatcher.ready_tasks(conn)] == [b]


class FakeCfg:
    def __init__(self):
        self.lines = {"mylib": LINE}


def test_recover_requeues_or_adopts_pr(conn, monkeypatch):
    stranded = add_task(conn, state="running")
    published = add_task(conn, state="reviewed", branch="factory/t2-x")
    conn.execute("INSERT INTO attempts (task_id, n, model) VALUES (?,1,'m')", (stranded,))
    monkeypatch.setattr(dispatcher, "find_pr", lambda repo, br:
                        {"number": 7, "url": "u", "state": "OPEN"} if br == "factory/t2-x"
                        else None)
    dispatcher.recover(FakeCfg(), conn)
    st = dict(conn.execute("SELECT id, state FROM tasks").fetchall())
    assert st[stranded] == "queued" and st[published] == "pr_open"
    assert conn.execute("SELECT result FROM attempts").fetchone()[0] == "interrupted"


def test_pause_blocks_dispatch(conn, monkeypatch):
    add_task(conn)
    db.set_paused(conn, True)
    started = []
    monkeypatch.setattr(dispatcher, "run_task", lambda *a: started.append(a))
    dispatcher.dispatch(FakeCfg(), conn, {}, anytime=True)
    assert started == []


def test_store_split_rewires_dependents(tmp_path):
    from specfactory.planner import store_split
    conn = db.connect(tmp_path / "f.db")
    sid = conn.execute("INSERT INTO specs (issue_id, line, risk_class, body, status) VALUES "
                       "('x','mylib','low','b','approved')").lastrowid
    ins = lambda deps, st: conn.execute(
        "INSERT INTO tasks (spec_id, title, files_in_play, depends_on, state) VALUES "
        "(?,?,?,?,?)", (sid, "t", "[]", json.dumps(deps), st)).lastrowid
    big = ins([], "needs_human")
    child = ins([big], "queued")
    plan = {"questions": [], "tasks": [
        {"title": "a", "instructions": "i", "files_in_play": ["a.py"], "depends_on": [],
         "estimated_changed_lines": 50},
        {"title": "b", "instructions": "i", "files_in_play": ["a.py"], "depends_on": [0],
         "estimated_changed_lines": 50}]}
    a, b = store_split(conn, big, plan)
    st = lambda i: conn.execute("SELECT state, depends_on FROM tasks WHERE id=?",
                                (i,)).fetchone()
    assert st(big)["state"] == "superseded"
    assert json.loads(st(b)["depends_on"]) == [a]
    assert sorted(json.loads(st(child)["depends_on"])) == [a, b]
    assert [t["id"] for t in dispatcher.ready_tasks(conn)] == [a]


def test_source_context_named_first_then_globs(tmp_path):
    import subprocess

    from specfactory.planner import source_context
    repo = tmp_path / "r"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n")
    (repo / "tests" / "t.py").write_text("T = 1\n")
    (repo / "big.py").write_text("x" * 100)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    line = Line(name="x", repo="", checkout=repo, base_branch="main", commands={"test": "true"},
                limits=LIMITS, protected=[], low_risk=[], planner_context=["src/**/*.py"])
    ctx = source_context(line, "please edit tests/t.py and big.py", budget=50)
    assert ctx.index("tests/t.py") < ctx.index("src/a.py")      # named files come first
    assert "Not shown, over the context budget: big.py" in ctx
