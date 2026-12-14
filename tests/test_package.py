"""Packaging-level behavior: init/line scaffolding, config, proxy rendering, backends."""
from pathlib import Path

import pytest

from specfactory import admin, serving
from specfactory.agent import AgentSpec, AttemptLimits, docker_cmd
from specfactory.config import load
from specfactory.llm import request_body
from specfactory.sandbox import pi_models

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECFACTORY_SECRETS", str(tmp_path / "secrets"))
    monkeypatch.setenv("SPECFACTORY_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def make(home, backend="local"):
    admin.init(home, backend)
    admin.add_line(home, "demo", "https://github.com/o/demo.git", str(home / "demo-src"))
    return load(home)


def test_init_and_line_add(home):
    cfg = make(home)
    assert set(cfg.roles) == {"implementer", "planner", "reviewer"}
    assert cfg.roles["implementer"].backend == "local"
    line = cfg.lines["demo"]
    assert line.image == "specfactory-sandbox-demo:pinned"
    assert line.agents_md.exists() and (home / "specs" / "demo").is_dir()
    assert line.limits["max_diff_lines"] == 200
    assert line.scenarios_dir == Path("~/specfactory-scenarios/demo").expanduser()
    secrets = Path(str(home).replace("home", "secrets")) / "secrets.env"
    assert secrets.stat().st_mode & 0o077 == 0                # private
    with pytest.raises(SystemExit):
        admin.init(home, "local")                             # no silent overwrite


def test_local_caddyfile_routes_roles_and_blocks_the_rest(home):
    cfg = make(home)
    c = serving.caddyfile(cfg)
    assert "path_regexp ^/implementer/v1/(chat/completions|models)$" in c
    assert "rewrite * /v1{uri}" in c
    assert "reverse_proxy http://host.docker.internal:11434" in c
    assert 'respond "not allowed" 404' in c
    assert "Authorization" not in c                           # local: no key


def test_openrouter_proxy_injects_key_and_compose_passes_it(home):
    cfg = make(home, "openrouter")
    c = serving.caddyfile(cfg)
    assert "reverse_proxy https://openrouter.ai" in c
    assert "rewrite * /api/v1{uri}" in c
    assert 'header_up Authorization "Bearer {env.OPENROUTER_API_KEY}"' in c
    assert "header_up Host openrouter.ai" in c
    comp = serving.compose(cfg)
    assert "OPENROUTER_API_KEY: ${OPENROUTER_API_KEY:-}" in comp
    assert "internal: true" in comp and "127.0.0.1:8080:8080" in comp


def test_mixed_backends_per_role(home):
    make(home)
    f = home / "specfactory.toml"
    f.write_text(f.read_text().replace('[roles.reviewer]\nbackend = "local"',
                                       '[roles.reviewer]\nbackend = "openrouter"'))
    cfg = load(home)
    c = serving.caddyfile(cfg)
    assert c.count("reverse_proxy https://openrouter.ai") == 1
    assert c.count("reverse_proxy http://host.docker.internal:11434") == 2


def test_reasoning_effort_matches_backend(home):
    cfg = make(home, "openrouter")
    b = request_body(cfg, "planner", "sys", "user", SCHEMA, 100)
    assert b["reasoning"] == {"effort": "high"} and "reasoning_effort" not in b
    assert b["response_format"]["type"] == "json_schema"
    cfg = make(home.parent / "h2", "local")
    b = request_body(cfg, "planner", "sys", "user", SCHEMA, 100)
    assert b["reasoning_effort"] == "high" and "reasoning" not in b
    cfg.roles["planner"].structured_output = "none"
    b = request_body(cfg, "planner", "sys", "user", SCHEMA, 100, effort="")
    assert "response_format" not in b and "JSON Schema" in b["messages"][0]["content"]
    assert "reasoning_effort" not in b


def test_pi_models_and_agent_container(home):
    cfg = make(home)
    m = pi_models(cfg)["providers"]["specfactory"]
    assert m["baseUrl"] == "http://proxy:8080/implementer/v1"
    assert m["models"][0]["id"] == cfg.roles["implementer"].model
    spec = AgentSpec(model="m1", models_json=Path("/x/pi.json"), network="net1")
    cmd = docker_cmd("img", Path("/ws"), "n", AttemptLimits(), spec)
    assert "/x/pi.json:/home/agent/.pi/agent/models.json:ro" in cmd
    assert cmd[cmd.index("--network") + 1] == "net1"
    assert cmd[cmd.index("--model") + 1] == "m1"
    assert "--cap-drop" in cmd


def test_systemd_units_point_at_home(home):
    make(home)
    units = admin.systemd_units(home)
    svc = units["specfactory.service"]
    assert f"Environment=SPECFACTORY_HOME={home}" in svc
    assert "-m specfactory run" in svc
    assert "OnCalendar" in units["specfactory-digest.timer"]


def test_prompt_override(home):
    cfg = make(home)
    assert "planner" in cfg.prompt("planner").lower()
    (home / "prompts" / "reviewer.md").write_text("custom reviewer")
    assert cfg.prompt("reviewer") == "custom reviewer"
