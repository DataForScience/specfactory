"""Daily digest: merges, blocked tasks, pass rates, tokens — the plan's 8 metrics."""
from __future__ import annotations

from specfactory import db
from specfactory.config import Config


def metrics(conn, since: str) -> dict:
    q = lambda sql, *p: conn.execute(sql, p).fetchone()[0]
    tasks_tried = q("SELECT COUNT(DISTINCT task_id) FROM attempts WHERE started_at>=?", since)
    first_pass = q("SELECT COUNT(*) FROM attempts WHERE n=1 AND result='pass' AND "
                   "started_at>=?", since)
    within3 = q("SELECT COUNT(DISTINCT task_id) FROM attempts WHERE result='pass' AND n<=3 "
                "AND started_at>=?", since)
    escalated = q("SELECT COUNT(DISTINCT t.id) FROM tasks t JOIN attempts a ON a.task_id=t.id"
                  " WHERE t.state='needs_human' AND a.started_at>=?", since)
    merged = q("SELECT COUNT(*) FROM tasks WHERE state='merged' AND updated_at>=?", since)
    out_tok = q("SELECT COALESCE(SUM(output_tokens),0) FROM model_calls WHERE at>=?", since)
    minutes = q("SELECT COALESCE(AVG(minutes),0) FROM attempts WHERE started_at>=?", since)
    gap = q("SELECT COUNT(DISTINCT g1.attempt_id) FROM gate_results g1 JOIN gate_results g2 ON "
            "g1.attempt_id=g2.attempt_id JOIN attempts a ON a.id=g1.attempt_id WHERE "
            "g1.gate='public_tests' AND g1.result='pass' AND g2.gate='scenarios' AND "
            "g2.result='fail' AND a.started_at>=?", since)
    pct = lambda a, b: f"{100 * a / b:.0f}%" if b else "n/a"
    return {
        "tasks attempted": tasks_tried,
        "first-attempt pass rate": pct(first_pass, tasks_tried),
        "pass rate within 3 attempts": pct(within3, tasks_tried),
        "escalation rate": pct(escalated, tasks_tried),
        "merged": merged,
        "output tokens per merged PR": (out_tok // merged) if merged else f"{out_tok} total",
        "avg minutes per attempt": round(minutes, 1),
        "public-pass / hidden-fail attempts": gap,
    }


def digest(cfg: Config, hours: int = 24) -> str:
    conn = db.connect(cfg.db_path)
    since = conn.execute(f"SELECT datetime('now','-{int(hours)} hours')").fetchone()[0]
    m = metrics(conn, since)
    lines = [f"# Factory digest (last {hours}h)", ""]
    lines += [f"- {k}: {v}" for k, v in m.items()]
    opened = conn.execute("SELECT id, title, pr_url FROM tasks WHERE state='pr_open'").fetchall()
    if opened:
        lines += ["", "## Awaiting your review"] + [f"- t{t['id']} {t['title']} {t['pr_url']}"
                                                   for t in opened]
    blocked = conn.execute("SELECT id, title, feedback FROM tasks WHERE state='needs_human'"
                           ).fetchall()
    if blocked:
        lines += ["", "## Needs human"] + [
            f"- t{t['id']} {t['title']}: {(t['feedback'] or '').splitlines()[0][:120]}"
            for t in blocked]
    return "\n".join(lines)
