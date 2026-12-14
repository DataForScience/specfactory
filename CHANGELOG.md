# Changelog

## 0.1.0 (unreleased)

First public release.

- Orchestrator: spec intake (Markdown folder or Linear), planner grounded in the repo
  source, human plan approval, dispatcher with dispatch window, daily cap and concurrency
  limit, restart recovery, single-instance lock.
- Coding agent ([pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)) in an
  offline Docker sandbox with step and time caps and JSONL traces.
- Six gates: diff budget and protected paths, offline build, lint (new problems only),
  public tests, hidden scenarios (category-only feedback), model review.
- Pull requests via `gh` or a GitHub App (with a `specfactory gates` check run); PR
  comments from repo writers trigger follow-up attempts.
- Linear integration: plans as sub-issues, approval by moving to Ready, state mirroring,
  escalation to Needs Human, daily digest.
- Model backends: any OpenAI-compatible server (Ollama, vLLM, llama.cpp, LM Studio) and
  OpenRouter, mixable per role, behind a Caddy role proxy that holds the API keys.
- Setup commands: `init`, `line add`, `scenarios init`, `serving up`, `sandbox build`,
  `doctor`, `systemd install`, `github-app create`, `linear setup`, `bench`, `try`,
  `eval mutants`.
