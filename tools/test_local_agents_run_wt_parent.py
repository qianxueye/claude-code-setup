#!/usr/bin/python3
"""local-agents-run.py refuses a node worktree path whose parent is missing, so a doubled root leaves nothing behind."""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.fixture
def cl(tmp_path):
    # local-agents-run.py reads local-agents-run.repos.json beside itself at import; the repository ships none.
    home = tmp_path / "tool"
    home.mkdir()
    shutil.copy(os.path.join(HERE, "local-agents-run.py"), home / "local-agents-run.py")
    (home / "local-agents-run.repos.json").write_text(json.dumps({"x": {"home": str(tmp_path / "lane"), "launcher": "run.sh",
                                                                    "repo": None, "wt_parent": str(tmp_path / "wt"), "gh": "o/r"}}))
    spec = importlib.util.spec_from_file_location("local_agents_run_wt_parent", str(home / "local-agents-run.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_node_patch_refuses_a_worktree_path_that_repeats_the_root(cl, tmp_path, monkeypatch):
    root, repo, tdir = tmp_path / "wt", tmp_path / "repo", tmp_path / "task"
    root.mkdir()
    tdir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false",
                    "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    patch = b"diff --git a/x b/x\nnew file mode 100644\n"
    monkeypatch.setattr(cl, "ssh_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, patch, b""))
    doubled = str(root) + str(root) + "/run-1"
    cfg = dict(repo=str(repo), wt_parent=str(root), artifacts=[])
    with pytest.raises(SystemExit):
        cl.apply_node_patch({}, argparse.Namespace(expect_sha256=None), cfg, str(tdir),
                            dict(branch="fix/x", base_sha=base), "/node/run-1", "src", doubled)
    assert os.listdir(root) == []
