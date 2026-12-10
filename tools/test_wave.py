"""Tests of wave.py and the wave rules in work-owed-guard, work-owed-watch and codex-local; scratch git repos only.

Run with: /usr/bin/python3 -m pytest -q test_wave.py
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
import types

import pytest

TOOLS = os.path.dirname(os.path.abspath(__file__))
HOOKS = os.path.join(os.path.dirname(TOOLS), "hooks")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sh(*args, cwd):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(repo, files, msg):
    for path, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(repo, path)) or repo, exist_ok=True)
        with open(os.path.join(repo, path), "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", msg, cwd=repo)
    return sh("git", "rev-parse", "HEAD", cwd=repo)


def mig(rev, down):
    return 'revision = "%s"\ndown_revision = "%s"\n' % (rev, down)


VERIFY = '''import json, os, subprocess
give = json.load(open(%r))
assert subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip() == os.environ["WAVE_HEAD"]
seen = {"members": json.loads(os.environ["WAVE_MEMBERS"]), "base": os.environ["WAVE_BASE"], "extra": os.environ.get("EXTRA")}
if os.environ.get("WAVE_DELTA"):
    seen["delta"] = json.load(open(os.environ["WAVE_DELTA"]))
json.dump(seen, open(%r, "w"))
json.dump(give, open(os.environ["WAVE_RESULT"], "w"))
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=repo)
    sh("git", "config", "user.email", "t@example.com", cwd=repo)
    sh("git", "config", "user.name", "t", cwd=repo)
    sh("git", "config", "commit.gpgsign", "false", cwd=repo)
    base = commit(str(repo), {"migrations/versions/0001_a.py": mig("0001_a", "0000"), "base.txt": "one\n"}, "base")
    owed = tmp_path / "owed"
    owed.mkdir()
    (owed / "config.json").write_text(json.dumps({"state_dir": str(owed), "branch_min_age_min": 15}))
    monkeypatch.setenv("WORK_OWED_CONFIG", str(owed / "config.json"))
    monkeypatch.setenv("WAVE_TOOL", os.path.join(TOOLS, "wave.py"))
    monkeypatch.setenv("WAVE_CONFIG", str(tmp_path / "wave.json"))
    for k in ("WAVE_DIR", "WAVE_REPO", "WAVE_SOURCE", "WAVE_CODEX_LOCAL"):
        monkeypatch.delenv(k, raising=False)
    script = tmp_path / "verify.py"
    script.write_text(VERIFY % (str(tmp_path / "give.json"), str(tmp_path / "seen.json")))
    e = types.SimpleNamespace(repo=str(repo), base=base, tmp=tmp_path, owed=owed, wave=None)
    e.conf = {"repo_key": "project-a", "clone": str(repo), "wave_dir": str(tmp_path / "waves"), "grace_min": 60,
              "migrations": {"dir": "migrations/versions"},
              "verify": {"command": [sys.executable, str(script)], "timeout_s": 60, "env": {"EXTRA": "x"}}}
    configure(e)
    return e


def configure(e, **changes):
    """Write the wave config and load wave.py fresh, since it reads its config at import."""
    e.conf.update(changes)
    (e.tmp / "wave.json").write_text(json.dumps(e.conf))
    e.wave = load("wave_under_test", os.path.join(TOOLS, "wave.py"))
    return e.wave


def give(e, result):
    (e.tmp / "give.json").write_text(json.dumps(result))


def make_wave(e, opened_ago_min=0, closed_ago_min=None, state="open", members=("fix/a",)):
    now = time.time()
    w = {"id": "w1", "repo": "project-a", "base": e.base, "opened_at": e.wave.iso(now - opened_ago_min * 60), "state": state,
         "closed_at": e.wave.iso(now - closed_ago_min * 60) if closed_ago_min is not None else None,
         "members": [{"branch": b, "task": "", "items": [], "pr": None, "risk": ""} for b in members], "pending": [], "verify": []}
    e.wave.save(w)
    return w


def guard():
    return load("guard_under_test", os.path.join(HOOKS, "work-owed-guard.py"))


BRANCH_ITEM = {"id": "branch:fix/a", "kind": "branch", "branch": "fix/a", "minutes": 500}


def test_wave_member_is_not_owed_before_close(env):
    make_wave(env, opened_ago_min=30)
    g = guard()
    assert g._owed_item(dict(BRANCH_ITEM)) is False
    assert g._owed_item(dict(BRANCH_ITEM, kind="leftover")) is False
    assert g._owed_item(dict(BRANCH_ITEM, branch="fix/other")) is True  # non-members keep branch_min_age_min


def test_wave_member_is_owed_after_close_plus_grace(env):
    make_wave(env, opened_ago_min=90, closed_ago_min=59, state="closed")
    assert guard()._owed_item(dict(BRANCH_ITEM)) is False  # grace 60 min from the wave config not over yet
    make_wave(env, opened_ago_min=90, closed_ago_min=61, state="closed")
    assert guard()._owed_item(dict(BRANCH_ITEM)) is True


def test_an_unclosed_wave_is_bounded_by_its_close_deadline(env):
    make_wave(env, opened_ago_min=env.wave.CLOSE_AFTER_H * 60 + 61)
    assert guard()._owed_item(dict(BRANCH_ITEM)) is True


def test_published_wave_and_unreadable_state_keep_the_old_rule(env):
    make_wave(env, opened_ago_min=10, state="published")
    assert guard()._owed_item(dict(BRANCH_ITEM)) is True
    make_wave(env, opened_ago_min=10)
    with open(os.path.join(env.wave.WAVE_DIR, "broken.json"), "w") as f:
        f.write("{not json")
    assert env.wave.exempt_branches() is None
    g = guard()
    assert g._owed_item(dict(BRANCH_ITEM)) is True
    assert g._owed_item(dict(BRANCH_ITEM, minutes=5)) is False  # the old branch_min_age_min rule still applies
    os.remove(os.path.join(env.wave.WAVE_DIR, "broken.json"))
    (env.tmp / "wave.json").write_text("{not json")
    assert load("wave_bad_config", os.path.join(TOOLS, "wave.py")).exempt_branches() is None
    assert guard()._owed_item(dict(BRANCH_ITEM)) is True


def test_watch_names_the_wave_and_a_broken_tool_keeps_the_old_rule(env, monkeypatch):
    make_wave(env, opened_ago_min=10)
    g = guard()
    w = load("watch_under_test", os.path.join(TOOLS, "work-owed-watch.py"))
    w._GUARD[:] = [g]
    w._SUP.clear()
    w.gate_suppressions({}, [dict(BRANCH_ITEM)])
    assert any(s["item"] == "branch:fix/a" and s["rule"].startswith("wave w1 member, owed from") for s in w._SUP)
    bad = env.tmp / "bad_wave.py"
    bad.write_text("raise RuntimeError('broken')\n")
    monkeypatch.setenv("WAVE_TOOL", str(bad))
    g = guard()
    assert g._owed_item(dict(BRANCH_ITEM)) is True and g._owed_item(dict(BRANCH_ITEM, minutes=5)) is False
    assert "wave tool failed" in (env.owed / "guard.log").read_text()


def test_a_risk_package_keeps_one_item_and_joins_only_an_open_wave(env):
    make_wave(env)
    with pytest.raises(env.wave.Refuse, match="keeps its own PR"):
        env.wave.add_member("w1", "fix/money", items=["1", "2"], risk="money")
    env.wave.add_member("w1", "fix/money", items=["1"], risk="money")
    make_wave(env, state="closed")
    with pytest.raises(env.wave.Refuse, match="only while it is open"):
        env.wave.add_member("w1", "fix/late", items=["3"])


def branches(e):
    """A: migration on base; B: migration on base too, queue item waits on A's PR; C: no migration; D: migration on A's."""
    r, base = e.repo, e.base
    heads = {}
    for name, files in (("fix/c", {"c.txt": "c\n"}), ("fix/b", {"migrations/versions/0002_y.py": mig("0002_y", "0001_a")}),
                        ("fix/a", {"migrations/versions/0002_x.py": mig("0002_x", "0001_a")})):
        sh("git", "checkout", "-q", "-b", name, base, cwd=r)
        heads[name] = commit(r, files, name)
    sh("git", "checkout", "-q", "-b", "fix/d", heads["fix/a"], cwd=r)
    heads["fix/d"] = commit(r, {"migrations/versions/0003_z.py": mig("0003_z", "0002_x")}, "d")
    sh("git", "checkout", "-q", "main", cwd=r)
    return heads


def test_plan_order_puts_the_migration_chain_first_parents_before_children(env):
    branches(env)
    sh("git", "checkout", "-q", "fix/a", cwd=env.repo)
    commit(env.repo, {"a2.txt": "a2\n"}, "fix/a moves on after fix/d branched from it")
    sh("git", "checkout", "-q", "main", cwd=env.repo)
    w = make_wave(env, members=("fix/c", "fix/b", "fix/d", "fix/a"))
    w["members"][3]["pr"], w["members"][2]["base_ref"] = 11, "fix/a"
    w["members"][1]["items"] = ["10c"]
    w["members"][2]["pr"], w["members"][3]["items"] = 12, ["853"]
    queue = [{"id": "10c", "mark": "wait", "targets": ["#11"]}, {"id": "853", "mark": "wait", "targets": ["#12"]}]
    facts = env.wave.member_facts(w, None, queue)
    order, parents = env.wave.plan_order(w, facts)
    names = [m["branch"] for m in order]
    assert names.index("fix/a") < names.index("fix/b") and names.index("fix/a") < names.index("fix/d")
    assert names[-1] == "fix/c"
    assert parents["fix/d"] == {"fix/a"} and parents["fix/b"] == {"fix/a"}
    assert parents["fix/a"] == set()  # a queue wait on a member stacked on fix/a does not make it fix/a's parent
    assert [r for _, r, _ in facts["fix/d"]["migs"]] == ["0003_z"]  # a stacked member does not own its parent's migration


def test_without_a_migrations_dir_no_member_is_ordered_by_migrations(env):
    branches(env)
    configure(env, migrations=None)
    w = make_wave(env, members=("fix/c", "fix/b", "fix/a"))
    facts = env.wave.member_facts(w)
    order, _ = env.wave.plan_order(w, facts)
    assert [m["branch"] for m in order] == ["fix/c", "fix/b", "fix/a"] and not any(f["migs"] for f in facts.values())


def test_close_dry_run_names_the_conflicting_member_and_writes_no_ref_or_worktree(env):
    r = env.repo
    sh("git", "checkout", "-q", "-b", "fix/one", env.base, cwd=r)
    commit(r, {"base.txt": "two\n"}, "one")
    sh("git", "checkout", "-q", "-b", "fix/two", env.base, cwd=r)
    commit(r, {"base.txt": "three\n"}, "two")
    sh("git", "checkout", "-q", "main", cwd=r)
    w = make_wave(env, members=("fix/one", "fix/two"))
    refs_before = sh("git", "for-each-ref", cwd=r)
    facts = env.wave.member_facts(w)
    order, _ = env.wave.plan_order(w, facts)
    tip, rows = env.wave.simulate(env.base, order, facts)
    assert [(m["branch"], what) for m, what, _ in rows] == [("fix/one", "clean"), ("fix/two", "conflict")]
    assert rows[1][2] == ["base.txt"]
    assert sh("git", "for-each-ref", cwd=r) == refs_before
    assert len(sh("git", "worktree", "list", cwd=r).splitlines()) == 1


def test_a_conflict_only_in_generated_files_is_regenerated_in_the_dry_run_and_at_close(env):
    r, regen = env.repo, 'import pathlib\npathlib.Path("contracts/MANIFEST.sha256").write_text("regenerated\\n")\n'
    base = commit(r, {"contracts/MANIFEST.sha256": "m0\n", "scripts/regen.py": regen}, "generator")
    configure(env, generated_files=["contracts/MANIFEST.sha256"], regenerate=[[sys.executable, "scripts/regen.py"]])
    for name in ("fix/one", "fix/two"):
        sh("git", "checkout", "-q", "-b", name, base, cwd=r)
        commit(r, {"contracts/MANIFEST.sha256": name + "\n", name.replace("/", "-") + ".txt": "x\n"}, name)
    sh("git", "checkout", "-q", "main", cwd=r)
    w = make_wave(env, members=("fix/one", "fix/two"))
    w["base"] = base
    facts = env.wave.member_facts(w)
    order, parents = env.wave.plan_order(w, facts)
    _, rows = env.wave.simulate(base, order, facts, parents)
    assert [(what, files) for _, what, files in rows] == [("clean", []), ("clean after regenerating", ["contracts/MANIFEST.sha256"])]
    head, heads, _, rows, _, _ = env.wave.integrate(w, order, facts, parents)
    assert [what for _, what, _ in rows] == ["clean", "clean after regenerating"] and set(heads) == {"fix/one", "fix/two"}
    assert sh("git", "show", head + ":contracts/MANIFEST.sha256", cwd=r) == "regenerated"
    assert sh("git", "rev-parse", "refs/waves/w1/integration", cwd=r) == head


def test_a_run_still_going_at_the_deadline_leaves_the_wave_and_is_owed_normally(env, monkeypatch):
    r = env.repo
    for name in ("fix/done", "fix/late"):
        sh("git", "checkout", "-q", "-b", name, env.base, cwd=r)
        commit(r, {name.replace("/", "-") + ".txt": "x\n"}, name)
    sh("git", "checkout", "-q", "main", cwd=r)
    w = make_wave(env, opened_ago_min=4 * 60 + 10, members=("fix/done", "fix/late"))
    w["members"][0]["task"], w["members"][1]["task"] = "t-done", "t-late"
    env.wave.save(w)
    monkeypatch.setattr(env.wave, "run_states", lambda repo_key=None: {"t-done": "done", "t-late": "running"})
    monkeypatch.setattr(env.wave, "read_queue", lambda: (None, []))
    assert env.wave.cmd_close(argparse.Namespace(wave="w1", dry_run=False, force=False, no_verify=True)) == 0
    w = env.wave.load("w1")
    assert [m["branch"] for m in w["members"]] == ["fix/done"] and w["integration"]["order"] == ["fix/done"]
    assert [(m["branch"], m["reason"]) for m in w["removed"]] == [("fix/late", "left out at close: run still going")]
    assert set(env.wave.exempt_branches()) == {"fix/done"}


def closed_wave(env):
    heads = branches(env)
    w = make_wave(env, opened_ago_min=30, closed_ago_min=1, state="closed", members=("fix/a", "fix/c"))
    for m in w["members"]:
        m["head"] = heads[m["branch"]]
    w["members"][0]["pr"], w["members"][1]["pr"] = 11, 12
    w["integration"] = {"ref": "refs/waves/w1/integration", "head": heads["fix/c"], "order": ["fix/a", "fix/c"]}
    env.wave.save(w)
    return heads


def test_verify_attributes_failures_to_members_and_a_degraded_run_is_undecided(env):
    heads = closed_wave(env)
    give(env, {"status": "fail", "drop": ["2"], "tests": ["tests/t.py"], "test_ids": ["tests/t.py::test_x"], "steps": []})
    assert env.wave.verify("w1") == 1
    v = env.wave.load("w1")["verify"][-1]
    assert (v["status"], v["members"], v["test_ids"]) == ("fail", ["fix/c"], ["tests/t.py::test_x"])
    seen = json.loads((env.tmp / "seen.json").read_text())
    assert seen == {"members": {"1": heads["fix/a"], "2": heads["fix/c"]}, "base": env.base, "extra": "x"}
    give(env, {"status": "fail", "degraded": True, "reason": "one slice not run"})
    assert env.wave.verify("w1") == 1
    assert env.wave.load("w1")["verify"][-1]["status"] == "undecided"
    (env.tmp / "give.json").unlink()  # the command writes no result
    assert env.wave.verify("w1") == 1
    assert "wrote no result" in env.wave.load("w1")["verify"][-1]["reason"]
    assert env.wave.load("w1")["state"] == "closed"
    assert len(sh("git", "worktree", "list", cwd=env.repo).splitlines()) == 1


def test_verify_delta_hands_the_command_only_the_last_failures(env):
    closed_wave(env)
    with pytest.raises(env.wave.Refuse, match="no failed verify"):
        env.wave.verify("w1", delta=True)
    give(env, {"status": "fail", "drop": ["1"], "tests": ["tests/t.py"], "test_ids": ["tests/t.py::test_x"], "steps": ["lint"]})
    env.wave.verify("w1")
    give(env, {"status": "pass"})
    assert env.wave.verify("w1", delta=True) == 0
    seen = json.loads((env.tmp / "seen.json").read_text())
    assert seen["delta"] == {"test_ids": ["tests/t.py::test_x"], "tests": [], "steps": ["lint"]}
    assert env.wave.load("w1")["verify"][-1]["mode"] == "delta"


def test_a_pass_records_heads_markers_and_the_publish_plan(env):
    heads = closed_wave(env)
    give(env, {"status": "pass", "seconds": 5, "runner": "fleet"})
    assert env.wave.verify("w1") == 0
    w = env.wave.load("w1")
    assert w["state"] == "verified"
    for h in (heads["fix/a"], heads["fix/c"]):
        assert os.path.exists(os.path.join(env.repo, ".git", "targeted-ok", h))
    assert env.wave.passed_heads() == [{"wave": "w1", "prs": {"11": heads["fix/a"], "12": heads["fix/c"]}, "order": ["11", "12"],
                                        "complete": True}]
    _, plan = env.wave.publish_plan("w1")
    assert [(p["branch"], p["pr"], p["base"]) for p in plan] == [("fix/a", 11, "main"), ("fix/c", 12, "main")]
    sh("git", "checkout", "-q", "fix/c", cwd=env.repo)
    commit(env.repo, {"c.txt": "moved\n"}, "after the pass")
    with pytest.raises(env.wave.Refuse, match="moved"):
        env.wave.publish_plan("w1")


def test_a_later_failure_withdraws_the_recorded_pass(env):
    closed_wave(env)
    give(env, {"status": "pass"})
    env.wave.verify("w1")
    give(env, {"status": "fail", "test_ids": ["tests/t.py::test_x"]})
    env.wave.verify("w1")
    assert env.wave.load("w1")["verify"][-1]["status"] == "fail"
    assert env.wave.passed_heads() == []


def test_open_triage_reads_the_queue_file_and_takes_open_prs_as_members(env, monkeypatch):
    sh("git", "remote", "add", "origin", env.repo, cwd=env.repo)
    sh("git", "checkout", "-q", "-b", "fix/seven", env.base, cwd=env.repo)
    commit(env.repo, {"seven.txt": "7\n"}, "seven")
    sh("git", "checkout", "-q", "main", cwd=env.repo)
    queue = env.tmp / "queue.txt"
    queue.write_text("\n".join(line + " 2026-12-01T00:00Z (dev): queued" for line in [
        "1. [next] add a thing",
        "2. [wait #11] after the PR of item 7",
        "3. [wait #99] after a merged PR",
        "4. [wait 1] after item 1",
        "5. [next] {hold=owner} held",
        "6. [done] finished",
        "7. [next] {pr=#11} has a PR",
        "8. [ask] waiting for an answer",
        "9. [wait 8] after an unanswered question"]) + "\n")
    bin_dir = env.tmp / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\necho '%s'\n" % json.dumps([{"number": 11, "isDraft": True, "headRefOid": "x", "headRefName": "fix/seven",
                                                         "createdAt": "2026-12-01T00:00:00Z", "baseRefName": "main"}]))
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", "%s%s%s" % (bin_dir, os.pathsep, os.environ["PATH"]))
    configure(env, queue_file=str(queue), gh_repo="your-account/your-repo")
    assert env.wave.cmd_open(argparse.Namespace(id="w2", base=None, item=None, pr=None, lane="dev", exclude=None, force=False, dry_run=False)) == 0
    w = env.wave.load("w2")
    assert (w["repo"], w["base"], w["state"]) == ("project-a", env.base, "open")
    assert [(m["branch"], m["pr"], m["items"], m["note"]) for m in w["members"]] == [("fix/seven", 11, ["7"], "existing PR, draft")]
    assert {p["item"]: p["why"] for p in w["pending"]} == {"1": "ready", "3": "wait delivered", "4": "waits on 1", "2": "waits on #11"}


def codex_local(e):
    """codex-local.py loaded from a copy next to its own registry, which it reads at import."""
    d = e.tmp / "cl"
    d.mkdir()
    (d / "codex-local.py").write_text(open(os.path.join(TOOLS, "codex-local.py"), encoding="utf-8").read(), encoding="utf-8")
    (d / "codex-local.repos.json").write_text(json.dumps({"project-a": {
        "home": str(e.tmp / "home"), "launcher": "launcher.sh", "wt_parent": str(e.tmp / "wt"), "gh": "your-account/your-repo", "repo": e.repo}}))
    return load("codex_local_wave_test", str(d / "codex-local.py"))


def test_open_refuses_when_open_prs_are_unreadable(env, monkeypatch):
    queue = env.tmp / "queue.txt"
    queue.write_text("7. [next] {pr=#11} has a PR\n")
    bin_dir = env.tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", "%s%s%s" % (bin_dir, os.pathsep, os.environ["PATH"]))
    configure(env, queue_file=str(queue), gh_repo="your-account/your-repo")
    with pytest.raises(env.wave.Refuse, match="open PRs of your-account/your-repo unreadable"):
        env.wave.cmd_open(argparse.Namespace(id="w3", base=None, item=None, pr=None, lane=None, exclude=None, force=False, dry_run=False))
    assert not os.path.exists(env.wave.wave_path("w3"))


def test_codex_local_run_wave_needs_an_open_wave_of_its_repo_and_its_base(env, capsys):
    make_wave(env)
    cl = codex_local(env)
    other = commit(env.repo, {"x.txt": "x\n"}, "main moved")
    a = argparse.Namespace(wave="w1", repo="project-a", base=other, branch="fix/new", item="9")
    with pytest.raises(SystemExit):
        cl.wave_check(a, {"repo": env.repo})
    assert "not the base" in capsys.readouterr().err
    a.repo = "project-b"
    with pytest.raises(SystemExit):
        cl.wave_check(a, {"repo": env.repo})
    assert "belongs to repo project-a" in capsys.readouterr().err
    a.repo, a.base = "project-a", env.base
    cl.wave_check(a, {"repo": env.repo})
    assert a.wave_base == env.base
    a.task = "t1"
    tdir = env.tmp / "task"
    tdir.mkdir()
    cl.wave_join(a, str(tdir), {"claude_session": "s1"})
    m = env.wave.member(env.wave.load("w1"), "fix/new")
    assert (m["task"], m["owner"], m["items"]) == ("t1", "s1", ["9"])
    assert json.loads((tdir / "run-meta.json").read_text())["wave"] == "w1"


def test_dry_run_refuses_explicitly_when_git_lacks_merge_tree_write_tree(env, monkeypatch):
    monkeypatch.setattr(env.wave, "git_version", lambda: (2, 34))
    with pytest.raises(env.wave.Refuse, match="git >= 2.38") as e:
        env.wave.simulate(env.base, [], {})
    assert e.value.code == 2


def test_verify_result_lives_in_a_private_directory_removed_afterwards(env):
    script = env.tmp / "probe.py"
    script.write_text('import json, os, stat\nr = os.environ["WAVE_RESULT"]\nd = os.path.dirname(r)\n'
                      'json.dump({"dir": d, "mode": stat.S_IMODE(os.stat(d).st_mode)}, open(%r, "w"))\n'
                      'json.dump({"status": "pass"}, open(r, "w"))\n' % str(env.tmp / "probe.json"))
    configure(env, verify={"command": [sys.executable, str(script)], "timeout_s": 60})
    closed_wave(env)
    assert env.wave.verify("w1") == 0
    probe = json.loads((env.tmp / "probe.json").read_text())
    assert probe["mode"] == 0o700 and os.path.basename(probe["dir"]).startswith("wave-") and not os.path.exists(probe["dir"])


def test_rechain_refuses_without_restoring_when_the_member_worktree_changes_midway(env, monkeypatch):
    r = env.repo
    sh("git", "checkout", "-q", "-b", "parent", env.base, cwd=r)
    parent = commit(r, {"p.txt": "p\n"}, "parent")
    sh("git", "checkout", "-q", "-b", "fix/m", env.base, cwd=r)
    head = commit(r, {"base.txt": "member\n"}, "member")
    configure(env, migrations={"dir": "migrations/versions", "rechain": [sys.executable, "-c", "import sys; sys.exit(1)"]})
    real = env.wave.member_git

    def racing(*args, cwd):
        p = real(*args, cwd=cwd)
        if args[0] == "merge":
            with open(os.path.join(cwd, "base.txt"), "w") as f:
                f.write("operator edit\n")
        return p

    monkeypatch.setattr(env.wave, "member_git", racing)
    w = make_wave(env, members=("fix/m",))
    with pytest.raises(env.wave.Refuse, match="changed during the rechain"):
        env.wave.rechain_member(w, w["members"][0], {"head": head}, parent, "parent", [])
    assert open(os.path.join(r, "base.txt")).read() == "operator edit\n"


def test_wave_join_keeps_meta_saved_while_the_member_was_being_added(env, monkeypatch):
    make_wave(env)
    cl = codex_local(env)
    tdir = env.tmp / "task2"
    tdir.mkdir()
    (tdir / "run-meta.json").write_text(json.dumps({"task": "t1"}))

    def slow_add(*args, **kw):
        (tdir / "run-meta.json").write_text(json.dumps({"task": "t1", "patch_applied": "abc"}))
        return real(*args, **kw)

    mod = cl.wave_module()
    real = mod.add_member
    monkeypatch.setattr(mod, "add_member", slow_add)
    monkeypatch.setattr(cl, "wave_module", lambda: mod)
    cl.wave_join(argparse.Namespace(wave="w1", branch="fix/new", task="t1", item=None, wave_base=env.base), str(tdir), {"task": "t1"})
    assert json.loads((tdir / "run-meta.json").read_text()) == {"task": "t1", "patch_applied": "abc", "wave": "w1"}


def test_signal_handlers_are_installed_before_the_wave_join_blocks(env):
    import inspect
    src = inspect.getsource(codex_local(env).cmd_run)
    assert src.index("signal.signal(sig") < src.index("wave_join(a, tdir, meta)")


def test_collect_to_pr_wave_refuses_before_any_push_when_a_member_cannot_publish(env, monkeypatch, capsys):
    closed_wave(env)
    give(env, {"status": "pass"})
    assert env.wave.verify("w1") == 0
    w = env.wave.load("w1")
    w["members"][1]["pr"] = None
    env.wave.save(w)
    calls = env.tmp / "gh-calls"
    stub = env.tmp / "gh"
    stub.write_text("#!/bin/sh\necho \"$@\" >> %s\n" % calls)
    stub.chmod(0o755)
    monkeypatch.setenv("COLLECT_GH", str(stub))
    monkeypatch.setenv("COLLECT_CONFIG", str(env.tmp / "none.json"))
    ctp = load("ctp_wave_test", os.path.join(TOOLS, "collect-to-pr.py"))
    monkeypatch.setattr(sys, "argv", ["collect-to-pr.py", "--repo", "project-a", "--wave", "w1"])
    assert ctp.main() == 3
    err = capsys.readouterr().err
    assert "nothing pushed" in err and "fix/c has no PR and no title and body" in err and "checked out in no worktree" in err
    assert not calls.exists()


def wave_ready_to_publish(env, monkeypatch):
    """A verified wave whose members are checked out in worktrees of a clone whose origin is Owner/Repo."""
    closed_wave(env)
    give(env, {"status": "pass"})
    assert env.wave.verify("w1") == 0
    sh("git", "remote", "add", "origin", "https://github.com/Owner/Repo.git", cwd=env.repo)
    sh("git", "checkout", "-q", "--detach", cwd=env.repo)
    for b in ("fix/a", "fix/c"):
        sh("git", "worktree", "add", "-q", str(env.tmp / b.replace("/", "-")), b, cwd=env.repo)
    stub = env.tmp / "gh"
    stub.write_text("#!/bin/sh\necho '{\"baseRefName\": \"fix/a\"}'\n")
    stub.chmod(0o755)
    monkeypatch.setenv("COLLECT_GH", str(stub))
    monkeypatch.setenv("COLLECT_CONFIG", str(env.tmp / "none.json"))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setattr(sys, "argv", ["collect-to-pr.py", "--repo", "project-a", "--wave", "w1"])
    return load("ctp_wave_publish", os.path.join(TOOLS, "collect-to-pr.py"))


def test_collect_to_pr_wave_skips_the_stack_rule_only_for_in_wave_parents_and_pins_the_repository(env, monkeypatch):
    ctp = wave_ready_to_publish(env, monkeypatch)
    w = env.wave.load("w1")
    w["members"][1]["stacked_on"] = "fix/a"
    env.wave.save(w)
    seen = []
    monkeypatch.setattr(ctp, "publish", lambda sub: seen.append((sub.branch, sub.skip_stack_rule, os.environ.get("GH_REPO"))) or 0)
    assert ctp.main() == 0
    assert seen == [("fix/a", False, "owner/repo"), ("fix/c", True, "owner/repo")]
    assert "GH_REPO" not in os.environ


def test_collect_to_pr_wave_refuses_a_gh_repo_that_is_not_the_members_repository(env, monkeypatch, capsys):
    ctp = wave_ready_to_publish(env, monkeypatch)
    monkeypatch.setenv("GH_REPO", "other/repo")
    seen = []
    monkeypatch.setattr(ctp, "publish", lambda sub: seen.append(sub) or 0)
    assert ctp.main() == 3
    assert "GH_REPO is other/repo, but the members push to owner/repo" in capsys.readouterr().err and not seen


def test_collect_to_pr_wave_member_on_an_open_pr_outside_the_wave_opens_as_its_follow_up(env, monkeypatch, capsys):
    sh("git", "checkout", "-q", "-b", "fix/root", env.base, cwd=env.repo)
    root = commit(env.repo, {"root.txt": "root\n"}, "open PR outside the wave")
    sh("git", "checkout", "-q", "-b", "fix/x", cwd=env.repo)
    x = commit(env.repo, {"x.txt": "x\n"}, "member")
    w = make_wave(env, opened_ago_min=30, closed_ago_min=1, state="closed", members=("fix/x",))
    w["members"][0]["head"] = x
    w["integration"] = {"ref": "refs/waves/w1/integration", "head": x, "order": ["fix/x"]}
    env.wave.save(w)
    give(env, {"status": "pass"})
    assert env.wave.verify("w1") == 0
    bare = env.tmp / "remote" / "Owner" / "Repo.git"
    sh("git", "init", "-q", "--bare", str(bare), cwd=str(env.tmp))
    sh("git", "remote", "add", "origin", str(bare), cwd=env.repo)
    sh("git", "push", "-q", "origin", "main", "fix/root", cwd=env.repo)
    sh("git", "checkout", "-q", "--detach", cwd=env.repo)
    sh("git", "worktree", "add", "-q", str(env.tmp / "fix-x"), "fix/x", cwd=env.repo)
    prs = [{"number": 50, "headRefName": "fix/root", "headRefOid": root, "baseRefName": "main"}]
    stub = env.tmp / "gh"
    stub.write_text("#!/bin/sh\ncase \"$*\" in *--head*) echo '[]' ;; *) echo '%s' ;; esac\n" % json.dumps(prs))
    stub.chmod(0o755)
    (env.tmp / "spec.json").write_text(json.dumps({"fix/x": {"title": "t", "body": "b"}}))
    monkeypatch.setenv("COLLECT_GH", str(stub))
    monkeypatch.setenv("COLLECT_CONFIG", str(env.tmp / "none.json"))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setattr(sys, "argv", ["collect-to-pr.py", "--repo", "project-a", "--wave", "w1", "--spec", str(env.tmp / "spec.json"), "--dry-run"])
    ctp = load("ctp_wave_follow_up", os.path.join(TOOLS, "collect-to-pr.py"))
    assert ctp.main() == 0, capsys.readouterr().err
    assert "single follow-up of #50, opens against fix/root" in capsys.readouterr().out
