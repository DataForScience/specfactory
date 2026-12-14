# Rules for coding agents in this repository

You are working alone, in a sandbox, with NO internet access. Everything you need is
already installed. You cannot add dependencies.

## How to work
- Read the task, then read the files it names before changing anything.
- Make the smallest change that fully satisfies the task. Stay inside the files in play.
- Add or update tests for every behavior you change, next to the existing tests.
- Run the tests (`uv run pytest -q`) and fix failures before finishing.
- Commit your work with a clear message when you are done (`git add -A && git commit`).
  Uncommitted work is discarded.

## Never
- Edit protected paths (CI config, dependency manifests and lockfiles).
- Weaken, skip or delete existing tests to make them pass.
- Use global random state; take a seed or a random generator as an argument.

## Project notes
<!-- Add what an engineer new to this repo needs: layout, conventions, gotchas. -->
