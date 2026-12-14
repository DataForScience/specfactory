"""Push a task branch from the HOST (sandboxes hold no credentials) and open / update its PR.
Idempotent: re-running after a crash finds the existing PR instead of opening a duplicate."""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path

from specfactory import github_app
from specfactory.gates import GateResult

BRANCH_PREFIX = "specfactory/"


def _run(cmd: list[str], cwd: Path | None = None, repo: str | None = None) -> str:
    """gh/git as the factory's GitHub App when `repo` is given and the app is configured,
    otherwise as the operator's own gh login."""
    env = github_app.env(repo) if repo else None
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True,
                          env=env).stdout


def branch_name(task_id: int, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]
    return f"{BRANCH_PREFIX}t{task_id}-{slug}"


def repo_slug(repo_url: str) -> str:
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", repo_url)
    if not m:
        raise ValueError(repo_url)
    return m.group(1)


def find_pr(repo: str, branch: str) -> dict | None:
    out = _run(["gh", "pr", "list", "-R", repo, "--head", branch, "--state", "all",
                "--json", "number,url,state"], repo=repo)
    prs = json.loads(out)
    return prs[0] if prs else None


def pr_body(task: sqlite3.Row, spec: sqlite3.Row, gates: list[GateResult], verdict: dict,
            attempt: sqlite3.Row) -> str:
    def first(msg: str) -> str:
        return msg.splitlines()[0][:80] if msg else ""
    rows = "\n".join(f"| {g.gate} | {'✅' if g.passed else '❌'} | {first(g.message)} |" for g in gates)
    scen = next((g.message for g in gates if g.gate == "scenarios"), "n/a")
    ref = f"[{spec['issue_id']}]({spec['url']})" if spec["url"] else spec["issue_id"]
    return f"""**Spec:** {ref} — {spec['title']}
**Task:** t{task['id']} — {task['title']}

### Change note
{verdict.get('summary', '').strip()[:600]}

### Gates
| Gate | Result | Detail |
| --- | --- | --- |
{rows}

**Hidden scenarios:** {scen}
**Review model:** {verdict['verdict']}

### Run
attempt {attempt['n']} · {attempt['steps']} steps · {attempt['output_tokens']} output tokens \
· {attempt['minutes']} min · model {attempt['model']}

---
Opened by [specfactory](https://github.com/DataForScience/specfactory). \
Comment on this PR to request a follow-up attempt.
"""


def publish(conn: sqlite3.Connection, task_id: int, repo_url: str, base_branch: str,
            ws: Path, body: str, draft: bool = False,
            check: tuple[list[GateResult], dict] | None = None) -> tuple[int, str]:
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    branch = task["branch"] or branch_name(task_id, task["title"])
    conn.execute("UPDATE tasks SET branch=? WHERE id=?", (branch, task_id))
    repo = repo_slug(repo_url)
    _run(["git", "push", "--force", repo_url, f"HEAD:refs/heads/{branch}"], cwd=ws, repo=repo)
    pr = find_pr(repo, branch)
    if pr is None or pr["state"] != "OPEN":
        title = f"[specfactory] {task['title']}"
        cmd = ["gh", "pr", "create", "-R", repo, "--head", branch, "--base", base_branch,
               "--title", title, "--body", body]
        if draft:
            cmd.append("--draft")
        url = _run(cmd, repo=repo).strip().splitlines()[-1]
        pr = find_pr(repo, branch) or {"number": int(url.rsplit("/", 1)[-1]), "url": url}
    else:
        _run(["gh", "pr", "edit", str(pr["number"]), "-R", repo, "--body", body], repo=repo)
        comment(repo, pr["number"], "Pushed a follow-up attempt; description updated with "
                "the new gate results.")
    conn.execute("UPDATE tasks SET pr_number=?, pr_url=? WHERE id=?",
                 (pr["number"], pr["url"], task_id))
    if check is not None:
        try:
            check_run(repo, ws, *check)
        except subprocess.CalledProcessError as e:   # a missing check must not block the PR
            import logging
            logging.getLogger("specfactory").warning("check run failed: %s", e.stderr[:300])
    return pr["number"], pr["url"]


FACTORY_TAG = "[specfactory]"


_WRITERS: dict[tuple[str, str], bool] = {}


def can_write(repo: str, login: str) -> bool:
    """Only collaborators with write access count as reviewers. Bots and integrations
    (e.g. Linear's `linear-code` linkback comment) are not collaborators."""
    key = (repo, login)
    if key not in _WRITERS:
        if login.endswith("[bot]"):
            _WRITERS[key] = False
            return False
        r = subprocess.run(["gh", "api", f"repos/{repo}/collaborators/{login}/permission",
                            "--jq", ".permission"], capture_output=True, text=True,
                           check=False, env=github_app.env(repo))
        _WRITERS[key] = r.returncode == 0 and r.stdout.strip() in ("admin", "maintain",
                                                                   "write")
    return _WRITERS[key]


def human_feedback(repo: str, number: int, since_iso: str) -> list[str]:
    """PR comments and reviews posted after `since_iso` by people with write access,
    excluding the factory's own [specfactory]-tagged comments."""
    d = json.loads(_run(["gh", "pr", "view", str(number), "-R", repo,
                         "--json", "comments,reviews"], repo=repo))
    items = [(c["createdAt"], c) for c in d.get("comments", [])]
    items += [(r.get("submittedAt") or "", r) for r in d.get("reviews", [])
              if r["state"] in ("CHANGES_REQUESTED", "COMMENTED")]
    out = []
    for at, c in sorted(items, key=lambda x: x[0]):
        body = (c.get("body") or "").strip()
        login = (c.get("author") or {}).get("login", "")
        if at > since_iso and body and not body.startswith(FACTORY_TAG) \
                and login and can_write(repo, login):
            out.append(body)
    return out


def comment(repo: str, number: int, body: str) -> None:
    _run(["gh", "pr", "comment", str(number), "-R", repo, "--body", f"{FACTORY_TAG} {body}"],
         repo=repo)


def check_run(repo: str, ws: Path, gates: list[GateResult], verdict: dict) -> None:
    """Post the gate table as a `specfactory gates` check on the pushed commit (apps only)."""
    if not github_app.configured():
        return
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True,
                         check=True).stdout.strip()
    ok = all(g.passed for g in gates) and verdict.get("verdict") == "approve"
    rows = "\n".join(f"| {g.gate} | {'pass' if g.passed else 'FAIL'} | "
                     f"{(g.message or '').splitlines()[0][:100] if g.message else ''} |"
                     for g in gates)
    payload = {"name": "specfactory gates", "head_sha": sha, "status": "completed",
               "conclusion": "success" if ok else "failure",
               "output": {"title": f"{sum(g.passed for g in gates)}/{len(gates)} gates, "
                                   f"review: {verdict.get('verdict')}",
                          "summary": "| Gate | Result | Detail |\n| --- | --- | --- |\n"
                                     + rows + f"\n\nReview: {verdict.get('summary', '')[:500]}"}}
    subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/check-runs", "--input", "-"],
                   input=json.dumps(payload), capture_output=True, text=True, check=True,
                   env=github_app.env(repo))
