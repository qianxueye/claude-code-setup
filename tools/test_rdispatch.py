"""Unit tests for rdispatch.py: checks, ladder and receipt with a fake provider and a fake clock; no node is contacted."""
import argparse
import importlib.util
import json
import os
import re
import shutil
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rd = load("rdispatch_under_test", os.path.join(HERE, "rdispatch.py"))

GOOD = ("diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n"
        "@@ -1,2 +1,3 @@\n def test_a():\n+    assert 1\n-    pass\n+    pass\n")
OUTSIDE = GOOD + ("diff --git a/src/core.py b/src/core.py\n--- a/src/core.py\n+++ b/src/core.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n")
FAIL_LOG = "collected 3 items\n=== short test summary info ===\nFAILED tests/test_x.py::test_a - assert 41 == 42\n1 failed in 0.21s\n"


class Clock:
    def __init__(self):
        self.t = 1_765_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeProvider(rd.Provider):
    """Each launch consumes the next scripted outcome."""
    name = "fake"

    def __init__(self, outcomes, clock, unavailable=()):
        self.outcomes, self.clock, self.unavailable = list(outcomes), clock, set(unavailable)
        self.launches, self.aborts, self.finished, self.bodies, self.seeds = [], [], [], [], []
        self.busy = set()
        self.health = None

    def available(self, model, now):
        return (model not in self.unavailable), "scripted unavailable"

    def nodes(self, repo):
        return [(n, 1) for n in ("n1", "n2", "n3") if n not in self.busy and not (self.health and self.health.cooling(n))]

    def run_files(self, h, names):
        report = '{"changed": [], "red": [], "green": {"cmd": "", "passed": 0, "failed": 0}, "pins_to_rerecord": [], "not_done": []}'
        return {n: h["o"].get("report", report) if n == "report.json" else None for n in names}

    def launch(self, att, node, body, verify_cmd, seed):
        o = self.outcomes.pop(0)
        self.launches.append((att["model"], node))
        self.bodies.append(body)
        self.seeds.append(seed)
        if o.get("launch_infra"):
            raise rd.InfraError(o["launch_infra"], node, "scripted", reusable=o.get("reusable", False))
        return {"o": o, "polls": 0, "gated": None, "aborted": None, "node": node, "logdir": None}

    def poll(self, h):
        o = h["o"]
        h["polls"] += 1
        steps = min(h["polls"] * 10, o.get("steps", 10))
        if h["aborted"]:
            return {"phase": "exited", "steps": steps, "exit_code": 143, "exit_line": "exit=143"}
        if o.get("hang") or h["polls"] < o.get("running_polls", 2):
            return {"phase": "running", "steps": steps, "idle_s": o.get("idle_s")}
        if o.get("exit_code", 0) != 0:
            return {"phase": "exited", "steps": steps, "exit_code": o["exit_code"], "exit_line": "exit=%s" % o["exit_code"]}
        if h["gated"] is None:
            return {"phase": "gate", "steps": steps}
        return {"phase": "exited", "steps": steps, "exit_code": 0, "exit_line": "exit=0"}

    def abort(self, h, reason):
        self.aborts.append(reason)
        h["aborted"] = reason

    def fetch_patch(self, h):
        p = h["o"].get("patch", GOOD)
        if h.get("verified") and h["o"].get("change_during_verify"):
            p += "+drift\n"
        return p.encode()

    def gate(self, h, go):
        h["gated"] = go

    def verify_result(self, h):
        h["verified"] = True
        if h["gated"] != "verify":
            return None, ""
        return h["o"].get("verify_rc", 0), h["o"].get("verify_log", "1 passed")

    def integrity(self, h):
        return not h["o"].get("tamper")

    def exit_class(self, h, p):
        code = p.get("exit_code")
        return None if code == 0 else {70: "env", 124: "stall"}.get(code, "api")

    def usage(self, h):
        return {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50, "reasoning_output_tokens": 10}

    def finish(self, h, accepted, apply, reason):
        self.finished.append((accepted, reason))
        if accepted and apply and h["o"].get("apply_fail"):
            return "apply failed: worktree is dirty"
        return "applied to /wt" if accepted and apply else "retired"


def lv(*entries, share=None):
    out = {"entries": [dict(zip(("provider", "model", "effort", "role"), e if len(e) == 4 else ("fake",) + e + ("fallback",))) for e in entries]}
    if share:
        out["share"] = share
    return out


def fake_levels():
    return {"L1": lv(("fake", "q1", "none", "primary")), "L2": lv(("fake", "flash", "none", "primary")),
            "L3": lv(("fake", "flash", "high", "primary"), ("sol", "high")),
            "L4": lv(("fake", "sol", "xhigh", "primary")), "L5": lv(("fake", "astra", "high", "primary"))}


def make(tmp_path, outcomes, levels=None, unavailable=(), **lim):
    clock = Clock()
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["levels"] = levels or fake_levels()
    cfg["limits"].update(lim)
    prov = FakeProvider(outcomes, clock, unavailable)
    d = rd.Dispatcher(cfg, {"fake": prov}, clock=clock, sleep=clock.sleep)
    prov.health = d.health
    return d, prov, cfg


def spec(cfg, **kw):
    s = {"goal": "Add a regression test", "verify_cmd": "pytest -q tests/test_x.py", "allowed_write_paths": ["tests/"],
         "base": "origin/main", "branch": "test/x", "difficulty": 3, "difficulty_reason": "plain edit", "repo": "r"}
    s.update(kw)
    return rd.validate_spec(s, cfg)


def resolve(_spec):
    return "a" * 40, "/repo", []


# ---------------------------------------------------------------- whitelist and size

def test_path_whitelist_exact_dir_and_glob():
    assert rd.path_allowed("tests/test_x.py", ["tests/"])
    assert rd.path_allowed("src/a.py", ["src/a.py"])
    assert rd.path_allowed("src/pkg/mod_test.py", ["src/*/mod_*.py"])
    assert not rd.path_allowed("tests2/test_x.py", ["tests/"])
    assert not rd.path_allowed("src/a.pyc", ["src/a.py"])


def test_check_patch_refuses_outside_paths_and_rename_sources():
    c = rd.check_patch(OUTSIDE, ["tests/"], 800)
    assert (c["ok"], c["reason"], c["outside"]) == (False, "path_violation", ["src/core.py"])
    ren = "diff --git a/src/old.py b/tests/new.py\nsimilarity index 100%\nrename from src/old.py\nrename to tests/new.py\n"
    c = rd.check_patch(ren, ["tests/"], 800)
    assert c["reason"] == "path_violation" and c["outside"] == ["src/old.py"]
    assert rd.path_allowed("tests/a/b.py", ["tests/a"]) and not rd.path_allowed("tests/ab.py", ["tests/a"])


def test_diff_cap_counts_hunk_lines_only():
    removed_dashes = ("diff --git a/tests/a.py b/tests/a.py\n--- a/tests/a.py\n+++ b/tests/a.py\n@@ -1,2 +1,1 @@\n"
                      "--- not a header\n+++ not a header either\n")
    c = rd.check_patch(removed_dashes, ["tests/"], 800)
    assert (c["add"], c["del"], c["size"]) == (1, 1, 2)
    big = "diff --git a/tests/b.py b/tests/b.py\n@@ -0,0 +1,5 @@\n" + "+x\n" * 5
    assert rd.check_patch(big, ["tests/"], 4)["reason"] == "diff_cap"
    assert rd.check_patch(big, ["tests/"], 5)["ok"]
    assert rd.check_patch("", ["tests/"], 5)["reason"] == "empty"


# ---------------------------------------------------------------- spec

D = {"difficulty": 3, "difficulty_reason": "plain edit"}


def test_spec_without_verify_or_paths_is_refused(tmp_path):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    with pytest.raises(rd.Refuse, match="verify_cmd"):
        rd.validate_spec(dict(D, **{"goal": "g", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}), cfg)
    with pytest.raises(rd.Refuse, match="allowed_write_paths"):
        rd.validate_spec(dict(D, **{"goal": "g", "verify_cmd": "true", "base": "b", "branch": "c"}), cfg)
    with pytest.raises(rd.Refuse, match="allows everything"):
        rd.validate_spec(dict(D, **{"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["**"], "base": "b", "branch": "c"}), cfg)
    with pytest.raises(rd.Refuse, match="「」"):
        rd.validate_spec(dict(D, **{"goal": "按「裁决」", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}), cfg)
    with pytest.raises(rd.Refuse, match="spec.apply"):
        rd.validate_spec(dict(D, **{"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c", "repo": "r",
                          "apply": "false"}), cfg)
    with pytest.raises(rd.Refuse, match="spec.repo is required"):
        rd.validate_spec(dict(D, **{"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}), cfg)


# ---------------------------------------------------------------- verify exit codes

def test_verify_rc_zero_is_accepted_and_applied(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 0}])
    st = d.run(spec(cfg), resolve)
    assert st["status"] == "accepted"
    assert prov.finished == [(True, "accepted")]
    assert st["attempts"][0]["verify_rc"] == 0


def test_verify_nonzero_gets_a_repair_round_seeded_with_the_failed_patch(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 1, "verify_log": FAIL_LOG}, {"verify_rc": 0}])
    st = d.run(spec(cfg), resolve)
    assert st["status"] == "accepted"
    assert [m for m, _ in prov.launches] == ["flash", "flash"]
    assert prov.seeds[1] == GOOD.encode()
    assert "## Repair round 1" in prov.bodies[1] and "assert 41 == 42" in prov.bodies[1]


def test_missed_gate_is_infra_not_a_verify_failure(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": None}, {"verify_rc": 0}])

    real = prov.verify_result
    calls = []

    def no_verify_once(h):
        calls.append(1)
        if len(calls) == 1:
            h["verified"] = True
            return None, ""
        return real(h)
    prov.verify_result = no_verify_once
    st = d.run(spec(cfg), resolve)
    assert st["attempts"][0]["outcome"] == "infra" and st["attempts"][0]["reason"] == "gate"


def test_tree_change_during_verify_and_tamper_are_refused(tmp_path):
    d, prov, cfg = make(tmp_path, [{"change_during_verify": True}, {"tamper": True}], max_rungs=2, repair_rounds=0)
    st = d.run(spec(cfg), resolve)
    assert [a["reason"] for a in st["attempts"]] == ["tree_changed", "tamper"]
    assert st["status"] == "handback"


# ---------------------------------------------------------------- fingerprint and ladder

def test_same_fingerprint_twice_stops_repairs_and_moves_up(tmp_path):
    log2 = FAIL_LOG.replace("41", "17").replace("0.21", "0.35")
    d, prov, cfg = make(tmp_path, [{"verify_rc": 1, "verify_log": FAIL_LOG}, {"verify_rc": 1, "verify_log": log2}, {"verify_rc": 0}])
    st = d.run(spec(cfg), resolve)
    assert [m for m, _ in prov.launches] == ["flash", "flash", "sol"]
    assert st["attempts"][1]["note"].startswith("same error fingerprint")
    assert st["status"] == "accepted"


def test_slim_package_lifts_difficulty_one_to_level_three_and_refactor_to_four(tmp_path):
    d, prov, cfg = make(tmp_path, [{"patch": OUTSIDE}] * 3)
    s = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["tests/"], "base": "b", "branch": "c", "repo": "r", "difficulty": 1,
         "difficulty_reason": "mechanical edit"}
    sl = rd.validate_spec(dict(s, package="slim", steps=["drop the duplicate case"]), cfg)
    st = d.run(sl, resolve)
    assert st["level"] == {"requested": 1, "effective": 3, "review_round": None, "share": False}
    assert [a["tier"] for a in st["attempts"]] == ["L3", "L4", "L5"] and st["status"] == "handback"
    assert [e["tier"] for e in d.ladder(rd.validate_spec(dict(s, package="refactor", steps=["move x"]), cfg), 0.0)[0]] == ["L4", "L5"]
    for bad in (dict(s, package="slim"), dict(s, package="nope", steps=["x"])):
        with pytest.raises(rd.Refuse):
            rd.validate_spec(bad, cfg)


def test_ladder_alternate_then_astra_then_handback_with_hint(tmp_path):
    d, prov, cfg = make(tmp_path, [{"patch": OUTSIDE}, {"patch": OUTSIDE}, {"patch": ""}])
    st = d.run(spec(cfg), resolve)
    assert [m for m, _ in prov.launches] == ["flash", "sol", "astra"]
    assert st["status"] == "handback"
    assert len(prov.finished) == 3 and all(not acc for acc, _ in prov.finished)
    hint = prov.bodies[1].split("## Note from an earlier attempt\n")[1].splitlines()[0]
    assert len(hint) <= 150 and "path_violation" in hint and "src/core.py" in hint
    t = [json.loads(l) for l in open(os.path.join(cfg["state_dir"], "telemetry.jsonl"))]
    assert t[-1]["status"] == "handback" and t[-1]["escalated"] is True
    assert {"task_id", "level", "model", "effort", "node", "status", "escalated", "tokens", "wall_time"} <= set(t[-1])


def test_max_rungs_caps_the_ladder(tmp_path):
    d, prov, cfg = make(tmp_path, [{"patch": OUTSIDE}])
    st = d.run(spec(cfg, max_rungs=1), resolve)
    assert len(prov.launches) == 1 and st["status"] == "handback"


def test_unavailable_model_is_skipped_not_failed(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 0}], unavailable={"flash"})
    st = d.run(spec(cfg), resolve)
    assert [m for m, _ in prov.launches] == ["sol"] and st["status"] == "accepted"
    assert any("flash" in s for s in st["skipped"])


def test_infra_moves_node_without_escalating(tmp_path):
    d, prov, cfg = make(tmp_path, [{"launch_infra": "down"}, {"exit_code": 70}, {"verify_rc": 0}])
    st = d.run(spec(cfg), resolve)
    assert st["status"] == "accepted"
    assert prov.launches == [("flash", "n1"), ("flash", "n2"), ("flash", "n3")]
    health = json.load(open(os.path.join(cfg["state_dir"], "node-health.json")))
    assert health["n1"]["fails"] == 1 and health["n2"]["fails"] == 1 and health["n3"]["fails"] == 0
    assert health["n1"]["cooldown_until"] > d.clock()


def test_infra_exhausted_goes_lateral_in_the_same_tier(tmp_path):
    d, prov, cfg = make(tmp_path, [{"launch_infra": "down"}] * 2 + [{"verify_rc": 0}], infra_retries=1)
    st = d.run(spec(cfg), resolve)
    assert [m for m, _ in prov.launches] == ["flash", "flash", "sol"] and st["status"] == "accepted"
    assert {a["tier"] for a in st["attempts"]} == {"L3"}


def test_max_turns_passed_before_the_gate_is_not_verified(tmp_path):
    d, prov, cfg = make(tmp_path, [{"steps": 40}], max_rungs=1)
    st = d.run(spec(cfg, max_turns=15), resolve)
    assert prov.aborts == ["max_turns"] and st["attempts"][0]["reason"] == "max_turns" and st["status"] == "handback"


def test_a_silent_worker_is_aborted_as_a_stall_and_resent(tmp_path):
    d, prov, cfg = make(tmp_path, [{"hang": True, "steps": 3, "idle_s": 2701}, {"verify_rc": 0}])
    st = d.run(spec(cfg), resolve)
    assert prov.aborts == ["idle"] and len(prov.launches) == 2 and st["status"] == "accepted"


def test_apply_failure_after_verify_is_a_handback_that_keeps_the_patch(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 0, "apply_fail": True}])
    st = d.run(spec(cfg), resolve)
    assert st["status"] == "handback" and "apply failed" in st["reason"] and st["reason"].endswith("accepted.patch")


def test_max_turns_aborts_the_worker_and_a_spec_time_limit_is_refused(tmp_path):
    d, prov, cfg = make(tmp_path, [{"hang": True, "steps": 999}], max_rungs=1)
    st = d.run(spec(cfg, max_turns=50), resolve)
    assert prov.aborts == ["max_turns"] and [a["reason"] for a in st["attempts"]] == ["max_turns"]
    with pytest.raises(rd.Refuse):
        d.run(spec(cfg, timeout_sec=100), resolve)


# ---------------------------------------------------------------- receipt and errors

def test_receipt_is_truncated(tmp_path):
    many = "".join("diff --git a/tests/t%d.py b/tests/t%d.py\n@@ -0,0 +1,3 @@\n+%s\n+b\n+c\n" % (i, i, "x" * 400) for i in range(30))
    d, prov, cfg = make(tmp_path, [{"patch": many, "verify_log": "\n".join("line %d" % i for i in range(500))}],
                        receipt_lines=25, line_chars=120)
    st = d.run(spec(cfg), resolve)
    lines = st["receipt"].splitlines()
    assert st["status"] == "accepted" and len(lines) <= 25 and max(map(len, lines)) <= 120
    assert lines[0].startswith("rdispatch d") and "ACCEPTED" in lines[0]


def test_receipt_without_apply_points_at_the_patch(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 0}])
    st = d.run(spec(cfg, apply=False), resolve)
    assert st["status"] == "accepted" and '"seed_dispatch": "%s"' % st["id"] in st["receipt"] and "codex-local.py commit" not in st["receipt"]


def test_launch_timeout_without_ssh_errors_is_busy_not_down():
    assert rd.launch_failure_kind(124, "item-gate: missing --item\nhost n1 has 2 of 2 Codex runs; waiting") == "busy"
    assert rd.launch_failure_kind(124, "cannot reach host n1") == "down"
    assert rd.launch_failure_kind(2, "error: another `codex-local.py run` held /t/.slots.lock.n1 for 1050 s") == "busy"
    assert rd.launch_failure_kind(2, "error: 3 deepinfra runs active on n1 (limit 3) after waiting 1200s: a, b, c; next: retry later") == "busy"
    assert rd.launch_failure_kind(2, "error: 3 local Codex runs active (limit 3): a; next: wait") == "busy"
    assert rd.launch_failure_kind(2, "unknown model x") is None


def test_launch_that_starts_no_run_leaves_its_record_for_the_retry(tmp_path, monkeypatch):
    writes, existing = [], {}

    class Rec:
        def get_record(self, con, rid):
            return existing.get(rid)

        def task_put(self, con, rid, *a, **k):
            writes.append(("put", rid))
            existing[rid] = {"record_id": rid}

    class Con:
        def close(self):
            pass

    class CL:
        RECORDS_PY = "records.py"

        def task_paths(self, repo, task):
            return {"repo": str(tmp_path)}, str(tmp_path / task), str(tmp_path / ("task-%s.md" % task))

        def task_rid(self, repo, task):
            return "task-%s-%s" % (repo, task)

        def records_store(self):
            return Rec(), Con()

        def load_meta(self, tdir):
            return {}

        def host_cfg(self, node):
            return {"ssh": node}

    def run(cmd, **k):
        writes.append(("update", cmd[3]))
        return argparse.Namespace(returncode=0)

    class Popen:
        def __init__(self, cmd, **k):
            writes.append(("launch", cmd[3]))

        def wait(self, timeout=None):
            return 124

    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    prov = rd.CodexProvider(cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), lambda att: str(tmp_path))
    prov._cl = CL()
    monkeypatch.setattr(rd, "branch_worktree", lambda path, branch: "")
    monkeypatch.setattr(rd, "run_flags", lambda: frozenset())
    monkeypatch.setattr(rd.subprocess, "run", run)
    monkeypatch.setattr(rd.subprocess, "Popen", Popen)
    att = {"dispatch": "d1", "n": 1, "task": "t-a1", "repo": "r", "branch": "b", "base_sha": "a" * 40, "model": "m", "effort": "high"}
    with pytest.raises(rd.InfraError) as e:
        prov.launch(att, "n1", "body", "true", None)
    assert e.value.reusable and e.value.kind == "busy"
    with pytest.raises(rd.InfraError):
        prov.launch(dict(att, n=2, reuse=True), "n2", "body", "true", None)
    with pytest.raises(rd.Refuse):
        prov.launch(dict(att, n=3), "n3", "body", "true", None)
    assert writes == [("put", "task-r-t-a1"), ("launch", "t-a1"), ("update", "task-r-t-a1"), ("launch", "t-a1")]


class StartedCL:
    """codex-local stand-in whose launch always reaches a started run."""
    RECORDS_PY = "records.py"

    def __init__(self, tmp_path):
        self.tmp = tmp_path

    def host_cfg(self, node):
        return {"ssh": node}

    def task_paths(self, repo, task):
        return {"repo": str(self.tmp)}, str(self.tmp / task), str(self.tmp / ("task-%s.md" % task))

    def task_rid(self, repo, task):
        return "task-%s-%s" % (repo, task)

    def records_store(self):
        rec = argparse.Namespace(get_record=lambda con, rid: None, task_put=lambda *a, **k: None)
        return rec, argparse.Namespace(close=lambda: None)

    def load_meta(self, tdir):
        return {"remote_dir": "/r/t-a1", "pid": 7, "gate_dir": "/r/.rdispatch"}


def test_launch_past_its_deadline_is_not_killed_once_the_run_is_being_started(tmp_path, monkeypatch):
    events = []

    class Popen:
        def __init__(self, cmd, **k):
            self.waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits < 3:
                events.append("waited")
                raise rd.subprocess.TimeoutExpired("codex-local", timeout)
            return 0

        def kill(self):
            events.append("killed")

    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["limits"]["launch_timeout_sec"] = 0
    prov = rd.CodexProvider(cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), lambda att: str(tmp_path))
    prov._cl = StartedCL(tmp_path)
    monkeypatch.setattr(rd, "branch_worktree", lambda path, branch: "")
    monkeypatch.setattr(rd, "run_flags", lambda: frozenset())
    monkeypatch.setattr(rd.subprocess, "Popen", Popen)
    att = {"dispatch": "d1", "n": 1, "task": "t-a1", "repo": "r", "branch": "b", "base_sha": "a" * 40, "model": "m", "effort": "high"}
    h = prov.launch(att, "n1", "body", "true", None)
    assert h["rdir"] == "/r/t-a1" and events == ["waited", "waited"]


def test_launch_passes_the_queue_item_and_destination(tmp_path, monkeypatch):
    cmds = []
    monkeypatch.setattr(rd, "branch_worktree", lambda path, branch: "")
    monkeypatch.setattr(rd, "run_flags", lambda: frozenset())
    monkeypatch.setattr(rd.subprocess, "Popen", lambda cmd, **k: cmds.append(cmd) or argparse.Namespace(wait=lambda timeout=None: 0))
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    prov = rd.CodexProvider(cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), lambda att: str(tmp_path))
    prov._cl = StartedCL(tmp_path)
    att = {"dispatch": "d1", "n": 1, "task": "t-a1", "repo": "r", "branch": "b", "base_sha": "a" * 40, "model": "m", "effort": "high",
           "item": "25.1", "dest": "#12"}
    prov.launch(att, "n1", "body", "true", None)
    assert cmds[0][cmds[0].index("--item"):][:4] == ["--item", "25.1", "--dest", "#12"]



def codex_prov(tmp_path, cl):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    prov = rd.CodexProvider(cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), lambda att: str(tmp_path))
    prov._cl = cl
    return prov


def test_item_and_dest_need_a_codex_local_that_accepts_them(tmp_path, monkeypatch):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    s = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c", "repo": "r", "item": "25.1", **D}
    monkeypatch.setattr(rd, "_RUN_FLAGS", [frozenset({"--wave"})])
    with pytest.raises(rd.Refuse, match="--item"):
        rd.validate_spec(s, cfg)
    monkeypatch.setattr(rd, "_RUN_FLAGS", [frozenset({"--item", "--dest"})])
    assert rd.validate_spec(s, cfg)["item"] == "25.1"


def test_finish_applies_only_the_verified_patch_and_reports_a_failed_retire(tmp_path, monkeypatch):
    calls = []

    def run(cmd, stdout=None, **k):
        calls.append(cmd)
        stdout.write(b"codex-local.py: error: invalid choice: 'retire'\n")
        return argparse.Namespace(returncode=0 if cmd[2] == "report" else 2)
    monkeypatch.setattr(rd.subprocess, "run", run)
    prov = codex_prov(tmp_path, argparse.Namespace(load_meta=lambda tdir: {"patch_applied": "other", "wt": "/wt"}))
    monkeypatch.setattr(prov, "_ssh", lambda h, script, **k: None)
    h = {"gate": "/g/t", "task": "t", "repo": "r", "tdir": str(tmp_path), "logdir": str(tmp_path), "digest": "d" * 64}
    assert prov.finish(h, True, True, "accepted").startswith("apply failed")
    assert calls[0][calls[0].index("--expect-sha256") + 1] == "d" * 64
    assert prov.finish(h, False, False, "verify").startswith("retire failed")


def test_nodes_lists_only_hosts_with_a_free_slot(tmp_path):
    cl = argparse.Namespace(
        enabled_hosts=lambda: {"full": {"max_runs": 1, "work_root": "w"}, "free": {"max_runs": 2, "work_root": "w"}},
        remote_path=lambda root, home: "/w", probe_script=lambda h, specs, scan=None: "",
        ssh_run=lambda h, *a, **k: argparse.Namespace(returncode=0), ssh_text=lambda r: "",
        parse_probe=lambda text: {"runs": {"/w/a": {"alive": True, "exit": ""}}, "ps": [], "home": "/h"},
        foreign_codex=lambda ps, root: [], live_slot_classes=lambda name, live: {d: "codex" for d in live})
    assert codex_prov(tmp_path, cl).nodes("r") == [("free", 1)]


def test_pi_slots_are_counted_per_provider_apart_from_codex(tmp_path):
    runs = {"/w/c1": {"alive": True, "exit": ""}, "/w/c2": {"alive": True, "exit": ""}}
    runs.update({"/w/d%d" % i: {"alive": True, "exit": ""} for i in range(3)})
    cls = {d: "deepseek" if "/d" in d else "codex" for d in runs}
    cl = argparse.Namespace(
        enabled_hosts=lambda: {"n": {"max_runs": 2, "work_root": "w", "pi": "pi"}}, remote_path=lambda root, home: "/w",
        probe_script=lambda h, specs, scan=None: "", ssh_run=lambda h, *a, **k: argparse.Namespace(returncode=0), ssh_text=lambda r: "",
        parse_probe=lambda text: {"runs": runs, "ps": [], "home": "/h"}, foreign_codex=lambda ps, root: [],
        live_slot_classes=lambda name, live: {d: cls[d] for d in live})
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    for name in ("deepseek", "p03qwen"):
        cfg["providers"][name] = dict(cfg["providers"].get(name) or {}, slots_per_node=3, nodes=["n"], host_flag_by_repo={})
    health = rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0)

    def prov(name):
        p = rd.PiProvider(name, cfg, health, lambda att: str(tmp_path))
        p._cl = cl
        return p
    assert prov("deepseek").nodes("r") == []
    assert prov("p03qwen").nodes("r") == [("n", 3)]
    assert codex_prov(tmp_path, cl).nodes("r") == []
    runs.pop("/w/c2")
    assert codex_prov(tmp_path, cl).nodes("r") == [("n", 1)]


def test_reap_skips_runs_of_other_dispatches_and_keeps_a_failed_reap_open(tmp_path, monkeypatch):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["state_dir"] = str(tmp_path / "state")
    aborts = []

    class Prov:
        cl = argparse.Namespace(task_paths=lambda repo, task: ({}, str(tmp_path / task), ""),
                                load_meta=lambda tdir: {"remote_dir": "/r/t-a1", "pid": 5, "host": "n1"})

        def abort(self, h, reason):
            aborts.append(h["rdir"])
            raise RuntimeError("node down")
    monkeypatch.setattr(rd, "make_dispatcher", lambda c: rd.Dispatcher(c, {"codex": Prov()}))
    for did, attempts in (("d1", [{"remote": {"rdir": "/r/t-a1", "pid": 5}}]), ("d2", [])):
        os.makedirs(os.path.join(cfg["state_dir"], "runs", did, "a1"))
        rd.atomic_json(os.path.join(cfg["state_dir"], "runs", did, "state.json"),
                       {"id": did, "task": "t", "spec": {"repo": "r"}, "status": "running", "pid": 999999, "attempts": attempts})
    rd.cmd_reap(argparse.Namespace(id=None), cfg)
    st = {s["id"]: s for s in rd.states(cfg)}
    assert aborts == ["/r/t-a1"] and st["d1"]["status"] == "running"
    assert st["d2"]["status"] == "orphaned" and "another dispatch" in st["d2"]["reason"]

def test_ladder_reuses_the_task_name_after_a_launch_that_started_no_run(tmp_path):
    d, prov, cfg = make(tmp_path, [{"launch_infra": "busy", "reusable": True}, {"verify_rc": 0}])
    st = d.run(spec(cfg, task="t"), resolve)
    assert st["status"] == "accepted" and [a["task"] for a in st["attempts"]] == ["t-a1", "t-a1"]


def test_compressed_error_and_fingerprint():
    err = rd.compress_error(FAIL_LOG * 50, 600)
    assert len(err) <= 600 and "assert 41 == 42" in err
    assert rd.fingerprint("FAILED t.py::a - assert 1 == 2 at 0x7f3a") == rd.fingerprint("FAILED t.py::a - assert 3 == 4 at 0x8888")
    assert rd.fingerprint("FAILED t.py::a") != rd.fingerprint("FAILED t.py::b")
    assert len(rd.negative_hint("m", "verify", "x" * 500, 150)) == 150


# ---------------------------------------------------------------- providers and overlap

def test_deepseek_rung_is_skipped_and_peak_window(tmp_path):
    peak = {"weekdays": [0, 1, 2, 3, 4], "ranges": ["01:00-04:00", "06:00-10:00"]}
    monday_0230 = 1765157400  # 2025-12-08 01:30 UTC is a Monday; +1 h
    assert rd.in_peak(monday_0230, peak)
    assert not rd.in_peak(monday_0230 + 3 * 3600, peak)  # 04:30
    assert not rd.in_peak(monday_0230 - 2 * 86400, peak)  # Saturday
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["levels"] = {"L3": lv(("deepseek", "deepseek-flash", "high", "primary"), ("codex", "sol", "high", "fallback")),
                     "L4": lv(("codex", "sol", "xhigh", "primary"))}
    d = rd.Dispatcher(cfg, {"codex": FakeProvider([], Clock())})
    d.providers["deepseek"] = rd.PiProvider("deepseek", cfg, d.health, lambda att: str(tmp_path))
    cfg["providers"]["deepseek"]["enabled"] = True
    s = dict(D, goal="g", verify_cmd="true", allowed_write_paths=["tests/"], base="b", branch="c", repo="r")
    out, skipped = d.ladder(rd.validate_spec(s, cfg), monday_0230)
    assert [(e["model"], e["effort"]) for e in out] == [("sol", "high"), ("sol", "xhigh")] and skipped == ["deepseek deepseek-flash: deepseek peak window (UTC)"]


def routing_cfg(tmp_path):
    """A config file with the providers and levels these routing tests need."""
    e = lambda p, m, ef, r: {"provider": p, "model": m, "effort": ef, "role": r}
    peak = {"weekdays": [0, 1, 2, 3, 4], "ranges": ["01:00-04:00", "06:00-10:00"]}
    tun = {"enabled": True, "nodes": ["n"], "slots_per_node": 3, "tunnel": {"target": "127.0.0.1:9"}, "pi_models": {"models": []}}
    conf = {"levels": {"L1": {"entries": [e("p03qwen", "q", "none", "primary"), e("winqwen", "q", "none", "fallback"), e("codex", "c", "medium", "fallback")]},
                       "L3": {"entries": [e("deepinfra", "d", "high", "primary"), e("deepseek", "ds", "high", "fallback"), e("codex", "c", "high", "fallback")]}},
            "providers": {"codex": {"nodes": ["n"]}, "deepseek": {"enabled": True, "nodes": ["n"], "peak_utc": peak, "pi_models": {"models": []}},
                          "deepinfra": {"enabled": True, "nodes": ["n"], "pi_models": {"baseUrl": "https://api.deepinfra.com/v1/openai", "models": []}},
                          "p03qwen": dict(tun), "winqwen": dict(tun)}}
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(conf))
    return rd.load_config(str(path))


def real_level_three(tmp_path, now, monkeypatch, deepinfra=True):
    monkeypatch.setattr(rd, "run_flags", lambda: frozenset({"--engine", "--slot-limit"}))
    cfg = routing_cfg(tmp_path)
    cfg["state_dir"] = str(tmp_path / "state")
    d = rd.Dispatcher(cfg, {"codex": FakeProvider([], Clock())})
    for n in ("deepinfra", "deepseek"):
        d.providers[n] = rd.PiProvider(n, cfg, d.health, lambda att: str(tmp_path))
        cfg["providers"][n]["enabled"] = n != "deepinfra" or deepinfra
    out, skipped = d.ladder(spec(cfg, difficulty=3), now)
    return [(e["provider"], e["effort"]) for e in out], skipped


def test_deepinfra_leads_level_three_and_has_no_peak_window(tmp_path, monkeypatch):
    monday_0230 = 1765157400  # inside the DeepSeek peak window
    off_peak = monday_0230 + 3 * 3600
    assert real_level_three(tmp_path, off_peak, monkeypatch)[0][:2] == [("deepinfra", "high"), ("deepseek", "high")]
    out, skipped = real_level_three(tmp_path, monday_0230, monkeypatch)
    assert out[0] == ("deepinfra", "high") and ("deepseek", "high") not in out and any("deepseek" in s and "peak" in s for s in skipped)


def test_level_three_falls_to_deepseek_when_deepinfra_is_unavailable(tmp_path, monkeypatch):
    out, skipped = real_level_three(tmp_path, 1765157400 + 3 * 3600, monkeypatch, deepinfra=False)
    assert out[0] == ("deepseek", "high") and any("deepinfra" in s for s in skipped)


def test_tunnel_less_pi_provider_ships_its_models_file_at_launch_and_removes_it_at_finish(tmp_path, monkeypatch):
    sent = []
    cl = argparse.Namespace(
        host_cfg=lambda node: {"work_root": "w", "ssh": "n"}, remote_path=lambda root, home: "/w", dq=lambda x: x, ssh_err=lambda r: "",
        ssh_run=lambda h, cmd, data=b"", timeout=0: sent.append((cmd, data)) or argparse.Namespace(returncode=0))
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    models = {"api": "openai-completions", "baseUrl": "https://api.deepinfra.com/v1/openai", "apiKey": "none", "models": []}
    cfg["providers"]["x"] = {"enabled": True, "pi_models": models}
    p = rd.PiProvider("x", cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), lambda att: str(tmp_path))
    p._cl = cl
    monkeypatch.setattr(rd.CodexProvider, "launch", lambda self, *a: {"launched": True})
    monkeypatch.setattr(rd.CodexProvider, "finish", lambda self, *a: "done")
    assert p.launch({"task": "t1", "repo": "r"}, "n", "b", "v", None) == {"launched": True}
    assert "/w/.rdispatch/t1.pi-models.json" in sent[0][0] and json.loads(sent[0][1]) == {"providers": {"x": models}}
    assert p.finish({"task": "t1", "gate": "/g/t1", "host": {"ssh": "n"}}, True, True, "ok") == "done"
    assert sent[1][0] == "bash -s" and b"rm -f /g/t1.pi-models.json" in sent[1][1]


def test_concurrent_tunnel_launches_each_use_their_own_remote_port(tmp_path, monkeypatch):
    sent, ports = [], iter(range(40100, 40200))

    class FakeSsh:
        def __init__(self, argv, stdout=None, **kw):
            self.argv = argv
            stdout.write(("Allocated port %d for remote forward to x\n" % next(ports)).encode() if "127.0.0.1:0:127.0.0.1:9" in argv[argv.index("-R") + 1] else b"")

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, t=None):
            pass
    cl = argparse.Namespace(
        SSH_OPTS=[], host_cfg=lambda node: {"work_root": "w", "ssh": "n"}, remote_path=lambda root, home: "/w", dq=lambda x: x, ssh_err=lambda r: "",
        ssh_text=lambda r: r.stdout,
        ssh_run=lambda h, cmd, data=b"", timeout=0: sent.append((cmd, data)) or argparse.Namespace(returncode=0, stdout="200"))
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["providers"]["x"] = {"enabled": True, "tunnel": {"target": "127.0.0.1:9"}, "pi_models": {"models": []}}

    def logdir(att):
        os.makedirs(str(tmp_path / att["task"]), exist_ok=True)
        return str(tmp_path / att["task"])
    p = rd.PiProvider("x", cfg, rd.Health(str(tmp_path / "h.json"), cfg["limits"], lambda: 0.0), logdir)
    p._cl = cl
    monkeypatch.setattr(rd.subprocess, "Popen", FakeSsh)
    monkeypatch.setattr(rd.CodexProvider, "launch", lambda self, *a: {})
    for task in ("t1", "t2"):
        p.launch({"task": task, "repo": "r"}, "n", "b", "v", None)
    probes = [re.search(r":(\d+)/slots", c).group(1) for c, _ in sent if "/slots" in c]
    urls = [json.loads(d)["providers"]["x"]["baseUrl"] for c, d in sent if d]
    assert probes == ["40100", "40101"] and urls == ["http://127.0.0.1:40100/v1", "http://127.0.0.1:40101/v1"]


def test_overlap_detects_shared_paths():
    assert rd.paths_overlap(["tests/"], ["tests/test_x.py"])
    assert rd.paths_overlap(["src/*.py"], ["src/a.py"])
    assert not rd.paths_overlap(["tests/a/"], ["tests/b/"])
    assert rd.paths_overlap(["tests/a"], ["tests/a/b.py"]) and not rd.paths_overlap(["tests/a"], ["tests/ab.py"])
    assert rd.paths_overlap(["src/test_*.py"], ["src/*_api.py"]) and not rd.paths_overlap(["src/*.py"], ["tests/*.py"])


# ---------------------------------------------------------------- engine flags

def test_codex_local_verify_gate_lines_only_with_the_flag(tmp_path):
    shutil.copy(os.path.join(HERE, "codex-local.py"), tmp_path / "codex-local.py")
    (tmp_path / "codex-local.repos.json").write_text(json.dumps({"other": {
        "home": str(tmp_path), "launcher": "generic-impl.sh", "repo": None, "wt_parent": str(tmp_path), "gh": "q/<repo>", "triage_root": str(tmp_path)}}))
    cl = load("codex_local_under_test", str(tmp_path / "codex-local.py"))
    h = {"work_root": "~/codex-work/codex-local-runs", "env": {}, "path_prefix": [], "writable_roots": [], "stall_watch": "~/w.py",
         "codex": "~/codex", "os": "linux"}
    base = dict(task="t1", repo="other", model="m", effort="high", host="n1", stall_sec=None, web=False)
    plain = cl.run_script(h, argparse.Namespace(**base), "/home/u", "/home/u/codex-work/codex-local-runs/t1", "r")
    gated = cl.run_script(h, argparse.Namespace(**base, verify_file="/x/verify.sh", verify_timeout=60, verify_gate_sec=30),
                          "/home/u", "/home/u/codex-work/codex-local-runs/t1", "r")
    assert ".rdispatch" not in plain
    g = "/home/u/codex-work/codex-local-runs/.rdispatch/t1"
    assert ('[ -f %s.verify.sh ]' % g) in gated and ("%s.go" % g) in gated and "seq 30" in gated
    assert gated.index(".verify-rc") < gated.index("exit-status")
    block = "\n".join(cl.verify_gate_lines(h, argparse.Namespace(**base, verify_timeout=60, verify_gate_sec=30), "/home/u",
                                           "/home/u/codex-work/codex-local-runs/t1/src/r")) + "\n"
    assert block in gated and gated.replace(block, "") == plain


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------- difficulty routing

def routed(tmp_path, outcomes, levels, unavailable=(), **lim):
    d, prov, cfg = make(tmp_path, outcomes, levels=levels, unavailable=unavailable, **lim)
    return d, prov, cfg


def sol_levels(share=None):
    return {"L1": lv(("fake", "q1", "none", "primary")),
            "L2": lv(("fake", "ds", "none", "primary"), ("qw", "none"), ("sol", "medium")),
            "L3": lv(("fake", "ds", "high", "primary"), ("sol", "high")),
            "L4": lv(("fake", "sol", "xhigh", "primary"), ("astra", "high"), share=share),
            "L5": lv(("fake", "astra", "high", "primary"))}


def test_spec_needs_difficulty_and_refuses_pool(tmp_path):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    base = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["tests/"], "base": "b", "branch": "c", "repo": "r"}
    with pytest.raises(rd.Refuse, match="spec.difficulty"):
        rd.validate_spec(base, cfg)
    with pytest.raises(rd.Refuse, match="spec.difficulty"):
        rd.validate_spec(dict(base, pool="standard", **D), cfg)
    for bad in (dict(D, difficulty=0), dict(D, difficulty=6), dict(D, difficulty=True), dict(D, difficulty_reason=" "), {"difficulty": 3}):
        with pytest.raises(rd.Refuse, match="spec.difficulty"):
            rd.validate_spec(dict(base, **bad), cfg)
    with pytest.raises(rd.Refuse, match="review_round"):
        rd.validate_spec(dict(base, review_round=-1, **D), cfg)


def test_level_three_in_the_peak_window_starts_on_sol_high(tmp_path):
    d, prov, cfg = routed(tmp_path, [{"verify_rc": 0}], sol_levels(), unavailable={"ds"})
    st = d.run(spec(cfg), resolve)
    assert [m for m, _ in prov.launches] == ["sol"] and st["attempts"][0]["effort"] == "high" and st["attempts"][0]["tier"] == "L3"


def test_level_three_model_failure_goes_to_sol_xhigh_not_sol_high(tmp_path):
    d, prov, cfg = routed(tmp_path, [{"patch": OUTSIDE}, {"verify_rc": 0}], sol_levels())
    st = d.run(spec(cfg), resolve)
    assert [(a["model"], a["effort"], a["tier"]) for a in st["attempts"]] == [("ds", "high", "L3"), ("sol", "xhigh", "L4")]
    assert st["status"] == "accepted"


def test_level_two_infra_moves_laterally_to_the_second_entry(tmp_path):
    d, prov, cfg = routed(tmp_path, [{"launch_infra": "down"}, {"verify_rc": 0}], sol_levels(), infra_retries=0)
    st = d.run(spec(cfg, difficulty=2), resolve)
    assert [(a["model"], a["tier"]) for a in st["attempts"]] == [("ds", "L2"), ("qw", "L2")] and st["status"] == "accepted"


def test_level_one_starts_on_winqwen_when_p03qwen_is_at_capacity(tmp_path):
    cfg = routing_cfg(tmp_path)
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["limits"].update(no_capacity_wait_sec=0, infra_retries=0)
    clock = Clock()
    p03, win = FakeProvider([], clock), FakeProvider([{"verify_rc": 0}], clock)
    p03.busy = {"n1", "n2", "n3"}
    d = rd.Dispatcher(cfg, {"p03qwen": p03, "winqwen": win}, clock=clock, sleep=clock.sleep)
    p03.health = win.health = d.health
    st = d.run(spec(cfg, difficulty=1), resolve)
    assert [(a["provider"], a["tier"]) for a in st["attempts"]] == [("p03qwen", "L1"), ("winqwen", "L1")]
    assert st["attempts"][0]["reason"] == "no_capacity" and st["status"] == "accepted" and not p03.launches and len(win.launches) == 1


def test_review_round_lifts_the_level(tmp_path):
    cfg = make(tmp_path, [], levels=sol_levels())[2]
    assert spec(cfg, difficulty=2, review_round=4)["effective_level"] == 5
    assert spec(cfg, difficulty=2, review_round=2)["effective_level"] == 4
    assert spec(cfg, difficulty=5, review_round=3)["effective_level"] == 5
    assert spec(cfg, difficulty=2, review_round=3)["effective_level"] == 5
    assert spec(cfg, difficulty=3, review_round=43, design_record="task-atc-x-design")["effective_level"] == 3
    assert spec(cfg, difficulty=2, review_round=1)["effective_level"] == 2
    d = make(tmp_path, [{"verify_rc": 0}], levels=sol_levels())[0]
    out, _ = d.ladder(spec(cfg, difficulty=2, review_round=4), 0.0)
    assert [(e["model"], e["tier"]) for e in out] == [("astra", "L5")]


def test_design_record_must_name_a_task_record(tmp_path):
    cfg = make(tmp_path, [], levels=sol_levels())[2]
    with pytest.raises(rd.Refuse):
        spec(cfg, difficulty=3, review_round=5, design_record="see the brief")


def test_level_four_share_depends_on_the_task_name_hash(tmp_path):
    share = {"provider": "fake", "model": "ds", "effort": "high", "fraction": 0.2}
    d, prov, cfg = routed(tmp_path, [], sol_levels(share))
    h = lambda n: int(__import__("hashlib").sha256(n.encode()).hexdigest()[:8], 16) / 0xffffffff  # noqa: E731
    inside = next(n for n in ("t%d" % i for i in range(500)) if h(n) < 0.2)
    outside = next(n for n in ("t%d" % i for i in range(500)) if h(n) >= 0.2)
    s_in, s_out = spec(cfg, difficulty=4, task=inside), spec(cfg, difficulty=4, task=outside)
    assert [(e["model"], e["effort"]) for e in d.ladder(s_in, 0.0)[0]] == [("ds", "high"), ("sol", "xhigh"), ("astra", "high")]
    assert [(e["model"], e["effort"]) for e in d.ladder(s_out, 0.0)[0]] == [("sol", "xhigh"), ("astra", "high")]
    d2, prov2, _ = routed(tmp_path, [{"verify_rc": 0}], sol_levels(share))
    assert d2.run(s_in, resolve)["level"]["share"] is True


def test_trial_provider_spec_still_runs_its_rungs_first(tmp_path):
    d, prov, cfg = routed(tmp_path, [{"verify_rc": 0}], sol_levels())
    cfg["providers"]["trial"] = {"rungs": [{"model": "t1", "effort": "none"}]}
    d.providers["trial"] = prov
    s = spec(cfg, provider="trial")
    out, _ = d.ladder(s, 0.0)
    assert [(e["model"], e["tier"]) for e in out][:2] == [("t1", "trial"), ("ds", "L3")]
    assert d.run(s, resolve)["attempts"][0]["model"] == "t1"


def test_level_four_model_failure_continues_with_astra_shared_with_level_five(tmp_path):
    d, prov, cfg = routed(tmp_path, [{"patch": OUTSIDE}, {"verify_rc": 0}], sol_levels())
    st = d.run(spec(cfg, difficulty=4), resolve)
    assert [(a["model"], a["effort"]) for a in st["attempts"]] == [("sol", "xhigh"), ("astra", "high")] and st["status"] == "accepted"


def test_level_one_model_failure_continues_with_the_level_two_primary_not_sol_medium(tmp_path):
    levels = dict(sol_levels(), L1=lv(("fake", "q1", "none", "primary"), ("ds", "none"), ("luna", "medium")),
                  L2=lv(("fake", "ds", "none", "primary"), ("q1", "none"), ("sol", "medium")))
    d, prov, cfg = routed(tmp_path, [{"patch": OUTSIDE}, {"verify_rc": 0}], levels)
    st = d.run(spec(cfg, difficulty=1), resolve)
    assert [a["model"] for a in st["attempts"]] == ["q1", "ds"] and st["status"] == "accepted"


def test_node_slots_range_follows_load(monkeypatch):
    pc = {"slots_per_node": 3, "node_slots": {"m": [1, 2]}}
    monkeypatch.setattr(rd.os, "cpu_count", lambda: 10)
    monkeypatch.setattr(rd.os, "getloadavg", lambda: (7.9, 0, 0))
    assert rd.ranged_slots(pc, "m") == 2
    monkeypatch.setattr(rd.os, "getloadavg", lambda: (8.0, 0, 0))
    assert rd.ranged_slots(pc, "m") == 1
    assert rd.ranged_slots(pc, "other") is None
    prov = rd.PiProvider.__new__(rd.PiProvider)
    prov.pcfg = pc
    assert prov.slot_limit({"max_runs": 9}, "m") == 1 and prov.slot_limit({"max_runs": 9}, "other") == 3


def test_infra_with_no_same_tier_peer_moves_up_a_level(tmp_path):
    levels = {"L3": lv(("fake", "ds", "high", "primary")), "L4": lv(("fake", "sol", "xhigh", "primary"))}
    d, prov, cfg = routed(tmp_path, [{"launch_infra": "down"}, {"verify_rc": 0}], levels, infra_retries=0)
    st = d.run(spec(cfg), resolve)
    assert [(a["model"], a["tier"]) for a in st["attempts"]] == [("ds", "L3"), ("sol", "L4")] and st["status"] == "accepted"


def test_a_node_at_or_above_its_core_count_is_skipped():
    assert rd.load_full("HOME /x\nLOADCORES 58.1 10\nPS\n") and rd.load_full("LOADCORES 10.0 10")
    assert not rd.load_full("LOADCORES 0.12 16") and not rd.load_full("LOADCORES  \n") and not rd.load_full("")
