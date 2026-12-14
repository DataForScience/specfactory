# Integrations

Both are optional. Without them, specs come from `specs/<line>/*.md` and PRs are opened
with your own `gh` login.

## GitHub App

With an app, the factory pushes, opens PRs, comments and posts a `specfactory gates` check
as its own bot. You can then formally approve its PRs (GitHub does not let you approve
your own), and with branch protection (GitHub Team or a public repo) you can make the
check required.

```sh
specfactory github-app create --org <org>
```

This serves a one-page form on `localhost:8765` that uses GitHub's
[manifest flow](https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest).
On a headless machine, tunnel it first: `ssh -L 8765:localhost:8765 <factory-host>`, then
open http://localhost:8765 on your laptop.

1. Click **Create app on GitHub** and confirm. Permissions: contents, pull requests,
   issues and checks (write); metadata (read). No webhooks.
2. GitHub redirects back; the factory exchanges the one-time code for the app's private
   key and writes it to `~/.config/specfactory/github-app.pem` (mode 600). The key never
   passes through the browser.
3. Click **Install** and choose **Only select repositories**: your lines' repos.

Tokens are 1-hour installation tokens, passed to git through `GIT_CONFIG_*` environment
variables, so they never appear in command lines, remotes or logs. Delete the two
`github-app.*` files to fall back to your `gh` login.

Only comments from accounts with **write access** to the repo count as review feedback,
so bots (including Linear's link-back comments) never trigger follow-up attempts.

## Linear

Linear becomes the spec queue and status board. Recommended: an OAuth app with client
credentials, so the factory acts as its own app user (you get notified of its comments).

1. Linear → **Settings → API → OAuth applications → New**. Name it, enable **Client
   credentials**, save.
2. Put the credentials in `~/.config/specfactory/linear.env` (chmod 600):

   ```sh
   LINEAR_CLIENT_ID=...
   LINEAR_CLIENT_SECRET=...
   ```

   (A personal API key also works: `LINEAR_API_KEY=lin_api_...`, but the factory then
   posts as you.)
3. In `specfactory.toml`:

   ```toml
   [linear]
   enabled = true
   team = "ENG"            # team key
   label = "factory"
   log_issue_title = "Factory Log"
   ```

4. `specfactory linear setup`: creates the **Ready** and **Needs Human** workflow states,
   the `factory` label and one label per line, and the **Factory Log** issue (pin it; the
   daily digest is posted there).

Workflow:

| You | The factory |
| --- | --- |
| Issue from the spec template, labels `factory` (+ the line's label with several lines) | comments "Picked up", plans |
| Reply to planner questions, or edit the description | re-plans |
| Read the plan comment and sub-issues; move the parent to **Ready** | queues the tasks |
| | sub-issues move Ready → In Progress → In Review (PR attached) → Done |
| Sub-issue in **Needs Human**: comment guidance, move it to **Ready** | retries with your comment |

Every factory comment starts with `[specfactory]`, so it never mistakes its own comments
for yours.
