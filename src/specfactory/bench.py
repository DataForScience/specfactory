"""Serving check: throughput at N parallel streams, and the malformed tool-call rate.

    specfactory bench throughput --streams 1 2 4
    specfactory bench toolcalls -n 200        # pass: < 2% malformed tool calls
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx

CODING_PROMPTS = [
    "Write a Python function that integrates an SIR model with RK4. Include a docstring.",
    "Refactor this into a dataclass with validation:\n\nclass P:\n  def __init__(s,a,b): s.a=a; s.b=b",
    "Write pytest tests for a function that returns the final epidemic size given R0.",
    "Explain and fix the bug: `for i in range(len(xs)): xs.remove(xs[i])`",
]

TOOLS = [{
    "type": "function",
    "function": {
        "name": "edit",
        "description": "Replace old text with new text in a file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": "string"},
                "new": {"type": "string"},
            },
            "required": ["path", "old", "new"],
        },
    },
}]



def mem_available_gib() -> float:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable"):
                return int(line.split()[1]) / 2**20
    return -1


async def one(client, url, model, prompt, max_tokens=512):
    r = await client.post(f"{url}/chat/completions", json={
        "model": model, "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    })
    r.raise_for_status()
    return r.json()["usage"]["completion_tokens"]


async def throughput(url: str, model: str, streams: list[int] = (1, 2, 4)):
    async with httpx.AsyncClient(timeout=600) as c:
        await one(c, url, model, "ping", 8)  # warmup
        for n in streams:
            t0 = time.perf_counter()
            toks = await asyncio.gather(*(one(c, url, model, CODING_PROMPTS[i % 4])
                                          for i in range(n)))
            dt = time.perf_counter() - t0
            print(json.dumps({"streams": n, "tok_s_total": round(sum(toks) / dt, 1),
                              "tok_s_per_stream": round(sum(toks) / dt / n, 1),
                              "mem_available_gib": round(mem_available_gib(), 1)}))


async def toolcalls(url: str, model: str, n: int):
    bad = 0
    async with httpx.AsyncClient(timeout=600) as c:
        sem = asyncio.Semaphore(4)

        async def call(i):
            nonlocal bad
            async with sem:
                r = await c.post(f"{url}/chat/completions", json={
                    "model": model, "max_tokens": 1024, "tools": TOOLS,
                    "tool_choice": "auto",
                    "messages": [{"role": "user", "content":
                        f"In src/model_{i}.py replace `beta = 0.{i % 9 + 1}` with "
                        f"`beta = 0.{(i + 3) % 9 + 1}`. Use the edit tool."}],
                })
                msg = r.json()["choices"][0]["message"]
                try:
                    tc = msg["tool_calls"][0]["function"]
                    args = json.loads(tc["arguments"])
                    ok = tc["name"] == "edit" and {"path", "old", "new"} <= args.keys()
                except (KeyError, IndexError, TypeError, json.JSONDecodeError):
                    ok = False
                bad += not ok

        await asyncio.gather(*(call(i) for i in range(n)))
    rate = bad / n
    print(json.dumps({"calls": n, "malformed": bad, "rate": round(rate, 4),
                      "pass": rate < 0.02}))

