import pytest

from specfactory import db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    c.execute("INSERT INTO specs (issue_id, line, risk_class, body) VALUES ('LIN-1','mylib','low','x')")
    c.execute("INSERT INTO tasks (spec_id, title, files_in_play) VALUES (1, 't', '[]')")
    return c


def test_happy_path(conn):
    for s in ["running", "gated", "reviewed", "pr_open", "merged"]:
        db.transition(conn, 1, s)
    assert conn.execute("SELECT state FROM tasks").fetchone()[0] == "merged"


def test_illegal_transition(conn):
    with pytest.raises(db.InvalidTransition):
        db.transition(conn, 1, "merged")
    assert conn.execute("SELECT state FROM tasks").fetchone()[0] == "queued"


def test_pause_flag(conn):
    assert not db.is_paused(conn)
    db.set_paused(conn, True)
    assert db.is_paused(conn)
