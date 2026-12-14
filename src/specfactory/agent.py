"""pi RPC client: runs one implementer attempt inside a fresh sandbox container.

The container gets the task clone at /workspace, the internal network (proxy only),
no credentials, and hard CPU/memory limits. We speak pi's JSONL RPC over the
container's stdin/stdout, count tool executions as steps, and enforce our own
step and wall-clock caps with `abort`.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class AttemptLimits:
    max_steps: int = 40
    max_minutes: float = 30
    cpus: int = 2
    memory: str = "8g"


@dataclass
class AttemptResult:
    status: str                       # settled | aborted_steps | aborted_time | crashed
    steps: int = 0
    output_tokens: int = 0
    input_tokens: int = 0
    minutes: float = 0.0
    tool_errors: int = 0
    final_text: str = ""
    trace_path: str = ""
    stderr_tail: str = ""
    tools_used: dict[str, int] = field(default_factory=dict)


def _reader(stream, q: queue.Queue) -> None:
    # Split on LF only (pi framing rule); never use a Unicode-aware line splitter.
    buf = b""
    while chunk := stream.read1(65536):
        buf += chunk
        while (i := buf.find(b"\n")) >= 0:
            line, buf = buf[:i], buf[i + 1:]
            q.put(line.rstrip(b"\r"))
    q.put(None)


@dataclass
class AgentSpec:
    """What the sandboxed agent talks to: rendered pi models.json + model id + network."""
    model: str
    models_json: Path
    network: str = "specfactory-internal"
    provider: str = "specfactory"


def docker_cmd(image: str, workspace: Path, name: str, limits: AttemptLimits,
               agent: AgentSpec, label: str = "specfactory.task=adhoc") -> list[str]:
    return [
        "docker", "run", "-i", "--rm", "--name", name, "--label", label,
        "--network", agent.network,
        "--cpus", str(limits.cpus), "--memory", limits.memory,
        "--pids-limit", "512", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-v", f"{workspace}:/workspace",
        "-v", f"{agent.models_json}:/home/agent/.pi/agent/models.json:ro",
        image,
        "pi", "--mode", "rpc", "--no-session",
        "--provider", agent.provider, "--model", agent.model,
        "--tools", "read,bash,edit,write",
    ]


def run_attempt(prompt: str, workspace: Path, trace_path: Path, image: str,
                agent: AgentSpec | None = None, limits: AttemptLimits | None = None,
                thinking: str = "medium", cmd: list[str] | None = None,
                label: str = "specfactory.task=adhoc") -> AttemptResult:
    limits = limits or AttemptLimits()
    name = f"specfactory-attempt-{uuid.uuid4().hex[:10]}"
    if cmd is None:
        if agent is None:
            raise ValueError("run_attempt needs an AgentSpec (or an explicit cmd)")
        cmd = docker_cmd(image, workspace, name, limits, agent, label=label)
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    deadline = t0 + limits.max_minutes * 60
    res = AttemptResult(status="crashed", trace_path=str(trace_path))

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    q: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, q), daemon=True).start()
    err_lines: list[bytes] = []
    threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True).start()

    def send(obj: dict) -> None:
        proc.stdin.write(json.dumps(obj).encode() + b"\n")
        proc.stdin.flush()

    aborted: str | None = None
    with trace_path.open("w") as trace:
        def log(kind: str, rec) -> None:
            trace.write(json.dumps({"t": round(time.monotonic() - t0, 2), kind: rec}) + "\n")

        try:
            if thinking:
                send({"id": "think", "type": "set_thinking_level", "level": thinking})
            send({"id": "p1", "type": "prompt", "message": prompt})
            log("sent", {"prompt": prompt})
            while True:
                timeout = max(0.1, deadline - time.monotonic())
                try:
                    raw = q.get(timeout=min(timeout, 5))
                except queue.Empty:
                    raw = b""
                if raw is None:
                    break                                     # pi exited
                if time.monotonic() > deadline and not aborted:
                    aborted = "aborted_time"
                    send({"id": "abort", "type": "abort"})
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    log("bad_record", raw.decode(errors="replace")[:500])
                    continue
                typ = rec.get("type")
                if typ != "message_update":                  # skip token deltas in trace
                    log("event", rec)
                if typ == "tool_execution_start":
                    res.steps += 1
                    tn = rec.get("toolName", "?")
                    res.tools_used[tn] = res.tools_used.get(tn, 0) + 1
                    if res.steps >= limits.max_steps and not aborted:
                        aborted = "aborted_steps"
                        send({"id": "abort", "type": "abort"})
                elif typ == "tool_execution_end" and rec.get("isError"):
                    res.tool_errors += 1
                elif typ == "response" and rec.get("id") == "p1" and not rec.get("success"):
                    res.final_text = rec.get("error", "")
                    break
                elif typ == "response" and rec.get("id") == "stats":
                    tok = (rec.get("data") or {}).get("tokens", {})
                    res.output_tokens = tok.get("output", 0)
                    res.input_tokens = tok.get("input", 0)
                    send({"id": "last", "type": "get_last_assistant_text"})
                elif typ == "response" and rec.get("id") == "last":
                    res.final_text = ((rec.get("data") or {}).get("text") or "")[:4000]
                    res.status = aborted or "settled"
                    break
                elif typ == "agent_settled":
                    send({"id": "stats", "type": "get_session_stats"})
        finally:
            try:
                proc.stdin.close()
                proc.wait(timeout=30)
            except (subprocess.TimeoutExpired, BrokenPipeError, OSError):
                subprocess.run(["docker", "kill", name], capture_output=True, check=False)
                proc.kill()
            res.minutes = round((time.monotonic() - t0) / 60, 2)
            res.stderr_tail = b"".join(err_lines[-20:]).decode(errors="replace")
            log("result", {k: v for k, v in res.__dict__.items() if k != "stderr_tail"})
    return res
