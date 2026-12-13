"""Tests for remote-dispatch-guard.py: pre checks, batch overlap, stop gate and session-end marks, all on a temp state dir."""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

HOOKS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(HOOKS, "remote-dispatch-guard.py")
TOOLS = os.path.join(os.path.dirname(HOOKS), "tools")


@pytest.fixture
def guard(tmp_path, monkeypatch):
    monkeypatch.setenv("RDISPATCH_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("REMOTE_DISPATCH_HOOKS_OFF", raising=False)
    spec = importlib.util.spec_from_file_location("rdg_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(mode, payload, state, config=None, use_state_env=True):
    env = dict(os.environ, RDISPATCH_TOOLS=TOOLS, RDISPATCH_CONFIG=str(config or os.path.join(str(state), "absent.json")))
    env.pop("RDISPATCH_STATE", None)
    if use_state_env:
        env["RDISPATCH_STATE"] = str(state)
    p = subprocess.run([sys.executable, HOOK, mode], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
    return p.returncode, p.stdout, p.stderr


def put_state(state_dir, **st):
    d = os.path.join(state_dir, "runs", st["id"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "state.json"), "w") as f:
        json.dump(st, f)


def bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp"}


SPEC_CMD = "/usr/bin/python3 ~/.claude/tools/rdispatch.py run <<'EOF'\n%s\nEOF"


def test_force_push_and_root_delete_block(tmp_path):
    assert run("pre", bash("git push --force-with-lease origin x"), tmp_path)[0] == 2
    assert run("pre", bash("git push origin +x"), tmp_path)[0] == 2
    assert run("pre", bash("rm -rf ~/.claude"), tmp_path)[0] == 2
    assert run("pre", bash("git push -u origin x"), tmp_path)[0] == 0
    assert run("pre", bash("git -C repo push -f origin x"), tmp_path)[0] == 2
    assert run("pre", bash("git commit -F - <<'EOF'\nfix: push grew by +7 lines\nEOF"), tmp_path)[0] == 0
    assert run("pre", bash("rm -rf /private/tmp/scratch-x"), tmp_path)[0] == 0
    cfg = tmp_path / "rdispatch.json"
    cfg.write_text(json.dumps({"hooks": {"protected_paths": [str(tmp_path / "store")]}}))
    assert run("pre", bash("rm -rf %s" % (tmp_path / "store")), tmp_path, cfg)[0] == 2


def test_dispatch_gap_is_log_only_until_enforce(tmp_path):
    cmd = SPEC_CMD % json.dumps({"goal": "g", "allowed_write_paths": ["tests/"]})
    assert run("pre", bash(cmd), tmp_path)[0] == 0
    os.makedirs(tmp_path, exist_ok=True)
    open(tmp_path / "ENFORCE", "w").close()
    rc, _, err = run("pre", bash(cmd), tmp_path)
    assert rc == 2 and "verify_cmd" in err
    assert run("pre", bash(SPEC_CMD % json.dumps({"verify_cmd": "true", "allowed_write_paths": ["a"]})), tmp_path)[0] == 0


def test_kill_switch_turns_a_mode_off(tmp_path):
    os.makedirs(tmp_path / "hooks-off")
    open(tmp_path / "hooks-off" / "pre", "w").close()
    assert run("pre", bash("git push -f"), tmp_path)[0] == 0


def test_batch_reports_overlap(tmp_path):
    a = SPEC_CMD % json.dumps({"task": "a", "verify_cmd": "t", "allowed_write_paths": ["tests/x/"]})
    b = SPEC_CMD % json.dumps({"task": "b", "verify_cmd": "t", "allowed_write_paths": ["tests/x/test_y.py"]})
    payload = {"tool_calls": [{"tool_name": "Bash", "tool_input": {"command": a}, "tool_response": "rdispatch d1 ACCEPTED"},
                              {"tool_name": "Bash", "tool_input": {"command": b}, "tool_response": "rdispatch d2 HANDBACK"}]}
    rc, out, _ = run("batch", payload, tmp_path)
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert rc == 0 and "overlap" in ctx and "rdispatch d2 HANDBACK" in ctx


def test_stop_gate_orphan_and_handback_with_cap(guard, tmp_path):
    state = str(tmp_path / "state")
    put_state(state, id="d1", owner="s1", status="running", pid=999999)
    put_state(state, id="d2", owner="s1", status="handback", acked=False, reason="ladder exhausted")
    put_state(state, id="d3", owner="s2", status="running", pid=999999)
    put_state(state, id="d4", owner="s1", status="running", pid=os.getpid())
    r = guard.stop_reason({"session_id": "s1"})
    assert "d1 orphaned" in r and "d2 handed back" in r and "d3" not in r and "d4" not in r
    assert guard.stop_reason({"session_id": "s1", "stop_hook_active": True}) is None
    assert guard.stop_reason({"session_id": "s1"}) is not None
    assert guard.stop_reason({"session_id": "s1"}) is None  # cap of 2 per owed set


def test_session_end_marks_only_this_session(guard, tmp_path):
    state = str(tmp_path / "state")
    put_state(state, id="d1", owner="s1", status="running", pid=999999)
    put_state(state, id="d2", owner="s2", status="running", pid=999999)
    assert run("session-end", {"session_id": "s1"}, state)[0] == 0
    runs = os.path.join(state, "runs")
    assert os.path.exists(os.path.join(runs, "d1", "session-ended")) and not os.path.exists(os.path.join(runs, "d2", "session-ended"))
    assert json.load(open(os.path.join(runs, "d1", "state.json")))["status"] == "running"


def test_post_edit_blocks_broken_python_but_not_newer_syntax(tmp_path):
    new = tmp_path / "new_syntax.py"
    new.write_text("match 1:\n    case 1:\n        pass\n")
    broken = tmp_path / "broken.py"
    broken.write_text("def (:\n")
    edit = lambda p: {"tool_name": "Edit", "tool_input": {"file_path": str(p)}}
    assert run("post-edit", edit(new), tmp_path)[0] == 0
    assert run("post-edit", edit(broken), tmp_path)[0] == 2


def test_post_failure_names_the_resume_commands(tmp_path):
    rc, out, _ = run("post-failure", dict(bash(SPEC_CMD % "{}"), error="interrupted"), tmp_path)
    assert rc == 0 and "rdispatch.py reap" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert run("post-failure", bash("ls"), tmp_path)[1] == ""


def test_blocked_command_secrets_stay_out_of_the_log(tmp_path):
    assert run("pre", bash("git push -f https://user:ghp_FAKETOKEN123@example.com/r.git x"), tmp_path)[0] == 2
    assert "FAKETOKEN123" not in (tmp_path / "hooks.log").read_text()


def test_newline_separates_commands_and_heredoc_body_is_data(tmp_path):
    assert run("pre", bash("echo ok\ngit push -f origin x"), tmp_path)[0] == 2
    assert run("pre", bash("cat <<'EOF'\ngit push -f origin x\nEOF\necho done"), tmp_path)[0] == 0
    assert run("pre", bash("cat <<'EOF'\nbody\nEOF\ngit push -f origin x"), tmp_path)[0] == 2


def test_state_dir_comes_from_the_dispatcher_config(tmp_path):
    state = tmp_path / "custom"
    put_state(str(state), id="d1", owner="s1", status="running", pid=999999)
    cfg = tmp_path / "rdispatch.json"
    cfg.write_text(json.dumps({"state_dir": str(state)}))
    assert run("session-end", {"session_id": "s1"}, tmp_path / "other", cfg, use_state_env=False)[0] == 0
    assert (state / "runs" / "d1" / "session-ended").exists()


def test_post_edit_reports_json_errors_even_with_a_url(tmp_path):
    bad = tmp_path / "a.json"
    bad.write_text('{"u": "https://x.example/p",}')
    jsonc = tmp_path / "tsconfig.json"
    jsonc.write_text('{"u": "https://x.example/p",}')
    edit = lambda p: {"tool_name": "Edit", "tool_input": {"file_path": str(p)}}
    assert run("post-edit", edit(bad), tmp_path)[0] == 2
    assert run("post-edit", edit(jsonc), tmp_path)[0] == 0
