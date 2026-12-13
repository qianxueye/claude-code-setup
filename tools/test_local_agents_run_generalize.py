import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_local_agents_run_hosts import env as node_env, git as fixture_git, run_args, shipped, ssh_log


SRC = Path(__file__).with_name("local-agents-run.py")


@pytest.fixture
def cl(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("local_agents_run_generalize", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.real_active_runs = mod.active_runs
    monkeypatch.setattr(mod, "HOSTS_PATH", str(tmp_path / "no-hosts.json"))
    monkeypatch.setattr(mod, "INFLIGHT_EVENTS", str(tmp_path / "events"))
    monkeypatch.setattr(mod, "active_runs", lambda: [])
    return mod


def args(**kw):
    values = dict(repo="demo", task="fixture", repo_path=None, wt=None, branch=None)
    values.update(kw)
    return argparse.Namespace(**values)


def test_webapp_report_golden_unchanged(cl, tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    task = home / "fixture"
    task.mkdir(parents=True)
    registry = tmp_path / "repos.json"
    registry.write_text(json.dumps({"webapp": dict(cl.REPOS["webapp"], home=str(home))}))
    monkeypatch.setattr(cl, "REGISTRY_PATH", str(registry), raising=False)
    if hasattr(cl, "load_registry"):
        monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    else:
        monkeypatch.setattr(cl, "REPOS", json.loads(registry.read_text()))
    (task / "run-meta.json").write_text(json.dumps({"model": "m1", "effort": "high", "base": "abc", "branch": "b", "wt": "/fixture/missing", "started": "2026-11-02T06:00:00Z"}))
    (task / "launch.log").write_text("local codex fixture exit=0 wt=/fixture/missing dirty=0\n")
    (task / "events.jsonl").write_text('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":3}}\n')
    (task / "stderr.log").write_text("Reading additional input from stdin...\n")
    (task / "last-message.md").write_text("Files changed:\n- `a.py`\nChecks:\n2 passed\nProposed commit:\n```\nfix: fixture\n```\nCould not do:\n- Physical tests were not run.\n")
    cl.cmd_report(argparse.Namespace(repo="webapp", task="fixture", wt=None, branch=None, repo_path=None))
    assert capsys.readouterr().out.replace(str(task), "<TASK>") == (
        "task fixture (webapp) <TASK>\n"
        "run: m1 high base abc branch b started 2026-11-02T06:00:00Z\n"
        "exit: local codex fixture exit=0 wt=/fixture/missing dirty=0\n"
        "stderr: benign\n"
        "wt: /fixture/missing (missing; from run-meta.json); next: pass --wt PATH if it moved, or check `git worktree list`\n"
        "refs: no refs-before.txt (not started by this tool); compare local branch heads by hand\n"
        "last-message: 10 lines -> <TASK>/last-message.md\n"
        "  files claimed: 1\n"
        "  check: 2 passed\n"
        "  commits proposed: 1\n"
        "    fix: fixture\n"
        "  not done (1 lines): - Physical tests were not run.\n"
        "tokens: in 10 (cached 0) out 3 (reasoning 0) | turns 1 | commands 0 (nonzero exit 0)\n"
    )


def configure(cl, tmp_path, monkeypatch):
    home = tmp_path / "generic home"
    home.mkdir()
    root = tmp_path / "triage root"
    root.mkdir()
    cfg = {"home": str(home), "launcher": "generic-impl.sh", "repo": None,
           "wt_parent": str(tmp_path / "worktrees"), "gh": "your-account/<repo>", "triage_root": str(root)}
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"demo": cfg}))
    monkeypatch.setattr(cl, "REGISTRY_PATH", str(path), raising=False)
    if hasattr(cl, "load_registry"):
        monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    else:
        monkeypatch.setattr(cl, "REPOS", {"demo": dict(cfg, artifacts=[])})
    return home, root, cfg


def test_registry_loads_demo_and_preserves_fixed_values(cl):
    assert cl.load_registry()["demo"]["repo"] is None
    assert cl.load_registry()["demo"]["triage_root"] == "/Volumes/WORK/GitHub"
    assert cl.load_registry()["webapp"]["artifacts"] == [".venv", "webui/node_modules"]
    assert cl.load_registry()["mobile"]["repo"] == os.path.expanduser("~/Documents/Codex/2026-10-27/work/work/project-b")


@pytest.mark.parametrize("body", [None, "{", "[]", "{}", '{"x":{}}', '{"x":{"home":3}}'])
def test_registry_missing_or_invalid_names_path(cl, tmp_path, monkeypatch, capsys, body):
    path = tmp_path / "broken.json"
    if body is not None:
        path.write_text(body)
    monkeypatch.setattr(cl, "REGISTRY_PATH", str(path), raising=False)
    with pytest.raises(SystemExit) as exc:
        cl.load_registry()
    assert exc.value.code == 2
    assert str(path) in capsys.readouterr().err


def test_unknown_repo_names_registry_path(cl, capsys):
    with pytest.raises(SystemExit) as exc:
        cl.task_paths("unknown", "fixture")
    assert exc.value.code == 2
    assert cl.REGISTRY_PATH in capsys.readouterr().err


def test_cli_unknown_repo_names_registry_path(cl, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", [str(SRC), "report", "fixture", "--repo", "unknown"])
    with pytest.raises(SystemExit) as exc:
        cl.main()
    assert exc.value.code == 2
    assert cl.REGISTRY_PATH in capsys.readouterr().err


class FakeRecords:
    def __init__(self, path):
        self.path = path
        self.record = None

    def get_record(self, con, rid):
        return self.record

    def task_path(self, rec):
        return self.path

    def task_put(self, con, rid, text, *a, **kw):
        self.record = {"data": {"body": text}}

    def default_actor(self):
        return "fixture"

    def render_task(self, rec):
        self.path.write_text(rec["data"]["body"])


def fake_records(cl, home, monkeypatch):
    records = FakeRecords(home / "task-fixture.md")
    monkeypatch.setattr(cl, "records_store", lambda: (records, SimpleNamespace(close=lambda: None)))
    return records


def fake_git(cl, repo, monkeypatch):
    monkeypatch.setattr(cl, "git", lambda path, *a, **kw: subprocess.CompletedProcess(a, 0, stdout=str(repo) + "\n", stderr=""))


def test_new_stores_repo_path_and_triage_kind(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    fake_records(cl, home, monkeypatch)
    fake_git(cl, root, monkeypatch)
    cl.cmd_new(args(repo_path=str(root), kind="triage"))
    meta = json.loads((home / "fixture/run-meta.json").read_text())
    assert meta["repo_path"] == str(root.resolve())
    assert meta["kind"] == "triage"


def test_fixed_repo_rejects_repo_path_before_records(cl, monkeypatch, capsys):
    monkeypatch.setattr(cl, "records_store", lambda: pytest.fail("must reject before opening store"))
    with pytest.raises(SystemExit) as exc:
        cl.cmd_new(args(repo="webapp", repo_path="/fixture", kind="fix"))
    assert exc.value.code == 2
    assert "--repo-path" in capsys.readouterr().err


def test_run_stored_triage_uses_root_no_worktree_or_refs(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    records = fake_records(cl, home, monkeypatch)
    records.record = {"data": {"body": "Read fixture source."}}
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root)}))
    launcher = home / "generic-impl.sh"
    launcher.write_text('#!/bin/sh\n# codex-stall-watch.py\necho "local codex fixture exit=0"\n')
    launcher.chmod(0o755)
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "slot_lock", __import__("contextlib").nullcontext)
    monkeypatch.setattr(cl, "worktree_checks", lambda *a: pytest.fail("triage must skip worktree"))
    monkeypatch.setattr(cl, "heads", lambda *a: pytest.fail("triage must skip refs"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-value")
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(base=None, kind=None, model="fixture-model", effort="medium", web=False, android=False,
                        dry_run=False, force=False, stall_sec=30))
    assert exc.value.code == 0
    meta = json.loads((task / "run-meta.json").read_text())
    assert (meta["kind"], meta["repo_path"], meta["wt"], meta["branch"], meta["base"]) == ("triage", str(root), "", "", "")
    assert meta["claude_session"] == "session-value"
    assert "RUN_KIND=triage" in meta["cmd"]
    assert not (task / "refs-before.txt").exists()


def test_triage_report_skips_git_diff_and_keeps_summary(cl, tmp_path, monkeypatch, capsys):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root)}))
    (task / "events.jsonl").write_text("")
    (task / "launch.log").write_text("local codex fixture exit=0\n")
    (task / "last-message.md").write_text("Checks: 2 passed\n")
    monkeypatch.setattr(cl, "git", lambda *a, **kw: pytest.fail("triage report must not call git"))
    cl.cmd_report(args())
    out = capsys.readouterr().out
    assert "triage" in out and "exit=0" in out and "check: Checks: 2 passed" in out
    assert "diff vs HEAD" not in out and "refs:" not in out


ERROR_EVENT = json.dumps({"type": "error", "message": "Request flagged for possible cybersecurity risk"}) + "\n"
FAILED_EVENT = json.dumps({"type": "turn.failed", "error": {"message": "flagged for possible cybersecurity risk"}}) + "\n"


@pytest.mark.parametrize("filename,content", [("events.jsonl", ERROR_EVENT), ("events.jsonl", FAILED_EVENT),
                                              ("stderr.log", "flagged for possible cybersecurity\n")])
def test_filtered_status_and_report_each_artifact(cl, tmp_path, monkeypatch, capsys, filename, content):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root)}))
    (task / "events.jsonl").write_text("")
    (task / filename).write_text(content)
    monkeypatch.setattr(cl, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(cl, "SESSIONS_DIR", str(tmp_path / "sessions"))
    run = cl.status_snapshot()["runs"][0]
    assert run["repo"] == "demo" and run["filtered"] is True
    cl.cmd_report(args())
    assert "FILTERED" in capsys.readouterr().out


def test_generic_active_launcher_uses_home_not_shared_basename(cl, tmp_path, monkeypatch):
    home, root, cfg = configure(cl, tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    registry = json.loads(Path(cl.REGISTRY_PATH).read_text())
    registry["second"] = dict(cfg, home=str(other))
    Path(cl.REGISTRY_PATH).write_text(json.dumps(registry))
    cl.REPOS = cl.load_registry()
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root), "wt": ""}))
    ps = ' 4242 00:10 /bin/zsh %s/generic-impl.sh fixture   m1 medium\n' % home
    monkeypatch.setattr(cl, "sh", lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=ps, stderr=""))
    monkeypatch.setattr(cl, "active_runs", cl.real_active_runs)
    run = cl.active_runs()[0]
    assert (run["repo"], run["task"], run["wt"]) == ("demo", "fixture", "")


def test_active_triage_codex_has_no_worktree_or_git_scan(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root)}))
    (task / "events.jsonl").write_text("")
    ps = ' 4242 00:10 codex exec --json -C %s -m m1 --sandbox read-only --skip-git-repo-check -o %s/last-message.md p\n' % (root, task)
    monkeypatch.setattr(cl, "sh", lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=ps, stderr=""))
    monkeypatch.setattr(cl, "active_runs", cl.real_active_runs)
    monkeypatch.setattr(cl, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(cl, "SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(cl, "changed_files", lambda wt, now: pytest.fail("triage must skip git status") if wt else None)
    run = cl.status_snapshot()["runs"][0]
    assert (run["state"], run["wt"], run["changed_files"], run["filtered"]) == ("running", "", None, False)


def test_report_generic_uses_saved_repo_path(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"repo_path": str(root), "wt": str(root)}))
    fake_git(cl, root, monkeypatch)
    seen = []
    monkeypatch.setattr(cl, "wt_lines", lambda cfg, wt, src: (seen.append(cfg["repo"]) or [], []))
    cl.cmd_report(args())
    assert seen == [str(root)]


def test_fix_run_requires_base_and_branch(cl, tmp_path, monkeypatch, capsys):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    fake_records(cl, home, monkeypatch)
    fake_git(cl, root, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(repo_path=str(root), kind="fix", base=None))
    assert exc.value.code == 2
    assert "--base and --branch" in capsys.readouterr().err


def test_fix_run_saves_repo_path_session_and_launcher_environment(cl, tmp_path, monkeypatch):
    home, root, cfg = configure(cl, tmp_path, monkeypatch)
    records = fake_records(cl, home, monkeypatch)
    records.record = {"data": {"body": "Inspect fixture source."}}
    fake_git(cl, root, monkeypatch)
    wt = tmp_path / "existing worktree"
    wt.mkdir()
    launcher = home / "generic-impl.sh"
    launcher.write_text('#!/bin/sh\n# codex-stall-watch.py\necho "local codex fixture exit=0"\n')
    launcher.chmod(0o755)
    monkeypatch.setattr(cl, "worktree_checks", lambda *a: str(wt))
    monkeypatch.setattr(cl, "heads", lambda *a: {"refs/heads/main": "abc"})
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "slot_lock", __import__("contextlib").nullcontext)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-value")
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(repo_path=str(root), base="main", branch="feature/value", kind=None, wt=str(wt),
                        model="fixture-model", effort="medium", web=False, android=False,
                        dry_run=False, force=False, stall_sec=30))
    assert exc.value.code == 0
    task = home / "fixture"
    meta = json.loads((task / "run-meta.json").read_text())
    assert (meta["repo_path"], meta["kind"], meta["claude_session"], meta["wt"]) == (str(root), "fix", "session-value", str(wt))
    command = shlex.split(meta["cmd"])
    assert command[:5] == ["REPO_PATH=" + str(root), "WT_PARENT=" + cfg["wt_parent"], "RUN_KIND=fix", "STALLSEC=30", "WT_OVERRIDE=" + str(wt)]
    assert (task / "refs-before.txt").read_text() == "refs/heads/main abc\n"


@pytest.mark.parametrize("configured", [False, True])
def test_structure_gate_in_local_run_uses_base_tree(cl, tmp_path, monkeypatch, configured):
    home, repo, cfg = configure(cl, tmp_path, monkeypatch)
    commands = [["python", "-m", "pytest", "checks/test_rule.py", "checks/missing.py"],
                ["python", "scripts/check_empty.py", "--label", "two words"]]
    if configured:
        cfg["structure"] = {"rule_globs": ["checks/*.py", "scripts/check_*.py"], "static_checks": commands}
        Path(cl.REGISTRY_PATH).write_text(json.dumps({"demo": cfg}))
        monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    rules = {"checks/test_rule.py": '"""Apply the rule.\n\n    Keep this short."""\n',
             "checks/test_long.py": '"""' + "A" * 350 + '"""\n',
             "checks/nested/test_other.py": '"""Outside the configured glob."""\n',
             "scripts/check_empty.py": "VALUE = 1\n", "scripts/other.py": '"""Outside the configured glob."""\n'}
    for name, body in rules.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    fixture_git(repo, "init", "-q", "-b", "main")
    fixture_git(repo, "add", "--all")
    base = fixture_git(repo, "commit-tree", fixture_git(repo, "write-tree"), "-m", "Fixture base")
    fixture_git(repo, "update-ref", "refs/heads/main", base)
    (repo / "checks/test_rule.py").write_text('"""Edited in the worktree."""\n')
    (repo / "checks/missing.py").touch()
    fake_records(cl, home, monkeypatch).record = {"data": {"body": "Edit the fixture."}}
    monkeypatch.setattr(cl, "note_dispatch", lambda *_: None)
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "SLOT_LOCK", str(tmp_path / "slots"))
    preamble = home / "preamble.txt"
    preamble.write_text("Read TASKFILE.\n")
    monkeypatch.setenv("PREAMBLE", str(preamble))
    launcher = home / cfg["launcher"]
    launcher.write_text('''#!/bin/sh
# codex-stall-watch.py
D=$(dirname "$0")/$1
printf '%s\\n' "$2" > "$D/launcher-base"
sed "s#TASKFILE#$D/task.md#" "$PREAMBLE" > "$D/prompt.txt"
echo "local codex $1 exit=0"
''')
    launcher.chmod(0o755)
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(repo_path=str(repo), base="main", branch="main", wt=str(repo), model="fixture-model",
                        effort="medium", web=False, android=False, dry_run=False, force=False, stall_sec=None))
    assert exc.value.code == 0
    task = home / "fixture"
    prompt = (task / "prompt.txt").read_text()
    preamble_text = f"Read {task}/task.md.\n"
    log = task / "structure-rules.log"
    assert log.is_file() == configured
    assert (task / "launcher-base").read_text().strip() == (base if configured else "main")
    if configured:
        assert log.read_text().splitlines() == [
            "- checks/test_long.py: " + "A" * 299 + "…",
            "- checks/test_rule.py: Apply the rule. Keep this short.",
            "- scripts/check_empty.py: (no docstring)",
        ]
        assert prompt.startswith(preamble_text + "\n## Structure rules and static gate\n")
        assert f"`{log}`" in prompt
        assert [line[3:-1] for line in prompt.splitlines() if line.startswith("- `python ")] == [
            shlex.join(command) for command in commands
        ]
        assert prompt.split("Missing on the base tree:\n", 1)[1] == "- `checks/missing.py`\n"
    else:
        assert prompt == preamble_text


@pytest.mark.parametrize("configured", [False, True])
def test_structure_gate_in_node_run_is_shipped_with_prompt(node_env, configured):
    env = node_env
    path = "checks/check_layout.py"
    (env.repo / "checks").mkdir()
    (env.repo / path).write_text('"""Keep layout checks focused."""\n')
    fixture_git(env.repo, "add", path)
    env.base = fixture_git(env.repo, "commit-tree", fixture_git(env.repo, "write-tree"), "-m", "Rules base")
    if configured:
        env.cl.REPOS["demo"]["structure"] = {"rule_globs": ["checks/*.py"], "static_checks": [["python", path]]}
    env.cl.cmd_run(run_args(env))
    files, _ = shipped(next(entry for entry in ssh_log(env) if "tar -xf -" in entry["cmd"]))
    prompt = files["prompt.txt"].decode()
    log = env.home / "t1/structure-rules.log"
    assert ("structure-rules.log" in files) == configured
    assert ("## Structure rules and static gate" in prompt) == configured
    assert log.is_file() == configured
    if configured:
        assert files["structure-rules.log"] == log.read_bytes() == f"- {path}: Keep layout checks focused.\n".encode()
        assert prompt.index("Node override:") < prompt.index("## Structure rules and static gate")
        assert "`/Users/node/work/runs/t1/structure-rules.log`" in prompt
        assert f"- `python {path}`" in prompt
        assert str(env.home) not in prompt


@pytest.mark.parametrize("venv", [False, True])
def test_static_checks_cli_lists_and_runs_all_commands(cl, tmp_path, monkeypatch, capsys, venv):
    _, _, cfg = configure(cl, tmp_path, monkeypatch)
    commands = [["python", "fail.py"], ["python", "pass.py"]]
    repo = dict(cfg, structure={"rule_globs": ["*.py"], "static_checks": commands})
    Path(cl.REGISTRY_PATH).write_text(json.dumps({"demo": cfg, "checked": repo}))
    monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    wt = tmp_path / "worktree"
    wt.mkdir()
    (wt / "fail.py").write_text("raise SystemExit(7)\n")
    (wt / "pass.py").write_text("from pathlib import Path\nPath('ran').touch()\n")
    if venv:
        python = wt / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\ntouch venv-used\nexec {shlex.quote(sys.executable)} "$@"\n')
        python.chmod(0o755)
    argv = [str(SRC), "static-checks", "--repo", "checked", "--wt", str(wt)]
    monkeypatch.setattr(sys, "argv", argv + ["--run"])
    with pytest.raises(SystemExit) as exc:
        cl.main()
    assert exc.value.code == 1
    output = capsys.readouterr().out.splitlines()
    assert len(output) == 3
    assert re.fullmatch(r"exit=7 wall=\d+\.\d+s  python fail.py", output[0])
    assert re.fullmatch(r"exit=0 wall=\d+\.\d+s  python pass.py", output[1])
    assert re.fullmatch(r"total wall=\d+\.\d+s", output[2])
    assert (wt / "ran").is_file()
    assert (wt / "venv-used").is_file() == venv
    (wt / "ran").unlink()
    monkeypatch.setattr(sys, "argv", argv)
    cl.main()
    assert capsys.readouterr().out.splitlines() == ["python fail.py", "python pass.py"]
    assert not (wt / "ran").exists()


def test_triage_dry_run_default_root_writes_nothing(cl, tmp_path, monkeypatch, capsys):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    records = fake_records(cl, home, monkeypatch)
    records.record = {"data": {"body": "Inspect fixture source."}}
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "heads", lambda *a: pytest.fail("triage must skip refs"))
    monkeypatch.setattr(cl, "git", lambda *a, **kw: pytest.fail("triage must skip git"))
    cl.cmd_run(args(base=None, kind="triage", model="fixture-model", effort="medium", web=False, android=False,
                    dry_run=True, force=False, stall_sec=None))
    assert "RUN_KIND=triage" in capsys.readouterr().out
    assert list(home.iterdir()) == []


def test_commit_resolves_saved_repo_without_committing(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"repo_path": str(root)}))
    fake_git(cl, root, monkeypatch)
    seen = []
    class Resolved(Exception):
        pass
    def stop_after_resolution(a, cfg, *rest):
        seen.append(cfg["repo"])
        raise Resolved()
    monkeypatch.setattr(cl, "resolve_wt", stop_after_resolution)
    with pytest.raises(Resolved):
        cl.cmd_commit(args())
    assert seen == [str(root)]


def test_generic_worktree_checks_reuse_existing_branch_path(cl, tmp_path, monkeypatch):
    home, root, cfg = configure(cl, tmp_path, monkeypatch)
    wt = tmp_path / "custom worktree"
    wt.mkdir()
    monkeypatch.setattr(cl, "worktrees", lambda *a: {str(wt): "refs/heads/feature/value"})
    monkeypatch.setattr(cl, "status_entries", lambda *a: [])
    monkeypatch.setattr(cl, "git", lambda path, *a, **kw: subprocess.CompletedProcess(a, 0, stdout=(str(root / ".git") if a[-1] == "--git-common-dir" else "feature/value") + "\n", stderr=""))
    resolved = cl.worktree_checks(args(branch="feature/value", base="main"), dict(cfg, repo=str(root), _generic=True), [], [])
    assert resolved == str(wt)


def test_generic_worktree_checks_reject_other_repository_common_dir(cl, tmp_path, monkeypatch, capsys):
    home, root, cfg = configure(cl, tmp_path, monkeypatch)
    wt = Path(cfg["wt_parent"], "feature-value")
    wt.mkdir(parents=True)
    monkeypatch.setattr(cl, "worktrees", lambda *a: {})
    monkeypatch.setattr(cl, "status_entries", lambda *a: [])
    def fake(path, *a, **kw):
        common = root / ".git" if path == str(root) else tmp_path / "other/.git"
        value = str(common) if a[-1] == "--git-common-dir" else "feature/value"
        return subprocess.CompletedProcess(a, 0, stdout=value + "\n", stderr="")
    monkeypatch.setattr(cl, "git", fake)
    with pytest.raises(SystemExit) as exc:
        cl.worktree_checks(args(branch="feature/value", base="main"), dict(cfg, repo=str(root), _generic=True), [], [])
    assert exc.value.code == 2
    assert "another repository" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["webapp", "mobile"])
def test_fixed_launcher_setup_discovery_stays_compatible(cl, tmp_path, monkeypatch, name):
    cfg = dict(cl.REPOS[name], home=str(tmp_path / name), wt_parent=str(tmp_path / "worktrees"))
    Path(cfg["home"]).mkdir()
    registry = tmp_path / "fixed.json"
    registry.write_text(json.dumps({name: cfg}))
    monkeypatch.setattr(cl, "REGISTRY_PATH", str(registry))
    monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    ps = " 4242 00:10 /bin/zsh %s/%s fixture main feature/value model-value medium\n" % (cfg["home"], cfg["launcher"])
    monkeypatch.setattr(cl, "sh", lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=ps, stderr=""))
    run = cl.real_active_runs()[0]
    assert (run["repo"], run["task"], run["model"], run["wt"]) == (name, "fixture", "model-value", str(tmp_path / "worktrees/feature-value"))


def test_status_text_marks_filtered_run(cl, tmp_path, monkeypatch, capsys):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "events.jsonl").write_text(ERROR_EVENT)
    monkeypatch.setattr(cl, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(cl, "SESSIONS_DIR", str(tmp_path / "sessions"))
    cl.cmd_status(argparse.Namespace(json=False, active_only=False, session=None))
    out = capsys.readouterr().out
    assert "demo/fixture" in out and "FILTERED" in out


def test_prompt_or_tool_output_mentioning_the_notice_is_not_filtered(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    task = home / "fixture"
    task.mkdir()
    (task / "run-meta.json").write_text(json.dumps({"kind": "triage", "repo_path": str(root)}))
    lines = [{"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "grep 'flagged for possible cybersecurity'"}},
             {"type": "item.completed", "item": {"type": "agent_message", "text": "detects flagged for possible cybersecurity"}}]
    (task / "events.jsonl").write_text("".join(json.dumps(l) + "\n" for l in lines))
    (task / "last-message.md").write_text("The tool flags 'flagged for possible cybersecurity' runs.\n")
    monkeypatch.setattr(cl, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(cl, "SESSIONS_DIR", str(tmp_path / "sessions"))
    assert cl.status_snapshot()["runs"][0]["filtered"] is False


def test_run_refuses_launcher_without_stall_watch(cl, tmp_path, monkeypatch, capsys):
    home, root, cfg = configure(cl, tmp_path, monkeypatch)
    fake_records(cl, home, monkeypatch).record = {"data": {"body": "Inspect fixture source."}}
    fake_git(cl, root, monkeypatch)
    wt = tmp_path / "wt"
    wt.mkdir()
    launcher = home / "generic-impl.sh"
    launcher.write_text("#!/bin/sh\ncodex exec x\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(cl, "worktree_checks", lambda *a: str(wt))
    monkeypatch.setattr(cl, "heads", lambda *a: {})
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "slot_lock", __import__("contextlib").nullcontext)
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(repo_path=str(root), base="main", branch="f/v", kind=None, wt=str(wt), model="fixture-model",
                        effort="medium", web=False, android=False, dry_run=False, force=False, stall_sec=30))
    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert str(launcher) in err and "codex-stall-watch.py" in err and "" in err
    assert not (home / "fixture" / "run-meta.json").exists()
