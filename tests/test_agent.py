"""Exercise the RPC client against a fake pi that speaks the same JSONL protocol."""
import sys
import textwrap

from specfactory.agent import AttemptLimits, run_attempt

FAKE_PI = textwrap.dedent(r'''
    import json, sys, time
    n_tools = int(sys.argv[1])
    def out(o): sys.stdout.write(json.dumps(o, ensure_ascii=False) + "\n"); sys.stdout.flush()
    aborted = False
    for raw in sys.stdin:
        cmd = json.loads(raw)
        t = cmd["type"]
        if t not in ("get_session_stats", "get_last_assistant_text"):
            out({"type": "response", "id": cmd.get("id"), "command": t, "success": True})
        if t == "prompt":
            for i in range(n_tools):
                out({"type": "tool_execution_start", "toolName": "bash", "args": {}})
                # a Unicode line separator inside a JSON string must not split the record
                out({"type": "tool_execution_end", "toolName": "bash", "isError": i == 0,
                     "result": {"content": [{"type": "text", "text": "a b"}]}})
            out({"type": "agent_settled"})
        elif t == "abort":
            aborted = True
        elif t == "get_session_stats":
            out({"type": "response", "id": cmd["id"], "success": True,
                 "data": {"tokens": {"input": 100, "output": 42}}})
        elif t == "get_last_assistant_text":
            out({"type": "response", "id": cmd["id"], "success": True, "data": {"text": "done"}})
''')


def _run(tmp_path, n_tools, max_steps):
    fake = tmp_path / "fake_pi.py"
    fake.write_text(FAKE_PI)
    return run_attempt("do it", tmp_path, tmp_path / "trace.jsonl", image="unused",
                       limits=AttemptLimits(max_steps=max_steps),
                       cmd=[sys.executable, str(fake), str(n_tools)])


def test_settles_and_collects_stats(tmp_path):
    r = _run(tmp_path, n_tools=3, max_steps=40)
    assert r.status == "settled"
    assert (r.steps, r.tool_errors, r.output_tokens, r.final_text) == (3, 1, 42, "done")
    assert (tmp_path / "trace.jsonl").read_text().count("\n") > 5


def test_step_cap_marks_abort(tmp_path):
    r = _run(tmp_path, n_tools=10, max_steps=4)
    assert r.status == "aborted_steps"
