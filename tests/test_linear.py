"""Linear sync logic against an in-memory fake (no network)."""
import json
from pathlib import Path
from types import SimpleNamespace

from specfactory import db, linear


class FakeLinear:
    def __init__(self):
        self.calls, self.n = [], 0
        self.log_issue_id = "log"

    def create_issue(self, title, description, parent_id=None, state=None):
        self.n += 1
        self.calls.append(("create", title, parent_id, state))
        return {"id": f"u{self.n}", "identifier": f"ENG-{self.n}", "url": "x"}

    def set_state(self, issue_id, state):
        self.calls.append(("state", issue_id, state))

    def comment(self, issue_id, body):
        self.calls.append(("comment", issue_id, body))

    def attach_url(self, issue_id, url, title):
        self.calls.append(("attach", issue_id, url))

    def comments(self, issue_id):
        return [{"body": "use the closed form", "createdAt": "2099-01-01T00:00:00.000Z"}]


CFG = SimpleNamespace(lines={"mylib": None})


def issue(state="Backlog", comments=(), desc="## Goal\nX\n\n## Risk class\nlow\n"):
    return {"id": "P", "identifier": "ENG-9", "title": "Peak", "description": desc,
            "url": "u", "state": {"name": state},
            "labels": {"nodes": [{"name": "factory"}, {"name": "mylib"}]},
            "comments": {"nodes": list(comments)}, "children": {"nodes": []}}


def setup(tmp_path: Path):
    conn = db.connect(tmp_path / "f.db")
    lin = FakeLinear()
    linear.intake(CFG, conn, lin, issue())
    return conn, lin, conn.execute("SELECT * FROM specs").fetchone()


def spec_row(conn):
    return conn.execute("SELECT * FROM specs").fetchone()


def add_task(conn, sid, state="planned"):
    return conn.execute("INSERT INTO tasks (spec_id, title, files_in_play, state) VALUES "
                        "(?,?,?,?)", (sid, "do it", '["a.py"]', state)).lastrowid


def test_line_for():
    assert linear.line_for(["factory", "Mylib"], ["mylib", "other"]) == "mylib"
    assert linear.line_for(["factory"], ["mylib"]) == "mylib"
    assert linear.line_for(["factory"], ["a", "b"]) is None


def test_human_comments_skip_factory_and_old():
    nodes = [{"body": "[specfactory] Plan", "createdAt": "2026-01-02"},
             {"body": "old", "createdAt": "2026-01-01"},
             {"body": "new", "createdAt": "2026-01-03"}]
    assert [c["body"] for c in linear.human_comments(nodes, "2026-01-01T12")] == ["new"]


def test_intake_is_idempotent(tmp_path):
    conn, lin, s = setup(tmp_path)
    linear.intake(CFG, conn, lin, issue())
    assert conn.execute("SELECT COUNT(*) FROM specs").fetchone()[0] == 1
    assert (s["line"], s["risk_class"], s["issue_id"]) == ("mylib", "low", "ENG-9")


def test_plan_posted_then_ready_approves(tmp_path):
    conn, lin, s = setup(tmp_path)
    tid = add_task(conn, s["id"])
    conn.execute("UPDATE specs SET status='awaiting_approval' WHERE id=?", (s["id"],))
    linear.sync_spec(conn, lin, spec_row(conn), issue())
    assert ("create", f"t{tid}: do it", "P", "Backlog") in lin.calls
    assert conn.execute("SELECT linear_uuid FROM tasks").fetchone()[0] == "u1"
    linear.sync_spec(conn, lin, spec_row(conn), issue())            # still Backlog: no-op
    assert conn.execute("SELECT state FROM tasks").fetchone()[0] == "planned"
    linear.sync_spec(conn, lin, spec_row(conn), issue("Ready"))
    assert conn.execute("SELECT state FROM tasks").fetchone()[0] == "queued"
    assert spec_row(conn)["status"] == "approved"


def test_comment_on_unapproved_plan_replans(tmp_path):
    conn, lin, s = setup(tmp_path)
    add_task(conn, s["id"])
    conn.execute("UPDATE specs SET status='awaiting_approval' WHERE id=?", (s["id"],))
    linear.sync_spec(conn, lin, spec_row(conn), issue())
    c = {"body": "Do it in one task please", "createdAt": "2099-01-01T00:00:00.000Z"}
    linear.sync_spec(conn, lin, spec_row(conn), issue(comments=[c]))
    sp = spec_row(conn)
    assert sp["status"] == "new" and "Do it in one task please" in sp["body"]
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert ("state", "u1", "Canceled") in lin.calls
    # the consumed comment is not reused on the next pass
    conn.execute("UPDATE specs SET status='needs_answers', linear_status='needs_answers'")
    linear.sync_spec(conn, lin, spec_row(conn), issue(comments=[c]))
    assert spec_row(conn)["status"] == "needs_answers"


def test_questions_posted_once_and_answer_replans(tmp_path):
    conn, lin, s = setup(tmp_path)
    conn.execute("UPDATE specs SET status='needs_answers', questions=? WHERE id=?",
                 (json.dumps(["Add hypothesis?"]), s["id"]))
    linear.sync_spec(conn, lin, spec_row(conn), issue())
    linear.sync_spec(conn, lin, spec_row(conn), issue())
    assert sum("Add hypothesis?" in str(c) for c in lin.calls) == 1
    edited = issue(desc="## Goal\nX, without hypothesis\n\n## Risk class\nlow\n")
    linear.sync_spec(conn, lin, spec_row(conn), edited)
    assert spec_row(conn)["status"] == "new"


def test_task_states_mirror_and_escalation_retry(tmp_path):
    conn, lin, s = setup(tmp_path)
    tid = add_task(conn, s["id"], state="pr_open")
    conn.execute("UPDATE tasks SET linear_uuid='c1', linear_state='In Progress', "
                 "pr_url='https://g/pr/4', pr_number=4 WHERE id=?", (tid,))
    linear.sync_tasks(conn, lin, {"c1": "In Progress"})
    assert ("state", "c1", "In Review") in lin.calls and ("attach", "c1", "https://g/pr/4") \
        in lin.calls
    conn.execute("UPDATE tasks SET state='needs_human', feedback='gate failed' WHERE id=?",
                 (tid,))
    linear.sync_tasks(conn, lin, {"c1": "In Review"})
    assert ("state", "c1", "Needs Human") in lin.calls
    linear.sync_tasks(conn, lin, {"c1": "Ready"})                  # human pulled it back
    t = conn.execute("SELECT * FROM tasks").fetchone()
    assert t["state"] == "queued" and "use the closed form" in t["feedback"]
