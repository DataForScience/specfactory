"""Schema-checked chat calls to a role URL on the proxy. Every call is logged to model_calls.

Works with any OpenAI-compatible backend. Reasoning effort is sent the way the backend
expects it (`reasoning_effort` for Ollama/vLLM/OpenAI, `reasoning.effort` for OpenRouter).
"""
from __future__ import annotations

import json
import sqlite3
import time

import httpx

from specfactory.config import Config


class LLMError(Exception):
    pass


def request_body(cfg: Config, role: str, system: str, user: str, schema: dict,
                 max_tokens: int, effort: str | None = None) -> dict:
    r = cfg.roles[role]
    be = cfg.backend_for(role)
    effort = r.reasoning_effort if effort is None else effort
    body: dict = {
        "model": r.model, "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if effort and be.style == "openrouter":
        body["reasoning"] = {"effort": effort}
    elif effort and be.style == "reasoning_effort":
        body["reasoning_effort"] = effort
    if r.structured_output == "json_schema":
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": role, "strict": True,
                                                   "schema": schema}}
    elif r.structured_output == "json_object":
        body["response_format"] = {"type": "json_object"}
    if r.structured_output != "json_schema":
        body["messages"][0]["content"] += ("\n\nReply with ONLY a JSON object matching this "
                                           f"JSON Schema:\n{json.dumps(schema)}")
    return body


def _json(content: str) -> dict:
    content = content.strip()
    if content.startswith("```"):                     # tolerate fenced JSON
        content = content.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(content)


def chat_json(cfg: Config, role: str, system: str, user: str, schema: dict,
              conn: sqlite3.Connection | None = None, attempt_id: int | None = None,
              max_tokens: int | None = None, retries: int = 2) -> dict:
    max_tokens = max_tokens or cfg.roles[role].max_output_tokens
    body = request_body(cfg, role, system, user, schema, max_tokens)
    url = cfg.role_url(role, host=True)
    last_err = ""
    for _ in range(retries + 1):
        t0 = time.monotonic()
        resp = httpx.post(f"{url}/chat/completions", json=body, timeout=900)
        latency = int((time.monotonic() - t0) * 1000)
        if resp.status_code >= 400:
            last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(5)
                continue
            raise LLMError(f"{role}: {last_err}")
        d = resp.json()
        usage = d.get("usage") or {}
        if conn is not None:
            conn.execute("INSERT INTO model_calls (attempt_id, role, input_tokens, output_tokens,"
                         " latency_ms) VALUES (?,?,?,?,?)",
                         (attempt_id, role, usage.get("prompt_tokens"),
                          usage.get("completion_tokens"), latency))
        choice = d["choices"][0]
        content = choice["message"].get("content") or ""
        if choice.get("finish_reason") == "length":
            # Thinking ate the budget; the same request would do the same. Think less.
            body = request_body(cfg, role, system, user, schema, max_tokens, effort="low")
            last_err = f"hit max_tokens={max_tokens} (retrying with low effort)"
            continue
        try:
            return _json(content)
        except json.JSONDecodeError as e:
            last_err = f"{e}: {content[:200]}"
    raise LLMError(f"{role}: no valid JSON after {retries + 1} tries ({last_err})")
