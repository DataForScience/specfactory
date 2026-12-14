import subprocess

import pytest

from specfactory.gates import LineConfig, gate_diff_budget

CFG = LineConfig(name="t", image="unused",
                 protected=["tests/protected/", ".github/", "pyproject.toml"],
                 max_diff_lines=20, max_files_changed=2)


def sh(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    sh(tmp_path, "git", "init", "-q")
    sh(tmp_path, "git", "config", "user.email", "t@t")
    sh(tmp_path, "git", "config", "user.name", "t")
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    sh(tmp_path, "git", "add", "-A")
    sh(tmp_path, "git", "commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True,
                          text=True, check=True).stdout.strip()
    return tmp_path, base


def commit(ws, files: dict[str, str]):
    for name, text in files.items():
        (ws / name).parent.mkdir(parents=True, exist_ok=True)
        (ws / name).write_text(text)
    sh(ws, "git", "add", "-A")
    sh(ws, "git", "commit", "-qm", "change")


def test_no_changes(repo):
    ws, base = repo
    assert not gate_diff_budget(ws, base, CFG).passed


def test_small_change_passes(repo):
    ws, base = repo
    commit(ws, {"a.py": "x = 2\n"})
    assert gate_diff_budget(ws, base, CFG).passed


def test_protected_path(repo):
    ws, base = repo
    commit(ws, {"pyproject.toml": "[project]\nname='x'\n"})
    r = gate_diff_budget(ws, base, CFG)
    assert not r.passed and "pyproject.toml" in r.message


def test_protected_dir(repo):
    ws, base = repo
    commit(ws, {".github/workflows/ci.yml": "on: push\n"})
    assert not gate_diff_budget(ws, base, CFG).passed


def test_too_many_lines(repo):
    ws, base = repo
    commit(ws, {"a.py": "".join(f"x{i} = {i}\n" for i in range(30))})
    r = gate_diff_budget(ws, base, CFG)
    assert not r.passed and "too large" in r.message


def test_too_many_files(repo):
    ws, base = repo
    commit(ws, {"b.py": "1\n", "c.py": "2\n", "d.py": "3\n"})
    assert not gate_diff_budget(ws, base, CFG).passed


def test_uncommitted(repo):
    ws, base = repo
    commit(ws, {"a.py": "x = 2\n"})
    (ws / "a.py").write_text("x = 3\n")
    r = gate_diff_budget(ws, base, CFG)
    assert not r.passed and "Uncommitted" in r.message
