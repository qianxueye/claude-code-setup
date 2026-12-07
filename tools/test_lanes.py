"""lane-register and lane-wind-down: registration, preserved roles, title parsing, dry-run plan."""
import datetime as dt
import importlib.util
import io
import json
import os

TOOLS = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(TOOLS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reg, wind, usage = load("lane-register"), load("lane-wind-down"), load("usage-threshold-warn")
NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)


def roles_of(sd):
    with open(os.path.join(sd, "roles.json")) as f:
        return json.load(f)["roles"]


def test_title_parsing():
    assert reg.role_from_title("Project lane: ops-watch (nodes and CI)") == "ops-watch"
    assert reg.role_from_title("LANE: collector-2 (host split)") == "collector-2"
    assert reg.role_from_title("plain session") == ""
    assert reg.role_from_title("lane: codex-manager (Codex 派发 / Codex dispatch)") == "codex-manager"


def test_register_from_env_keeps_other_roles(tmp_path):
    sd = str(tmp_path)
    (tmp_path / "roles.json").write_text(json.dumps({"roles": {"closeout": {"session": "s-old", "at": 1}}}))
    rc = reg.main(["--state-dir", sd], env={"LANE_ROLE": "ops-watch", "CLAUDE_CODE_SESSION_ID": "s-new"}, stdin=io.StringIO(""))
    assert rc == 0
    roles = roles_of(sd)
    assert roles["closeout"] == {"session": "s-old", "at": 1}
    assert roles["ops-watch"]["session"] == "s-new"


def test_register_from_title_and_hook_input(tmp_path):
    tr = tmp_path / "t.jsonl"
    tr.write_text(json.dumps({"type": "user"}) + "\n" + json.dumps({"type": "custom-title", "customTitle": "lane: collector (finished runs)"}) + "\n")
    hook = json.dumps({"session_id": "s-hook", "transcript_path": str(tr)})
    assert reg.main(["--state-dir", str(tmp_path)], env={}, stdin=io.StringIO(hook)) == 0
    assert roles_of(str(tmp_path))["collector"]["session"] == "s-hook"


def test_reregister_replaces_only_that_role(tmp_path):
    for sid in ("s1", "s2"):
        reg.main(["--state-dir", str(tmp_path), "--role", "closeout", "--session", sid], env={}, stdin=io.StringIO(""))
    reg.main(["--state-dir", str(tmp_path), "--role", "collector", "--session", "s3"], env={}, stdin=io.StringIO(""))
    roles = roles_of(str(tmp_path))
    assert roles["closeout"]["session"] == "s2" and roles["collector"]["session"] == "s3"
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".roles.")]


def test_unreadable_roles_file_is_never_overwritten(tmp_path):
    (tmp_path / "roles.json").write_text("{not json")
    rc = reg.main(["--state-dir", str(tmp_path), "--role", "closeout", "--session", "s"], env={}, stdin=io.StringIO(""))
    assert rc == 2 and (tmp_path / "roles.json").read_text() == "{not json"


def test_ordinary_session_does_not_load_the_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(reg, "guard_cfg", lambda: (_ for _ in ()).throw(AssertionError("guard loaded")))
    assert reg.main([], env={"CLAUDE_CODE_SESSION_ID": "s"}, stdin=io.StringIO("")) == 0


def test_ordinary_session_registers_nothing(tmp_path):
    assert reg.main(["--state-dir", str(tmp_path)], env={"CLAUDE_CODE_SESSION_ID": "s"}, stdin=io.StringIO("")) == 0
    assert not (tmp_path / "roles.json").exists()


def test_unregistered_roles_listed(tmp_path, capsys, monkeypatch):
    other = tmp_path / "elsewhere"
    other.mkdir()
    cfg = {"state_dir": str(other), "routing": {"pr": {"rules": [{"match": ["x"], "role": "ops-watch"}], "default": "closeout"}}}
    (tmp_path / "guard.json").write_text(json.dumps(cfg))
    monkeypatch.setenv("WORK_OWED_CONFIG", str(tmp_path / "guard.json"))
    (other / "roles.json").write_text(json.dumps({"roles": {"closeout": {"session": "s"}}}))
    assert reg.main(["--check"], env={}, stdin=io.StringIO("")) == 1
    out = capsys.readouterr().out
    assert "unregistered role: ops-watch" in out and "unregistered role: coordinator" in out


def test_invalid_registry_shape_is_never_overwritten(tmp_path):
    for text in ('{"roles": [{"session": "s1"}]}', '[1, 2]'):
        (tmp_path / "roles.json").write_text(text)
        rc = reg.main(["--state-dir", str(tmp_path), "--role", "closeout", "--session", "s"], env={}, stdin=io.StringIO(""))
        assert rc == 2 and (tmp_path / "roles.json").read_text() == text


def test_explicit_role_skips_transcript_io(tmp_path, monkeypatch):
    def boom(path):
        raise AssertionError("transcript read")
    monkeypatch.setattr(reg, "title_from_transcript", boom)
    hook = json.dumps({"session_id": "s", "transcript_path": "/x"})
    assert reg.main(["--state-dir", str(tmp_path)], env={"LANE_ROLE": "closeout"}, stdin=io.StringIO(hook)) == 0


def test_title_marker_needs_word_boundary():
    assert reg.role_from_title("Control plane: closeout checklist") == ""


def point_guard_at(tmp_path, monkeypatch, fallback="coordinator"):
    (tmp_path / "config.json").write_text(json.dumps({"state_dir": str(tmp_path), "fallback_role": fallback}))
    monkeypatch.setenv("WORK_OWED_CONFIG", str(tmp_path / "config.json"))


def test_wind_down_dry_run_writes_nothing(tmp_path, capsys, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    (tmp_path / "roles.json").write_text(json.dumps({"roles": {"closeout": {"session": "s1"}, "old-alias": {"session": "s1"},
                                                                 "coordinator": {"session": "c"}, "boss-alias": {"session": "c"}}}))
    (tmp_path / "report.json").write_text(json.dumps({"at": "2026-01-01T11:50:00Z", "items": [
        {"id": "run:r1", "owner": "collector", "age_min": 30, "next": "collect"}]}))
    before = sorted(os.listdir(tmp_path))
    assert wind.main(["--dry-run", "--cron", "board-tick"], now=NOW) == 0
    out = capsys.readouterr().out
    assert "cancel recurring cron: board-tick" in out and "closeout, old-alias (session s1)" in out
    assert "closeout, old-alias (session s1): archive after it reports clear" in out
    assert out.count("session s1") == 2 and "session c)" not in out
    assert "run:r1 owner=collector" in out and "nothing was written" in out
    assert sorted(os.listdir(tmp_path)) == before


def test_unreadable_registry_is_unknown_not_empty(tmp_path, capsys, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    (tmp_path / "roles.json").write_text("{bad")
    wind.main([], now=NOW)
    out = capsys.readouterr().out
    assert "RECIPIENTS UNKNOWN" in out and "nothing to message" not in out


def test_incomplete_fresh_report_is_unknown(tmp_path, capsys, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    (tmp_path / "report.json").write_text(json.dumps({"at": "2026-01-01T11:55:00Z", "items": [], "suppressed": [
        {"rule": "collector failed: its items are missing this pass", "item": "pr"}]}))
    wind.main([], now=NOW)
    out = capsys.readouterr().out
    assert "collector failed (pr)" in out and "nothing owed" not in out


def test_apply_refuses_to_overwrite_resume_file(tmp_path, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    target = tmp_path / "resume.txt"
    target.write_text("my notes")
    assert wind.main(["--apply", "--resume-file", str(target)], now=NOW) == 2
    assert target.read_text() == "my notes"
    assert wind.main(["--apply", "--overwrite", "--resume-file", str(target)], now=NOW) == 0
    assert "Chain order" in target.read_text()


def test_usage_shapes_and_invalid_values(tmp_path, capsys, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    for body, want in (({"rate_limits": {"seven_day": {"used_percentage": 86.5}}}, "AT OR ABOVE"),
                       ({"seven_day": {"used_percentage": 10}}, "below"),
                       ({"rate_limits": {"seven_day": {"used_percentage": "unknown"}}}, "weekly usage UNKNOWN"),
                       ({"rate_limits": {"seven_day": {"used_percentage": float("nan")}}}, "weekly usage UNKNOWN")):
        f = tmp_path / "rate.json"
        f.write_text(json.dumps(body))
        assert wind.main(["--rate-file", str(f), "--warn-at", "85"], now=NOW) == 0
        assert want in [l for l in capsys.readouterr().out.splitlines() if l.startswith("weekly usage")][0]


def test_wind_down_missing_report_is_unknown_not_empty():
    items, note = wind.owed({}, NOW)
    assert items == [] and "UNKNOWN" in note


def test_wind_down_apply_writes_resume_file(tmp_path, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    target = tmp_path / "resume.txt"
    wind.main(["--apply", "--resume-file", str(target)], now=NOW)
    assert "Chain order" in target.read_text()


def test_usage_threshold(tmp_path, capsys):
    f = tmp_path / "rate.json"
    f.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": 86.5}}}))
    assert usage.main(["x", str(f), "85"]) == 3
    assert usage.main(["x", str(f), "90"]) == 0
    f.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": "unknown"}}}))
    assert usage.main(["x", str(f), "85"]) == 2
    assert usage.main(["x", str(tmp_path / "none.json"), "85"]) == 2


def test_invalid_nested_usage_falls_back_to_root_reading(tmp_path, capsys):
    f = tmp_path / "rate.json"
    for bad in (None, "unknown"):
        f.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": bad}}, "seven_day": {"used_percentage": 86.5}}))
        assert usage.main(["x", str(f), "85"]) == 3


def test_malformed_registry_entries_are_listed_as_unverified(tmp_path, capsys, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    (tmp_path / "roles.json").write_text(json.dumps({"roles": {"closeout": {"session": "s1"}, "bad-list": {"session": ["x"]},
                                                                 "no-session": {"note": 1}, "plain": "s9"}}))
    assert wind.main(["--dry-run"], now=NOW) == 0
    out = capsys.readouterr().out
    assert "closeout (session s1)" in out
    assert "UNVERIFIED recipients" in out and "bad-list, no-session, plain" in out


def test_overwrite_keeps_the_old_record_when_the_write_fails(tmp_path, monkeypatch):
    point_guard_at(tmp_path, monkeypatch)
    target = tmp_path / "resume.txt"
    target.write_text("my notes")
    real_open = open

    class Failing:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, text):
            raise OSError("no space left")

    monkeypatch.setattr(wind, "open", lambda p, m="r": Failing(real_open(p, m)) if str(p).startswith(str(target)) else real_open(p, m), raising=False)
    assert wind.main(["--apply", "--overwrite", "--resume-file", str(target)], now=NOW) == 2
    assert target.read_text() == "my notes"
    assert sorted(os.listdir(tmp_path)).count("resume.txt") == 1 and not [n for n in os.listdir(tmp_path) if ".tmp." in n]


def test_title_marker_rejects_underscore_prefix():
    assert reg.role_from_title("backup_lane: closeout checklist") == ""
    assert reg.role_from_title("Project lane: closeout") == "closeout"
