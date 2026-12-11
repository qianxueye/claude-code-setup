"""Unit tests for rdispatch.py: checks, ladder and receipt with a fake provider and a fake clock; no node is contacted."""
import argparse
import importlib.util
import json
import os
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
            return {"phase": "running", "steps": steps}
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

    def run_files(self, h, names):
        report = '{"changed": [], "red": [], "green": {"cmd": "", "passed": 0, "failed": 0}, "pins_to_rerecord": [], "not_done": []}'
        return {n: h["o"].get("report", report) if n == "report.json" else None for n in names}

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


def make(tmp_path, outcomes, pools=None, unavailable=(), **lim):
    clock = Clock()
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    cfg["state_dir"] = str(tmp_path / "state")
    cfg["pools"] = pools or {"standard": [{"provider": "fake", "model": "flash", "effort": "high"},
                                          {"provider": "fake", "model": "sol", "effort": "high"}],
                             "astra": [{"provider": "fake", "model": "astra", "effort": "xhigh"}]}
    cfg["limits"].update(lim)
    prov = FakeProvider(outcomes, clock, unavailable)
    d = rd.Dispatcher(cfg, {"fake": prov}, clock=clock, sleep=clock.sleep)
    prov.health = d.health
    return d, prov, cfg


def spec(cfg, **kw):
    s = {"goal": "Add a regression test", "verify_cmd": "pytest -q tests/test_x.py", "allowed_write_paths": ["tests/"],
         "base": "origin/main", "branch": "test/x", "pool": "standard", "repo": "r"}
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

def test_spec_without_verify_or_paths_is_refused(tmp_path):
    cfg = rd.load_config(os.path.join(str(tmp_path), "absent.json"))
    with pytest.raises(rd.Refuse, match="verify_cmd"):
        rd.validate_spec({"goal": "g", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}, cfg)
    with pytest.raises(rd.Refuse, match="allowed_write_paths"):
        rd.validate_spec({"goal": "g", "verify_cmd": "true", "base": "b", "branch": "c"}, cfg)
    with pytest.raises(rd.Refuse, match="allows everything"):
        rd.validate_spec({"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["**"], "base": "b", "branch": "c"}, cfg)
    with pytest.raises(rd.Refuse, match="「」"):
        rd.validate_spec({"goal": "按「裁决」", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}, cfg)
    with pytest.raises(rd.Refuse, match="spec.apply"):
        rd.validate_spec({"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c", "repo": "r",
                          "apply": "false"}, cfg)
    with pytest.raises(rd.Refuse, match="spec.repo is required"):
        rd.validate_spec({"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c"}, cfg)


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


def test_slim_package_stays_on_sol_and_refactor_runs_on_its_own_pool(tmp_path):
    d, prov, cfg = make(tmp_path, [{"patch": OUTSIDE}] * 3,
                        pools={"standard": [{"provider": "fake", "model": "sol", "effort": "high"}],
                               "slim": [{"provider": "fake", "model": "sol", "effort": "xhigh"},
                                        {"provider": "fake", "model": "sol", "effort": "high"}],
                               "refactor": [{"provider": "fake", "model": "terra", "effort": "xhigh"}],
                               "astra": [{"provider": "fake", "model": "astra", "effort": "xhigh"}]})
    s = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["tests/"], "base": "b", "branch": "c", "repo": "r"}
    st = d.run(rd.validate_spec(dict(s, package="slim", steps=["drop the duplicate case"]), cfg), resolve)
    assert [m for m, _ in prov.launches] == ["sol", "sol"] and st["status"] == "handback"
    assert [a["effort"] for a in st["attempts"]] == ["xhigh", "high"]
    assert [e["model"] for e in d.ladder(rd.validate_spec(dict(s, package="refactor", steps=["move x"]), cfg), 0.0)[0]] == ["terra"]
    for bad in (dict(s, package="slim", steps=["x"], pool="astra"), dict(s, package="slim")):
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
    assert {"task_id", "pool", "model", "effort", "node", "status", "escalated", "tokens", "wall_time"} <= set(t[-1])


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
    assert not any(a.get("tier") == "heavy" for a in st["attempts"])


def test_max_turns_passed_before_the_gate_is_not_verified(tmp_path):
    d, prov, cfg = make(tmp_path, [{"steps": 40}], max_rungs=1)
    st = d.run(spec(cfg, max_turns=15), resolve)
    assert prov.aborts == ["max_turns"] and st["attempts"][0]["reason"] == "max_turns" and st["status"] == "handback"


def test_apply_failure_after_verify_is_a_handback_that_keeps_the_patch(tmp_path):
    d, prov, cfg = make(tmp_path, [{"verify_rc": 0, "apply_fail": True}])
    st = d.run(spec(cfg), resolve)
    assert st["status"] == "handback" and "apply failed" in st["reason"] and st["reason"].endswith("accepted.patch")


def test_timeout_and_max_turns_abort_the_worker(tmp_path):
    d, prov, cfg = make(tmp_path, [{"hang": True, "steps": 5}, {"hang": True, "steps": 999}], max_rungs=2)
    st = d.run(spec(cfg, timeout_sec=100, max_turns=50), resolve)
    assert prov.aborts == ["timeout", "max_turns"]
    assert [a["reason"] for a in st["attempts"]] == ["timeout", "max_turns"]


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
    s = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["a"], "base": "b", "branch": "c", "repo": "r", "item": "25.1"}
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
        foreign_codex=lambda ps, root: [])
    assert codex_prov(tmp_path, cl).nodes("r") == [("free", 1)]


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
                       {"id": did, "task": "t", "spec": {"repo": "r", "pool": "standard"}, "status": "running", "pid": 999999, "attempts": attempts})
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
    d, _, cfg = make(tmp_path, [], pools={"standard": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "high"},
                                                    {"provider": "fake", "model": "sol", "effort": "high"}],
                                         "astra": [{"provider": "fake", "model": "astra", "effort": "xhigh"}]})
    s = {"goal": "g", "verify_cmd": "true", "allowed_write_paths": ["tests/"], "base": "b", "branch": "c", "repo": "r"}
    out, skipped = d.ladder(rd.validate_spec(s, cfg), monday_0230)
    assert [e["model"] for e in out] == ["sol", "astra"] and skipped == ["deepseek deepseek-flash: provider deepseek not configured"]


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
