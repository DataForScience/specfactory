"""Linear interface (outbound GraphQL only, no webhooks, no open port).

  issue labeled `factory`      -> spec record (intake)
  planner questions            -> comment on the issue; a human reply triggers a re-plan
  plan                         -> one sub-issue per task + a plan comment; parent -> Backlog
  human moves parent to Ready  -> tasks queued (plan approval)
  human comments before Ready  -> re-plan with the comment as clarification
  task state                   -> sub-issue state (Ready / In Progress / In Review / Needs Human / Done)
  escalation                   -> sub-issue in Needs Human + comment with the reason and trace
  human moves it back to Ready -> retry, with any new sub-issue comments as feedback
  digest                       -> comment on the pinned "Factory Log" issue

Every comment the factory writes starts with [specfactory], so the poller never mistakes its own
comments for human input (the API key may belong to the same user who writes specs)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3

import httpx

from specfactory import db
from specfactory.config import Config, cache_dir, secrets_dir

log = logging.getLogger("specfactory.linear")
API = "https://api.linear.app/graphql"
TAG = "[specfactory]"
KEY_FILE = secrets_dir() / "linear.env"

# Workflow states the factory relies on (name -> Linear state type).
STATES = {"Backlog": "backlog", "Ready": "unstarted", "In Progress": "started",
          "In Review": "started", "Needs Human": "started", "Done": "completed",
          "Canceled": "canceled"}
STATE_COLORS = {"Ready": "#4ea7fc", "Needs Human": "#eb5757"}
TASK_STATE = {"planned": "Backlog", "queued": "Ready", "running": "In Progress",
              "gated": "In Progress", "reviewed": "In Progress", "pr_open": "In Review",
              "merged": "Done", "needs_human": "Needs Human", "superseded": "Canceled"}

POLL = """
query($team: String!, $label: String!) {
  issues(first: 25, filter: {team: {key: {eq: $team}}, labels: {name: {eqIgnoreCase: $label}},
         parent: {null: true}, state: {type: {nin: ["completed", "canceled"]}}}) {
    nodes {
      id identifier title description url state { name } labels { nodes { name } }
      comments(first: 50) { nodes { body createdAt } }
      children(first: 25) { nodes { id state { name } } }
    }
  }
}"""


class LinearError(Exception):
    pass


TOKEN_CACHE = cache_dir() / "linear-token.json"
TOKEN_URL = "https://api.linear.app/oauth/token"


def _creds() -> dict[str, str]:
    out = {}
    if KEY_FILE.exists():
        for ln in KEY_FILE.read_text().splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                out[k.strip()] = v.strip()
    for k in ("LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET", "LINEAR_API_KEY"):
        if os.environ.get(k):
            out[k] = os.environ[k]
    return out


def _app_token(client_id: str, secret: str, force: bool = False) -> str:
    """OAuth client-credentials token: the factory acts as its own Linear app user.
    Cached (mode 600) and refreshed a day before it expires."""
    if not force and TOKEN_CACHE.exists():
        c = json.loads(TOKEN_CACHE.read_text())
        if c.get("client_id") == client_id and c["expires_at"] > dt.datetime.now(dt.UTC) \
                .timestamp() + 86400:
            return c["access_token"]
    r = httpx.post(TOKEN_URL, timeout=30, data={
        "grant_type": "client_credentials", "client_id": client_id,
        "client_secret": secret, "scope": "read,write"})
    if r.status_code != 200:
        raise LinearError(f"token request failed: {r.status_code} {r.text[:300]}")
    d = r.json()
    TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_CACHE.touch(mode=0o600)
    TOKEN_CACHE.write_text(json.dumps({
        "client_id": client_id, "access_token": d["access_token"],
        "expires_at": dt.datetime.now(dt.UTC).timestamp() + int(d.get("expires_in", 2592000))}))
    return d["access_token"]


def api_key(force_refresh: bool = False) -> str:
    """Authorization header value: the app's bearer token if client credentials are set,
    else a personal API key."""
    c = _creds()
    if c.get("LINEAR_CLIENT_ID") and c.get("LINEAR_CLIENT_SECRET"):
        return "Bearer " + _app_token(c["LINEAR_CLIENT_ID"], c["LINEAR_CLIENT_SECRET"],
                                      force_refresh)
    if c.get("LINEAR_API_KEY"):
        return c["LINEAR_API_KEY"]
    raise LinearError(f"no Linear credentials in the environment or {KEY_FILE}")


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def human_comments(nodes: list[dict], since: str | None) -> list[dict]:
    """Comments not written by the factory, newer than `since`, oldest first."""
    out = [c for c in nodes if not c["body"].lstrip().startswith(TAG)
           and (since is None or c["createdAt"] > since)]
    return sorted(out, key=lambda c: c["createdAt"])


def line_for(labels: list[str], lines: list[str]) -> str | None:
    named = [ln for ln in lines if ln.lower() in {x.lower() for x in labels}]
    if named:
        return named[0]
    return lines[0] if len(lines) == 1 else None


class Linear:
    def __init__(self, team: str, label: str, log_title: str, key: str | None = None):
        self.team_key, self.label, self.log_title = team, label, log_title
        self.key = key or api_key()
        self.team_id = ""
        self.state_ids: dict[str, str] = {}
        self.log_issue_id = ""

    # -- transport --------------------------------------------------------------------
    def gql(self, query: str, **variables) -> dict:
        r = httpx.post(API, json={"query": query, "variables": variables}, timeout=30,
                       headers={"Authorization": self.key, "Content-Type": "application/json"})
        if r.status_code == 401 and self.key.startswith("Bearer "):
            self.key = api_key(force_refresh=True)      # revoked/expired early: refetch once
            r = httpx.post(API, json={"query": query, "variables": variables}, timeout=30,
                           headers={"Authorization": self.key,
                                    "Content-Type": "application/json"})
        d = r.json() if r.headers.get("content-type", "").startswith("application/json") \
            else {}
        if r.status_code != 200 or d.get("errors"):
            raise LinearError(f"{r.status_code}: {json.dumps(d.get('errors', r.text))[:400]}")
        return d["data"]

    # -- one-time setup (idempotent) --------------------------------------------------
    def setup(self, line_names: list[str] = ()) -> None:
        d = self.gql("""query($k: String!) { teams(filter: {key: {eq: $k}}) { nodes { id
                        states { nodes { id name } } } }
                        issueLabels(first: 250) { nodes { id name team { id } } } }""",
                     k=self.team_key)
        if not d["teams"]["nodes"]:
            raise LinearError(f"team {self.team_key} not found")
        team = d["teams"]["nodes"][0]
        self.team_id = team["id"]
        self.state_ids = {s["name"]: s["id"] for s in team["states"]["nodes"]}
        for name, typ in STATES.items():
            if name not in self.state_ids:
                c = self.gql("""mutation($i: WorkflowStateCreateInput!) {
                    workflowStateCreate(input: $i) { workflowState { id } } }""",
                             i={"teamId": self.team_id, "name": name, "type": typ,
                                "color": STATE_COLORS.get(name, "#95a2b3")})
                self.state_ids[name] = c["workflowStateCreate"]["workflowState"]["id"]
                log.info("linear: created workflow state %s", name)
        have = {lb["name"].lower() for lb in d["issueLabels"]["nodes"]
                if lb["team"] is None or lb["team"]["id"] == self.team_id}
        for name in [self.label, *line_names]:
            if name.lower() not in have:
                self.gql("""mutation($i: IssueLabelCreateInput!) {
                    issueLabelCreate(input: $i) { success } }""",
                         i={"teamId": self.team_id, "name": name,
                            "color": "#f2994a" if name == self.label else "#bb87fc"})
                log.info("linear: created label %s", name)
        logs = self.gql("""query($t: String!, $k: String!) { issues(first: 1, filter: {
                           title: {eq: $t}, team: {key: {eq: $k}}}) { nodes { id } } }""",
                        t=self.log_title, k=self.team_key)["issues"]["nodes"]
        if logs:
            self.log_issue_id = logs[0]["id"]
        else:
            self.log_issue_id = self.create_issue(
                self.log_title, "The factory posts its daily digest here as a comment. "
                "Pin this issue; do not label it `factory`.", state="In Progress")["id"]

    # -- primitives ---------------------------------------------------------------------
    def poll(self) -> list[dict]:
        return self.gql(POLL, team=self.team_key, label=self.label)["issues"]["nodes"]

    def create_issue(self, title: str, description: str, parent_id: str | None = None,
                     state: str | None = None) -> dict:
        i = {"teamId": self.team_id, "title": title, "description": description}
        if parent_id:
            i["parentId"] = parent_id
        if state:
            i["stateId"] = self.state_ids[state]
        return self.gql("""mutation($i: IssueCreateInput!) { issueCreate(input: $i) {
                           issue { id identifier url } } }""", i=i)["issueCreate"]["issue"]

    def set_state(self, issue_id: str, state: str) -> None:
        self.gql("""mutation($id: String!, $s: String!) { issueUpdate(id: $id,
                    input: {stateId: $s}) { success } }""", id=issue_id,
                 s=self.state_ids[state])

    def comment(self, issue_id: str, body: str) -> None:
        self.gql("""mutation($i: CommentCreateInput!) { commentCreate(input: $i) {
                    success } }""", i={"issueId": issue_id, "body": f"{TAG} {body}"})

    def attach_url(self, issue_id: str, url: str, title: str) -> None:
        try:
            self._attach(issue_id, url, title)
        except LinearError as e:
            if "already been linked" not in str(e):   # Linear's GitHub app beat us to it
                raise

    def _attach(self, issue_id: str, url: str, title: str) -> None:
        self.gql("""mutation($id: String!, $u: String!, $t: String) {
                    attachmentLinkURL(issueId: $id, url: $u, title: $t) { success } }""",
                 id=issue_id, u=url, t=title)

    def comments(self, issue_id: str) -> list[dict]:
        return self.gql("""query($id: String!) { issue(id: $id) { comments(first: 50) {
                           nodes { body createdAt } } } }""",
                        id=issue_id)["issue"]["comments"]["nodes"]


# ---- the sync pass -------------------------------------------------------------------------

def sync(cfg: Config, conn: sqlite3.Connection, lin: Linear) -> None:
    issues = {i["id"]: i for i in lin.poll()}
    for issue in issues.values():
        intake(cfg, conn, lin, issue)
    for spec in conn.execute("SELECT * FROM specs WHERE linear_uuid IS NOT NULL AND "
                             "COALESCE(linear_status,'') != 'done'").fetchall():
        issue = issues.get(spec["linear_uuid"])
        try:
            sync_spec(conn, lin, spec, issue)
        except LinearError as e:
            log.warning("linear: %s: %s", spec["issue_id"], e)
    children = {c["id"]: c["state"]["name"] for i in issues.values()
                for c in i["children"]["nodes"]}
    sync_tasks(conn, lin, children)


def intake(cfg: Config, conn: sqlite3.Connection, lin: Linear, issue: dict) -> None:
    if conn.execute("SELECT 1 FROM specs WHERE linear_uuid=?", (issue["id"],)).fetchone():
        return
    from specfactory.dispatcher import parse_spec
    labels = [lb["name"] for lb in issue["labels"]["nodes"]]
    line = line_for(labels, list(cfg.lines))
    if line is None:
        lin.comment(issue["id"], "Which product line is this for? Add one of these labels: "
                    + ", ".join(f"`{n}`" for n in cfg.lines) + ".")
        return
    body = issue["description"] or ""
    _, risk = parse_spec(body)
    conn.execute("INSERT INTO specs (issue_id, line, risk_class, title, body, url, "
                 "linear_uuid, linear_seen_at, linear_status) VALUES (?,?,?,?,?,?,?,?,?)",
                 (issue["identifier"], line, risk, issue["title"][:120], body, issue["url"],
                  issue["id"], now_iso(), "new"))
    lin.comment(issue["id"], f"Picked up for line `{line}` (risk: {risk}). Planning now.")
    log.info("linear intake: %s (%s, %s)", issue["identifier"], line, risk)


def sync_spec(conn: sqlite3.Connection, lin: Linear, spec: sqlite3.Row,
              issue: dict | None) -> None:
    st, mirrored = spec["status"], spec["linear_status"]
    uuid = spec["linear_uuid"]
    if issue is None:
        # Label removed, or the human closed/canceled it. Stop mirroring unapproved work.
        if st in ("awaiting_approval", "needs_answers"):
            _drop_plan(conn, lin, spec)
            conn.execute("UPDATE specs SET status='failed', linear_status='done' WHERE id=?",
                         (spec["id"],))
        return
    new = human_comments(issue["comments"]["nodes"], spec["linear_seen_at"])
    edited = issue["description"] is not None and \
        not spec["body"].startswith(issue["description"])

    if st == "needs_answers":
        if mirrored != "needs_answers":
            qs = "\n".join(f"{n}. {q}" for n, q in enumerate(json.loads(spec["questions"]), 1))
            lin.comment(uuid, "The planner needs answers before it can split this spec:\n\n"
                        f"{qs}\n\nReply in a comment (or edit the description) and I'll "
                        "re-plan.")
            _mirrored(conn, spec, "needs_answers")
        elif new or edited:
            _replan(conn, lin, spec, issue, new)
    elif st == "awaiting_approval":
        if mirrored != "awaiting_approval":
            _post_plan(conn, lin, spec)
        elif issue["state"]["name"] == "Ready":
            n = db.approve_spec(conn, spec["id"])
            lin.comment(uuid, f"Approved: {n} task(s) queued for the next night window.")
            _mirrored(conn, spec, "approved:Ready")
            log.info("linear: %s approved (%d tasks)", spec["issue_id"], n)
        elif new or edited:
            _replan(conn, lin, spec, issue, new)
    elif st in ("approved", "done"):
        states = [r[0] for r in conn.execute("SELECT state FROM tasks WHERE spec_id=? AND "
                                             "state!='superseded'", (spec["id"],))]
        if st == "done" or (states and all(s == "merged" for s in states)):
            target = "Done"
        elif states and all(s in ("pr_open", "merged") for s in states):
            target = "In Review"
        elif any(s != "queued" for s in states):
            target = "In Progress"
        else:
            target = "Ready"
        if mirrored != f"approved:{target}":
            lin.set_state(uuid, target)
            if target == "Done":
                lin.comment(uuid, "All tasks merged.")
            _mirrored(conn, spec, "done" if target == "Done" else f"approved:{target}")


def sync_tasks(conn: sqlite3.Connection, lin: Linear, children: dict[str, str]) -> None:
    for t in conn.execute("SELECT t.*, s.linear_uuid AS parent FROM tasks t JOIN specs s ON "
                          "s.id=t.spec_id WHERE t.linear_uuid IS NULL AND s.linear_uuid IS NOT "
                          "NULL AND t.state NOT IN ('planned','superseded')").fetchall():
        files = ", ".join(f"`{f}`" for f in json.loads(t["files_in_play"]))
        deps = ", ".join(f"t{d}" for d in json.loads(t["depends_on"])) or "none"
        try:
            sub = lin.create_issue(f"t{t['id']}: {t['title']}",
                                   f"{t['instructions']}\n\n**Files in play:** {files}\n"
                                   f"**Depends on:** {deps}\n\n_Split from a failed task._",
                                   parent_id=t["parent"], state=TASK_STATE[t["state"]])
            conn.execute("UPDATE tasks SET issue_id=?, linear_uuid=?, linear_state=? WHERE "
                         "id=?", (sub["identifier"], sub["id"], TASK_STATE[t["state"]],
                                  t["id"]))
        except LinearError as e:
            log.warning("linear: sub-issue for t%d: %s", t["id"], e)
    for t in conn.execute("SELECT * FROM tasks WHERE linear_uuid IS NOT NULL").fetchall():
        target = TASK_STATE[t["state"]]
        actual = children.get(t["linear_uuid"])
        # Human pulled an escalated task back to Ready: retry it, with their comments.
        if t["state"] == "needs_human" and t["linear_state"] == "Needs Human" \
                and actual == "Ready":
            notes = human_comments(lin.comments(t["linear_uuid"]), t["updated_at"]
                                   .replace(" ", "T") + "Z")
            fb = t["feedback"] or ""
            if notes:
                fb = "Human guidance on the Linear issue:\n\n" + "\n\n".join(
                    c["body"] for c in notes) + (f"\n\nEarlier failure:\n{fb}" if fb else "")
            conn.execute("UPDATE tasks SET feedback=?, round_base=(SELECT COALESCE(MAX(n),0)"
                         " FROM attempts WHERE task_id=?) WHERE id=?", (fb, t["id"], t["id"]))
            db.transition(conn, t["id"], "queued")
            conn.execute("UPDATE tasks SET linear_state='Ready' WHERE id=?", (t["id"],))
            lin.comment(t["linear_uuid"], "Retrying" + (" with your comments." if notes
                                                        else "."))
            log.info("linear: t%d pulled back to Ready -> retry", t["id"])
            continue
        if target == t["linear_state"]:
            continue
        try:
            lin.set_state(t["linear_uuid"], target)
            if target == "In Review" and t["pr_url"]:
                lin.attach_url(t["linear_uuid"], t["pr_url"], f"PR #{t['pr_number']}")
            if target == "Needs Human":
                tries = conn.execute("SELECT COUNT(*), MAX(trace_path) FROM attempts WHERE "
                                     "task_id=?", (t["id"],)).fetchone()
                lin.comment(t["linear_uuid"], f"Parked after {tries[0]} attempt(s). Last "
                            f"failure:\n\n```\n{(t['feedback'] or '')[:1500]}\n```\n\nTrace: "
                            f"`{tries[1]}`\n\nFix the spec, comment guidance and move this "
                            "back to **Ready** to retry, or take it over.")
            conn.execute("UPDATE tasks SET linear_state=? WHERE id=?", (target, t["id"]))
        except LinearError as e:
            log.warning("linear: t%d: %s", t["id"], e)


# ---- helpers ---------------------------------------------------------------------------------

def _mirrored(conn: sqlite3.Connection, spec: sqlite3.Row, status: str) -> None:
    conn.execute("UPDATE specs SET linear_status=? WHERE id=?", (status, spec["id"]))


def _post_plan(conn: sqlite3.Connection, lin: Linear, spec: sqlite3.Row) -> None:
    tasks = conn.execute("SELECT * FROM tasks WHERE spec_id=? ORDER BY id",
                         (spec["id"],)).fetchall()
    ids = {}
    for t in tasks:
        if t["linear_uuid"]:
            ids[t["id"]] = t["issue_id"]
            continue
        files = ", ".join(f"`{f}`" for f in json.loads(t["files_in_play"]))
        deps = ", ".join(f"t{d}" for d in json.loads(t["depends_on"])) or "none"
        sub = lin.create_issue(f"t{t['id']}: {t['title']}",
                               f"{t['instructions']}\n\n**Files in play:** {files}\n"
                               f"**Depends on:** {deps}\n\n_Planned by the factory._",
                               parent_id=spec["linear_uuid"], state="Backlog")
        conn.execute("UPDATE tasks SET issue_id=?, linear_uuid=?, linear_state='Backlog' "
                     "WHERE id=?", (sub["identifier"], sub["id"], t["id"]))
        ids[t["id"]] = sub["identifier"]
    lines = [f"- {ids[t['id']]} t{t['id']}: {t['title']}"
             + (f" (after {', '.join(f't{d}' for d in json.loads(t['depends_on']))})"
                if json.loads(t["depends_on"]) else "") for t in tasks]
    lin.set_state(spec["linear_uuid"], "Backlog")
    lin.comment(spec["linear_uuid"], f"Plan: {len(tasks)} task(s)\n\n" + "\n".join(lines)
                + "\n\nMove this issue to **Ready** to approve, or comment to re-plan.")
    _mirrored(conn, spec, "awaiting_approval")
    log.info("linear: posted plan for %s (%d tasks)", spec["issue_id"], len(tasks))


def _drop_plan(conn: sqlite3.Connection, lin: Linear, spec: sqlite3.Row) -> int:
    planned = conn.execute("SELECT id, linear_uuid FROM tasks WHERE spec_id=? AND "
                           "state='planned'", (spec["id"],)).fetchall()
    for t in planned:
        if t["linear_uuid"]:
            try:
                lin.set_state(t["linear_uuid"], "Canceled")
            except LinearError as e:
                log.warning("linear: cancel t%d: %s", t["id"], e)
    conn.execute("DELETE FROM tasks WHERE spec_id=? AND state='planned'", (spec["id"],))
    return len(planned)


def _replan(conn: sqlite3.Connection, lin: Linear, spec: sqlite3.Row, issue: dict,
            notes: list[dict]) -> None:
    dropped = _drop_plan(conn, lin, spec)
    body = issue["description"] or ""
    old = spec["body"]
    marker = "\n\n## Clarifications from the issue thread\n"
    prior = old.split(marker, 1)[1] if marker in old else ""
    added = "\n".join(f"- {c['body'].strip()}" for c in notes)
    clar = "\n".join(x for x in (prior.strip(), added) if x)
    if clar:
        body += marker + clar
    seen = notes[-1]["createdAt"] if notes else spec["linear_seen_at"]
    conn.execute("UPDATE specs SET body=?, status='new', questions='[]', linear_seen_at=?, "
                 "linear_status='replanning' WHERE id=?", (body, seen, spec["id"]))
    lin.comment(spec["linear_uuid"], "Re-planning with your input"
                + (f" (canceled {dropped} planned sub-issue(s))." if dropped else "."))
    log.info("linear: re-plan %s", spec["issue_id"])


def client(cfg: Config) -> Linear | None:
    c = cfg.linear
    if not c.get("enabled"):
        return None
    lin = Linear(c["team"], c.get("label", "factory"), c.get("log_issue_title", "Factory Log"))
    lin.setup(list(cfg.lines))
    return lin
