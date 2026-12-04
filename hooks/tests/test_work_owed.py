"""Work-owed Stop gate: refuse a stop while the session owns an unmoved item; release only on a state the gate verifies itself."""
import datetime as dt
import importlib.util
import json
import os
import subprocess

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(HERE, "..", "tools")
COORD, S1, S2 = ("aaaaaaaa-0000-0000-0000-000000000002", "11111111-1111-1111-1111-111111111111",
                 "22222222-2222-2222-2222-222222222222")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeSource:
    """Gate-side state of the world: nothing has moved until a test says so."""

    def __init__(self):
        self.prs, self.tips, self.activity = {}, {}, {}

    def pr_state(self, number):
        return self.prs.get(int(number))

    def branch_tip(self, branch):
        return self.tips.get(branch)

    def branch_activity(self, branch):
        return self.activity.get(branch, 0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    conf = {"state_dir": str(tmp_path), "runs_dir": str(tmp_path / "runs"), "fallback_role": "coordinator",
            "routing": {"run": {"default": "lane-1"}, "pr": {"default": "lane-1"}, "branch": {"default": "lane-1"}},
            "gh_queue": {"queue_file": str(tmp_path / "queue.txt"), "clone": str(tmp_path / "repo")}}
    (tmp_path / "config.json").write_text(json.dumps(conf))
    monkeypatch.setenv("WORK_OWED_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "ENFORCE-ON").write_text("")
    (tmp_path / "roles.json").write_text(json.dumps({"roles": {"coordinator": {"session": COORD}, "lane-1": {"session": S1},
                                                                "lane-2": {"session": S2}}}))
    g = load(os.path.join(HERE, "work-owed-guard.py"), "guard_t")
    g._SOURCE[:] = [FakeSource()]
    w = load(os.path.join(TOOLS, "work-owed-watch.py"), "watch_t")
    w._GUARD[:] = [g]
    w._SUP.clear()
    return g, w, tmp_path


def at(hhmm):
    return dt.datetime(2026, 12, 3, int(hhmm[:2]), int(hhmm[3:]), tzinfo=dt.timezone.utc)


def publish(g, now, items):
    g._save(g.cfg()["report"], {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "items": items})


def stop(g, now, sid, active=False):
    return g.stop_reason({"session_id": sid, "stop_hook_active": active}, now=now.timestamp())


def run_dir(tmp, job, **files):
    d = tmp / "runs" / job
    d.mkdir(parents=True)
    for name, text in files.items():
        (d / name).write_text(text if isinstance(text, str) else json.dumps(text))
    return d


def test_a_leftover_with_no_queue_line_refuses_its_owners_stop(env):
    g, w, _ = env
    raw = [{"id": "leftover:tmp/orphan", "kind": "leftover", "leftover": "no-line", "branch": "tmp/orphan", "sha": "a" * 40, "minutes": 346,
            "next": "route it"}]
    items = w.build_items(raw)
    publish(g, at("04:42"), items)
    assert [(i["id"], i["owner"]) for i in items] == [("leftover:tmp/orphan", "coordinator")]
    assert "leftover:tmp/orphan" in stop(g, at("04:42"), COORD)
    assert stop(g, at("04:42"), S1) is None


def source_with(tmp, queue, monkeypatch):
    gq = load(os.path.join(TOOLS, "work_sources", "gh_queue.py"), "gh_queue_t")
    src = gq.Source({"runs_dir": str(tmp / "runs"), "gh_queue": {"queue_file": str(tmp / "queue.txt"), "clone": str(tmp / "repo")}})
    (tmp / "queue.txt").write_text("\n".join(queue))
    return src


def test_a_queue_note_alone_does_not_release_a_stale_pr(env, monkeypatch):
    g, w, tmp = env
    src = source_with(tmp, [], monkeypatch)
    epoch = str(int(at("14:00").timestamp()))
    monkeypatch.setattr(src, "_git", lambda *a, **k: type("R", (), {"stdout": epoch if a[0] == "show" else ""})())
    p = {"number": 101, "headRefName": "fix/x", "headRefOid": "abc1234" + "0" * 33, "createdAt": "2026-12-03T13:00:00Z",
         "baseRefName": "main", "isDraft": True}
    lines = ["25.9. [run] {pr=#101} 2026-12-03T18:50Z (lane-1): land it after the review round, push next"]
    stale = src.stale_prs(at("19:00"), [p], lines)
    assert [(e["pr"], e["minutes"], e["owner_hint"]) for e in stale] == [(101, 300, "lane-1")]
    publish(g, at("19:00"), w.build_items(stale))
    assert "pr:101" in stop(g, at("19:00"), S1)
    publish(g, at("19:00"), w.build_items(src.stale_prs(at("19:05"), [p], lines + ["25.9. [run] {pr=#101} 2026-12-03T19:04Z (lane-1): another note"])))
    assert "pr:101" in stop(g, at("19:06"), S1)


def git_repo(tmp, branches):
    repo = tmp / "repo"
    repo.mkdir()

    def git(*a):
        e = dict(os.environ, GIT_COMMITTER_DATE="2026-12-03T10:00:00Z", GIT_AUTHOR_DATE="2026-12-03T10:00:00Z", GIT_AUTHOR_NAME="t",
                 GIT_AUTHOR_EMAIL="t@t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.invalid")
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *a], check=True, env=e,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    for b in branches:
        git("checkout", "-q", "-B", b, "main")
        git("commit", "-q", "--allow-empty", "-m", b)
    git("checkout", "-q", "main")


def test_a_merged_dependency_revives_a_wait(env, monkeypatch):
    g, w, tmp = env
    git_repo(tmp, ["fix/a", "fix/b"])
    lines = ["1.1. [wait #102] 2026-12-03T11:00Z (lane-1): fix/a lands after #102",
             "1.2. [wait 1.1] 2026-12-03T11:00Z (lane-1): fix/b waits on 1.1"]
    src = source_with(tmp, lines, monkeypatch)
    owed = {i["branch"] for i in src.unpushed_branches(at("20:00"), lines, set())}
    assert owed == {"fix/a"}  # #102 is no longer open; 1.1 is still an open line, so 1.2 holds
    assert ("wait 1.2 unresolved", "branch:fix/b") in src.sup
    done = [lines[0].replace("[wait #102]", "[done]"), lines[1]]
    assert "fix/b" in {i["branch"] for i in src.unpushed_branches(at("20:00"), done, set())}  # 1.1 is done: the wait on it is void
    assert {i["branch"] for i in src.unpushed_branches(at("20:00"), lines, None)} == set()  # open PRs unknown: #102 still holds fix/a
    publish(g, at("20:00"), w.build_items(src.unpushed_branches(at("20:00"), lines, set())))
    assert "branch:fix/a" in stop(g, at("20:00"), S1)


def test_a_branch_with_no_line_is_a_leftover_and_a_line_makes_it_a_branch_item(env, monkeypatch):
    g, w, tmp = env
    git_repo(tmp, ["fix/a"])
    src = source_with(tmp, [], monkeypatch)
    assert [(i["id"], i["kind"]) for i in src.unpushed_branches(at("20:00"), [], set())] == [("branch:fix/a", "leftover")]
    lines = ["1.1. [run] 2026-12-03T11:00Z (lane-1): fix/a is being finished"]
    assert [(i["id"], i["kind"]) for i in src.unpushed_branches(at("20:00"), lines, set())] == [("branch:fix/a", "branch")]


def test_a_later_line_holds_its_branch_only_when_it_cites_a_ruling_that_resolves(env, monkeypatch):
    g, w, tmp = env
    git_repo(tmp, ["fix/a"])
    (tmp / "rulings.json").write_text(json.dumps(["r-1"]))
    src = source_with(tmp, [], monkeypatch)
    src.c["rulings_file"] = str(tmp / "rulings.json")
    bare = ["1.9. [later] 2026-12-04T06:00Z (lane-1): fix/a stays unpushed"]
    assert {i["branch"] for i in src.unpushed_branches(at("20:00"), bare, set())} == {"fix/a"}
    cited = ["1.9. [later] 2026-12-04T06:00Z (lane-1): ruling:r-1; fix/a stays unpushed"]
    assert src.unpushed_branches(at("20:00"), cited, set()) == []
    assert ("deferred by ruling r-1", "branch:fix/a") in src.sup
    unresolved = ["1.9. [later] 2026-12-04T06:00Z (lane-1): ruling:r-2; fix/a stays unpushed"]
    assert {i["branch"] for i in src.unpushed_branches(at("20:00"), unresolved, set())} == {"fix/a"}
    history = ["1.9. [later] 2026-12-04T06:00Z (lane-1): fix/a waits | 2026-12-03: parked by ruling:r-1"]
    assert {i["branch"] for i in src.unpushed_branches(at("20:00"), history, set())} == {"fix/a"}


def test_the_cap_escalates_instead_of_going_silent(env):
    g, w, tmp = env
    run_dir(tmp, "r11", **{"run-meta.json": {"branch": "fix/r11"}, "CLAIMED": S1})
    items = w.build_items([{"id": "run:r11", "kind": "run", "task": "r11", "branch": "fix/r11", "minutes": 30, "next": "collect"}])
    publish(g, at("20:11"), items)
    chain = [stop(g, at("20:11"), S1, active) for active in (False, True, True, True)]
    assert [bool(r) for r in chain] == [True, True, True, False]
    assert stop(g, at("20:13"), S1) and "run:r11" in stop(g, at("20:13"), S1, True)  # the next turn is refused again
    st = {}
    w.stamp_seen(st, items, at("20:15"), healthy=True)
    esc = w.escalations(st, items)
    assert [(e["id"], e["owner"], e["refusals"], e["listed_now"]) for e in esc] == [("run:r11", S1, 5, True)]
    assert esc[0]["first_seen"] == "2026-12-03T20:15:00Z" and esc[0]["last_move"].endswith("(run ended)")
    assert w.escalations(st, []) == [] and [e["id"] for e in w.escalations(st, [], healthy=False)] == ["run:r11"]


def test_the_window_ceiling_ends_stops_even_when_every_stop_reports_a_fresh_turn(env):
    g, w, tmp = env
    run_dir(tmp, "r1", **{"CLAIMED": S1})
    publish(g, at("10:00"), [{"id": "run:r1", "kind": "run", "branch": "fix/r1", "minutes": 30, "next": "collect"}])
    now = at("10:01").timestamp()
    got = [bool(g.stop_reason({"session_id": S1}, now=now + k)) for k in range(g.cfg()["refusal_window_cap"] + 2)]
    assert got == [True] * g.cfg()["refusal_window_cap"] + [False, False]


def test_a_hand_off_moves_the_block_to_the_new_owner_and_is_counted(env):
    g, w, tmp = env
    d = run_dir(tmp, "r1", **{"CLAIMED": S1})
    raw = [{"id": "run:r1", "kind": "run", "task": "r1", "branch": "fix/r1", "minutes": 30, "next": "collect"}]
    items = w.build_items(raw)
    publish(g, at("10:00"), items)
    assert stop(g, at("10:00"), S1) and stop(g, at("10:00"), S2) is None
    (d / "CLAIMED").write_text(S2)
    assert stop(g, at("10:01"), S1) is None and "run:r1" in stop(g, at("10:01"), S2)
    st = {}
    w.stamp_seen(st, items, at("10:00"), healthy=True)
    items = w.build_items(raw)
    w.stamp_seen(st, items, at("10:15"), healthy=True)
    assert (items[0]["owner"], items[0]["handoffs"], items[0]["first_seen"]) == (S2, 1, "2026-12-03T10:00:00Z")


def test_age_is_measured_from_first_seen_and_a_branch_item_is_owed_only_after_the_minimum(env):
    g, w, tmp = env
    raw = [{"id": "branch:fix/a", "kind": "branch", "branch": "fix/a", "sha": "a" * 40, "minutes": 500, "next": "push"}]
    st, items = {}, w.build_items(raw)
    w.stamp_seen(st, items, at("10:00"), healthy=True)
    assert items[0]["age_min"] == 0
    publish(g, at("10:00"), items)
    assert stop(g, at("10:00"), S1) is None  # first seen now: not yet owed
    items = w.build_items(raw)
    w.stamp_seen(st, items, at("11:05"), healthy=True)
    assert items[0]["age_min"] == 65
    publish(g, at("11:05"), items)
    assert "branch:fix/a" in stop(g, at("11:05"), S1)


def pr_item(**kw):
    return dict({"id": "pr:301", "kind": "pr", "pr": 301, "head": "abc1234", "draft": True, "branch": "fix/301", "sha": "a" * 40,
                 "owner_hint": "lane-1", "minutes": 200, "next": "land it"}, **kw)


@pytest.mark.parametrize("move,released", [
    ("commit", True), ("push", True), ("merged", True), ("closed", True), ("ready", True), ("new-head", True),
    ("branch-deleted", True), ("run-started", True), ("queue-note", False), ("ledger-line", False), ("same-state", False),
    ("unknown-read", False)])
def test_each_release_path_is_a_state_the_gate_verifies_itself(env, move, released):
    g, w, tmp = env
    src = g._SOURCE[0]
    now = at("12:00")
    publish(g, now - dt.timedelta(minutes=5), [pr_item()])
    assert stop(g, now, S1)
    later = now + dt.timedelta(minutes=1)
    state = {"state": "OPEN", "isDraft": True, "headRefOid": "abc1234" + "0" * 33}
    if move in ("commit", "push"):
        src.activity["fix/301"] = int(later.timestamp())
    elif move in ("merged", "closed"):
        state["state"] = move.upper()
    elif move == "ready":
        state["isDraft"] = False
    elif move == "new-head":
        state["headRefOid"] = "f" * 40
    elif move == "branch-deleted":
        src.tips["fix/301"] = ""
    elif move == "run-started":
        run_dir(tmp, "301-r2", **{"run-meta.json": {"branch": "fix/301"}})
    if move != "unknown-read":
        src.prs[301] = state
    assert (stop(g, later, S1) is None) is released


def test_a_busy_root_is_not_released_by_its_own_commits(env):
    g, w, tmp = env
    g._SOURCE[0].activity.update({"fix/302": int(at("12:30").timestamp()), "fix/303": int(at("12:30").timestamp())})
    busy = pr_item(id="pr:302", pr=302, branch="fix/302", busy=True)
    publish(g, at("12:00"), [busy, pr_item(id="pr:303", pr=303, branch="fix/303")])
    reason = stop(g, at("12:31"), S1)
    assert "pr:302" in reason and "pr:303" not in reason


def test_unarmed_gate_only_logs_and_hold_pauses_it(env):
    g, w, tmp = env
    publish(g, at("12:00"), [pr_item()])
    os.remove(tmp / "ENFORCE-ON")
    assert stop(g, at("12:00"), S1) is None
    assert "would-refuse session=%s items=pr:301" % S1 in open(tmp / "guard.log").read()
    (tmp / "ENFORCE-ON").write_text("")
    assert stop(g, at("12:00"), S1)
    (tmp / "HOLD").write_text("")
    assert stop(g, at("12:00"), S1) is None


def test_an_item_whose_owner_has_no_live_session_falls_to_the_coordinator(env):
    g, w, tmp = env
    (tmp / "roles.json").write_text(json.dumps({"roles": {"coordinator": {"session": COORD}}}))
    publish(g, at("12:00"), [pr_item()])
    assert stop(g, at("12:00"), S1) is None and "pr:301" in stop(g, at("12:00"), COORD)


def test_every_hiding_rule_and_guard_exception_is_listed_as_suppressed(env, monkeypatch):
    g, w, tmp = env
    os.remove(tmp / "ENFORCE-ON")
    monkeypatch.setattr(g, "owned_items", lambda sid, now: 1 / 0)
    assert stop(g, at("12:00"), S1) is None
    st = {"armed": True}
    w.gate_suppressions(st, [{"id": "branch:b", "kind": "branch", "age_min": 5}])
    rules = [s["rule"] for s in w._SUP]
    assert "ENFORCE-ON removed since the last pass" in rules and "ENFORCE-ON absent: the gate only logs what it would refuse" in rules
    assert "branch or leftover younger than branch_min_age_min" in rules and any(r.startswith("guard exception in enforce") for r in rules)
    w._SUP.clear()
    w.gate_suppressions(st, [])
    assert not any(s["rule"].startswith("guard exception") for s in w._SUP)  # each exception is listed once


def test_a_pass_writes_items_suppressed_and_escalations_and_a_failed_collector_is_listed(env):
    g, w, tmp = env

    class Src:
        def collect(self, now):
            return {"items": [{"id": "wait:q1", "kind": "wait", "minutes": None, "branch": "", "next": "answer"}],
                    "suppressed": [("wait 1.1 unresolved", "branch:fix/b")], "failed": ["stale PR check"]}
    doc = w.run(at("09:00"), Src())
    assert [(i["id"], i["owner"]) for i in doc["items"]] == [("wait:q1", "coordinator")]
    rules = [s["rule"] for s in doc["suppressed"]]
    assert "wait 1.1 unresolved" in rules and "collector failed: its items are missing this pass" in rules
    assert doc["escalations"] == [] and json.load(open(g.cfg()["report"]))["at"] == "2026-12-03T09:00:00Z"


def test_writing_a_queue_line_for_a_leftover_does_not_release_it_or_reset_its_age(env, monkeypatch):
    g, w, tmp = env
    git_repo(tmp, ["fix/a"])
    src = source_with(tmp, [], monkeypatch)
    src.open_prs = lambda: set()
    passes = {}
    for hhmm in ("18:00", "19:05"):
        passes[hhmm] = w.run(at(hhmm), src)["items"]
    assert [(i["id"], i["owner"], i["age_min"]) for i in passes["19:05"]] == [("branch:fix/a", "coordinator", 65)]
    assert stop(g, at("19:05"), COORD)
    (tmp / "queue.txt").write_text("1.1. [run] 2026-12-03T19:08Z (lane-1): fix/a is being finished")
    item = w.run(at("19:10"), src)["items"][0]
    assert (item["id"], item["kind"], item["first_seen"], item["age_min"], item["owner"]) == ("branch:fix/a", "branch", "2026-12-03T18:00:00Z", 70, "lane-1")
    assert stop(g, at("19:10"), S1) and stop(g, at("19:10"), COORD) is None


def test_zero_open_prs_is_a_known_state_and_a_failed_gh_read_is_not(env, monkeypatch):
    g, w, tmp = env
    git_repo(tmp, ["fix/a"])
    lines = ["1.1. [wait #102] 2026-12-03T11:00Z (lane-1): fix/a lands after #102"]
    src = source_with(tmp, lines, monkeypatch)
    real = src._run
    gh = {"out": "[]", "rc": 0}
    monkeypatch.setattr(src, "_run", lambda argv, t=30: type("R", (), {"stdout": gh["out"], "returncode": gh["rc"]})() if argv[0] == "gh" else real(argv, t))
    got = src.collect(at("20:00"))
    assert got["failed"] == [] and [i["id"] for i in got["items"]] == ["branch:fix/a"]  # #102 is not open: the wait is void
    src._prs, gh["rc"] = "unread", 1
    got = src.collect(at("20:00"))
    assert got["failed"] == ["open PR read"] and got["items"] == []  # unknown: the wait on #102 still holds
