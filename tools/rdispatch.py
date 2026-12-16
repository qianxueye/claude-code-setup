#!/usr/bin/python3
"""One local entry point for coding work sent to remote models: spec on stdin, external acceptance, escalation ladder, compact receipt.

The Codex engine is local-agents-run.py next to this file; this tool drives it and never changes its run directories by hand.
"""
import argparse
import ast
import atexit
import collections
import contextlib
import datetime
import fcntl
import fnmatch
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

TOOLS = os.path.dirname(os.path.realpath(__file__))
CONFIG_PATH = os.environ.get("RDISPATCH_CONFIG") or os.path.join(TOOLS, "rdispatch.json")
LOCAL_AGENTS_RUN = os.environ.get("RDISPATCH_LOCAL_AGENTS_RUN") or os.path.join(TOOLS, "local-agents-run.py")
WAVE_TOOL = os.environ.get("RDISPATCH_WAVE_TOOL") or os.path.join(TOOLS, "wave.py")
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
_PF_SPEC = importlib.util.spec_from_file_location("pytest_failures", os.path.join(TOOLS, "pytest_failures.py"))
pfail = importlib.util.module_from_spec(_PF_SPEC)
_PF_SPEC.loader.exec_module(pfail)  # type: ignore[union-attr]
_RUN_FLAGS: List[frozenset] = []


def run_flags() -> frozenset:
    """Options `local-agents-run.py run` accepts, read once from its --help; empty when that fails."""
    if not _RUN_FLAGS:
        try:
            out = subprocess.run([PY, LOCAL_AGENTS_RUN, "run", "--help"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _RUN_FLAGS.append(frozenset(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", out)))
    return _RUN_FLAGS[0]

LOAD_FRACTION = 0.8  # plain configuration: a node with node_slots runs its max slots below this share of its CPUs in 1-minute load


def ranged_slots(pcfg: Dict[str, Any], node: str) -> Optional[int]:
    """Slot count from providers.<name>.node_slots [min, max]: max below LOAD_FRACTION x CPUs of 1-minute load, else min."""
    rng = (pcfg.get("node_slots") or {}).get(node)
    if not rng:
        return None
    return int(rng[1] if os.getloadavg()[0] < LOAD_FRACTION * (os.cpu_count() or 1) else rng[0])


# Plain configuration; rdispatch.json "limits" overrides each.
LIMITS = {
    "timeout_sec": None, "max_turns": 150, "repair_rounds": 2, "max_rungs": 3, "max_diff_lines": 800,
    "hint_chars": 150, "error_chars": 600, "infra_retries": 3, "cooldown_sec": 300, "cooldown_max_sec": 3600,
    "busy_cooldown_sec": 120, "launch_wait_sec": 90, "launch_timeout_sec": 1200, "poll_sec": 20, "lost_polls": 8,
    "verify_timeout_sec": 1200, "verify_gate_sec": 900, "receipt_lines": 40, "hunk_lines": 20, "verify_tail_lines": 8,
    "stat_lines": 12, "context_lines": 400, "line_chars": 200, "no_capacity_wait_sec": 1800,
    "slot_check_sec": 10, "tunnel_wait_sec": 30, "tunnel_margin_sec": 600,
    "check_repairs": 1, "goal_sentences": 2, "idle_sec": 2700, "idle_abort_min": 60, "idle_abort_input_tokens": None,
    "provider_reason_max_level": 3,
    "review_round_budget": 2,
}
RUNG_CAPS = ("timeout_sec", "max_turns", "repair_rounds")  # rdispatch.json providers.<name>.limits may lower these for its rungs
DEFAULT_CONFIG = {
    "state_dir": "~/.claude/tools/remote-dispatch",
    "default_repo": "",
    "limits": {},
    "levels": {
        "L1": {"entries": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "none", "role": "primary"}]},
        "L2": {"entries": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "none", "role": "primary"}]},
        "L3": {"entries": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "high", "role": "primary"},
                           {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high", "role": "fallback"}]},
        "L4": {"entries": [{"provider": "codex", "model": "gpt-6.2-sol", "effort": "xhigh", "role": "primary"},
                           {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high", "role": "fallback"}]},
        "L5": {"entries": [{"provider": "codex", "model": "gpt-6.2-astra", "effort": "high", "role": "primary"}]},
    },
    "pytest": ["python3", "-m", "pytest", "-p", "no:cacheprovider", "-q"],
    "require_design_record": {"enabled": False, "paths": []},
    "cheap_verify_first": {"enabled": False, "repos": [], "max_seconds": 300, "cmd": ""},
    "refuse_added_tests": {"enabled": False},
    "env_verify": [],
    "verify_cmd_flags": [],
    "packages": {"refactor": {"min_difficulty": 4, "require_steps": True}, "slim": {"min_difficulty": 3, "require_steps": True}},
    "providers": {"codex": {"nodes": []}, "deepseek": {"enabled": False, "peak_utc": {"weekdays": [0, 1, 2, 3, 4],
                                                                                        "ranges": ["01:00-04:00", "06:00-10:00"]}}},
    "api_error_patterns": [r"\b429\b", r"rate.?limit", r"\b5\d\d\b.*(error|status)", r"stream (error|disconnected)",
                           r"usage limit", r"unauthori[sz]ed", r"connection (reset|refused|closed)", r"timed? ?out"],
}
FINAL = {"accepted", "handback", "refused", "orphaned"}
LAUNCH_GRACE_SEC = 360  # above local-agents-run's 300 s ssh cap for the start step
# Input tokens so far from pi-events.jsonl assistant message_end usage; Codex exec reports usage only at exit.
TOKENS_PY = ("import json,sys\nt=0\n"
             "for l in open(sys.argv[1],'rb'):\n"
             " if l.startswith(b'{\"type\":\"message_end\"'):\n"
             "  m=json.loads(l).get('message') or {}\n"
             "  u=m.get('usage') or {} if m.get('role')=='assistant' else {}\n"
             "  t+=int(u.get('input') or 0)+int(u.get('cacheRead') or 0)\n"
             "print(t)")
IDLE_PY = "import os,sys,time;m=[os.path.getmtime(p) for p in sys.argv[1:] if os.path.exists(p)];print(int(time.time()-max(m)) if m else '')"
STEP_RE = r'^\{"type":"item\.completed","item":\{"id":"[^"]*","type":"(command_execution|file_change|mcp_tool_call|web_search)"'
SPEC_KEYS = {"repo", "task", "difficulty", "difficulty_reason", "review_round", "design_record", "provider", "provider_reason", "fallback_provider", "red_test", "must_not_change", "goal", "steps", "allowed_write_paths", "verify_cmd", "timeout_sec", "max_turns",
             "base", "branch", "context", "rulings", "max_diff_lines", "repair_rounds", "max_rungs", "apply", "kind", "wave", "seed_dispatch",
             "item", "dest", "package", "artifacts", "allow_duplicate", "run_checks", "review_round_budget", "test_approval"}
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
# The red-test check's files on the node, below the run directory; $TMPDIR is the run's tmp directory there.
RED_DIR = "tmp/rdispatch-red"
RED_FILES = ("verify.rc", "green.xml", "red.xml", "green.log", "red.log", "base.log")
# Pathspecs of the test files whose hunks the base copy gets, besides the files of the red_test node ids.
TEST_PATHSPECS = (":(glob)**/test_*.py", ":(glob)**/*_test.py", ":(glob)**/conftest.py", ":(glob)**/tests/**", ":(glob)**/test/**")
CHECK_REASONS = ("green", "red", "report")
REPORT_KEYS = ("changed", "red", "green", "pins_to_rerecord", "not_done")
REPORT_SHAPE = ('{"changed": [{"file": str, "line": int, "reason": str}], "red": [{"test": str, "base_outcome": str, "evidence_line": str}], '
                '"green": {"cmd": str, "passed": int, "failed": int}, "pins_to_rerecord": [str], "not_done": [str]}')


class Refuse(Exception):
    """The spec or the environment rules the dispatch out; exit 2."""


class InfraError(Exception):
    """Node, network or API trouble: cool down and move, never an escalation."""

    def __init__(self, kind: str, node: str, detail: str, reusable: bool = False):
        super().__init__("%s on %s: %s" % (kind, node, detail))
        self.kind, self.node, self.detail, self.reusable = kind, node, detail, reusable


# ---------------------------------------------------------------- config and state

def load_config(path: str = CONFIG_PATH) -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        user = {}
    for k, v in user.items():
        if k == "packages" and isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = dict(cfg[k], **{n: dict(cfg[k].get(n) or {}, **r) if isinstance(r, dict) else r for n, r in v.items()})
        elif isinstance(v, dict) and isinstance(cfg.get(k), dict) and k != "levels":
            cfg[k] = dict(cfg[k], **v)
        else:
            cfg[k] = v
    cfg["limits"] = dict(LIMITS, **(cfg.get("limits") or {}))
    cfg["state_dir"] = os.path.expanduser(cfg["state_dir"])
    if not os.path.isabs(cfg["state_dir"]):
        cfg["state_dir"] = os.path.join(os.path.dirname(os.path.abspath(path)), cfg["state_dir"])
    return cfg


MERGE_BASE_SUB = re.compile(r"\$\(git merge-base(?: [\w./@^~-]+){1,3}\)")  # the one substitution a static verify_cmd may hold


def static_verify_refusal(cfg: Dict[str, Any], repo: Any, cmd: str) -> Optional[str]:
    """Why a review_first verify_cmd is not the repository's configured static acceptance, or None; repos.<repo>.static_verify_cmds lists the allowed command prefixes."""
    prefixes = ((cfg.get("repos") or {}).get(repo) or {}).get("static_verify_cmds")
    if not prefixes:
        return "rdispatch.json repos.%s.static_verify_cmds lists no static acceptance command" % repo
    if not isinstance(prefixes, list) or not all(isinstance(x, str) and x.strip() for x in prefixes):
        return "rdispatch.json repos.%s.static_verify_cmds must be a JSON list of non-empty command prefixes" % repo
    if re.search(r"py\.?test", cmd):
        return "it runs pytest"
    flat = MERGE_BASE_SUB.sub("MERGE_BASE", cmd)
    if re.search(r"[;|`\n<>]|\$[({]|(?<!&)&(?!&)", flat):
        return "it chains commands with ; | &, a newline, a redirection or a substitution other than $(git merge-base A B)"
    static = 0
    for seg in (s.strip().lstrip("(").rstrip(")").strip() for s in flat.split("&&")):
        if not seg or re.fullmatch(r"cd\s+\S+", seg):
            continue
        if not any(seg == p.strip() or seg.startswith(p if p.endswith(("/", " ")) else p + " ") for p in prefixes):
            return "`%s` is not one of the configured static commands" % seg[:80]
        static += 1
    return None if static else "it runs no configured static command"


def review_first(cfg: Dict[str, Any], repo: Any) -> bool:
    """rdispatch.json repos.<repo>.review_first: no pytest in a run's verify or brief before the head's clean review verdict."""
    return bool(((cfg.get("repos") or {}).get(repo) or {}).get("review_first"))


def limit_clause(spec: Dict[str, Any]) -> str:
    """The brief's time and step limit sentence; a null cap is not mentioned."""
    t, m = spec["timeout_sec"], spec["max_turns"]
    if t is None and m is None:
        return ""
    if t is None:
        return "Finish within %d tool steps; the run is stopped past that. " % m
    return "Finish within %d minutes%s; the run is stopped past %s. " % (t // 60, "" if m is None else " and %d tool steps" % m, "that" if m is None else "either")


def level_entries(cfg: Dict[str, Any], n: int) -> List[Dict[str, Any]]:
    """The entries of level n in rdispatch.json, primary first."""
    return list((cfg["levels"].get("L%d" % n) or {}).get("entries") or [])


def provider_rungs(cfg: Dict[str, Any], name: str, level: int) -> List[Dict[str, Any]]:
    """A provider's own rungs; for a level provider without rungs, its entries in `level`, else its first entry in any level."""
    own = (cfg["providers"].get(name) or {}).get("rungs")
    if own:
        return own
    picked = [{"model": e["model"], "effort": e["effort"]} for e in level_entries(cfg, level) if e["provider"] == name]
    if not picked:
        picked = [{"model": e["model"], "effort": e["effort"]} for n in range(1, 6) for e in level_entries(cfg, n) if e["provider"] == name][:1]
    return picked


def share_applies(cfg: Dict[str, Any], level: int, task: str) -> bool:
    """True when the level's share names this task by the sha256 prefix of its name."""
    share = (cfg["levels"].get("L%d" % level) or {}).get("share")
    return bool(share and task and int(hashlib.sha256(task.encode()).hexdigest()[:8], 16) / 0xffffffff < share["fraction"])


def level_label(st: Dict[str, Any]) -> str:
    """The effective level of a run for display, such as L3 or L4+share; - for a state written before levels."""
    lv = st.get("level") or {}
    return "-" if not lv else "L%s%s" % (lv["effective"], "+share" if lv.get("share") else "")


def rung_spec(cfg: Dict[str, Any], provider: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    """The spec a rung of `provider` runs under: its limits lower the caps, and a null limits.max_turns or limits.timeout_sec removes that cap."""
    caps = (cfg["providers"].get(provider) or {}).get("limits") or {}
    rs = dict(spec, **{k: min(spec[k], int(caps[k])) for k in RUNG_CAPS if caps.get(k) is not None})
    if "max_turns" in caps and caps["max_turns"] is None:
        rs["max_turns"] = None
    if "timeout_sec" in caps and caps["timeout_sec"] is None:
        rs["timeout_sec"] = None
    return rs


def now_iso(ts: Optional[float] = None) -> str:
    return datetime.datetime.fromtimestamp(ts if ts is not None else time.time(), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ts(s: str) -> float:
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()


def atomic_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp.", dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


@contextlib.contextmanager
def locked(path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


LOCAL_SSH_ERROR = re.compile(r"No user exists for uid \d+")


class Health:
    """Per-node cooldown with doubling backoff, shared by parallel dispatchers through a file lock."""

    def __init__(self, path: str, limits: Dict[str, Any], clock: Callable[[], float]):
        self.path, self.lim, self.clock = path, limits, clock

    def cooling(self, node: str) -> Optional[str]:
        ent = read_json(self.path, {}).get(node) or {}
        until = float(ent.get("cooldown_until") or 0)
        return ("cooling down until %s (%s)" % (now_iso(until), ent.get("last_error", ""))) if until > self.clock() else None

    def fail(self, node: str, kind: str, detail: str) -> None:
        if LOCAL_SSH_ERROR.search(detail or ""):  # this host failed its own user lookup; the node is fine
            return
        with locked(self.path):
            st = read_json(self.path, {})
            ent = st.get(node) or {}
            if kind == "busy":
                secs = self.lim["busy_cooldown_sec"]
            else:
                ent["fails"] = int(ent.get("fails") or 0) + 1
                secs = min(self.lim["cooldown_sec"] * 2 ** (ent["fails"] - 1), self.lim["cooldown_max_sec"])
            ent.update(cooldown_until=self.clock() + secs, last_error="%s: %s" % (kind, detail[:160]), last_fail=now_iso(self.clock()))
            st[node] = ent
            atomic_json(self.path, st)

    def ok(self, node: str) -> None:
        with locked(self.path):
            st = read_json(self.path, {})
            ent = st.get(node) or {}
            ent.update(fails=0, cooldown_until=0, last_ok=now_iso(self.clock()))
            st[node] = ent
            atomic_json(self.path, st)


# ---------------------------------------------------------------- spec

def branch_worktree(path: str, branch: str) -> str:
    """The worktree that has the branch checked out, else an empty string."""
    out = subprocess.run(["git", "-C", path, "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=60).stdout
    wt = ""
    for line in out.splitlines():
        if line.startswith("worktree "):
            wt = line[len("worktree "):]
        elif line == "branch refs/heads/" + branch:
            return wt
    return ""


def wave_tool() -> Any:
    spec = importlib.util.spec_from_file_location("rdispatch_wave", WAVE_TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def open_wave(spec: Dict[str, Any]) -> Tuple[Any, Dict[str, Any]]:
    """spec.wave as an open wave of spec.repo that spec.branch has not joined; a member branch's fix round stays with local-agents-run."""
    mod = wave_tool()
    try:
        w = mod.load(spec["wave"])
    except mod.Refuse as e:
        raise Refuse("wave %s: %s" % (spec["wave"], e))
    if w.get("repo") != spec["repo"]:
        raise Refuse("wave %s belongs to repo %s, not %s" % (spec["wave"], w.get("repo"), spec["repo"]))
    if w.get("state") != "open":
        raise Refuse("wave %s is %s; members join only while it is open" % (spec["wave"], w.get("state")))
    if any(m.get("branch") == spec["branch"] for m in w["members"]):
        raise Refuse("branch %s is already a member of wave %s; its fix round runs as local-agents-run.py run without --wave"
                     % (spec["branch"], spec["wave"]))
    return mod, w


def wave_join(spec: Dict[str, Any], did: str, owner: str) -> None:
    """Record spec.branch as a member with no task, so the wave counts it as running until final() marks it ended."""
    mod, w = open_wave(spec)
    try:
        mod.add_member(spec["wave"], spec["branch"], "", owner or "rdispatch " + did, [spec.get("item") or ""], None, "", w["base"])
    except mod.Refuse as e:
        raise Refuse("wave %s: %s" % (spec["wave"], e))


def wave_end(spec: Dict[str, Any]) -> str:
    """Mark the dispatch's wave member ended; on failure returns a note naming the manual step."""
    try:
        r = subprocess.run([PY, WAVE_TOOL, "mark", spec["wave"], "--branch", spec["branch"], "--ended"],
                           capture_output=True, text=True, timeout=120)
        err = (r.stderr or r.stdout).strip()[-200:] if r.returncode else ""
    except (OSError, subprocess.TimeoutExpired) as e:
        err = str(e)
    return "wave mark failed (%s); next: wave.py mark %s --branch %s --ended" % (err, spec["wave"], shlex.quote(spec["branch"])) if err else ""


DESIGN_SECTIONS = ("State model", "Invariants", "Verify")


APPROVAL_KIND = "ruling"  # plain configuration: record kind that can approve added tests
APPROVAL_STATUSES = ("current", "decided")  # plain configuration: statuses of such a record that count as approved
APPROVAL_REJECT_DECISIONS = ("退回", "rejected")  # plain configuration: Owner decisions that void such a record


def read_record(rid: str) -> Optional[Dict[str, Any]]:
    """The record rid as records.py prints it, or None when it does not exist or cannot be read."""
    try:
        r = subprocess.run([PY, os.path.expanduser("~/.claude/tools/records.py"), "get", rid], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, RECORDS_ACTOR=os.environ.get("RECORDS_ACTOR") or "rdispatch"))
        doc = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return doc if isinstance(doc, dict) else None


def approval_gap(rid: str) -> str:
    """Why rid is not a stored approval for added tests (empty when it is): a record of APPROVAL_KIND in one of APPROVAL_STATUSES, not rejected."""
    rec = read_record(rid)
    if rec is None:
        return "record %s does not exist or cannot be read" % rid
    if rec.get("kind") != APPROVAL_KIND or rec.get("status") not in APPROVAL_STATUSES:
        return "record %s is not a %s with status %s" % (rid, APPROVAL_KIND, "/".join(APPROVAL_STATUSES))
    if rec.get("decision") in APPROVAL_REJECT_DECISIONS:
        return "record %s carries the Owner decision %s" % (rid, rec.get("decision"))
    return ""


def design_record_gap(rid: str) -> str:
    """Why task record rid is not a design record (empty when it is): State model, Invariants and Verify are non-empty and Verify names a test id or command."""
    rec = read_record(rid)
    body = str(((rec or {}).get("data") or {}).get("body") or "") if rec else None
    if body is None:
        return "record %s does not exist or cannot be read" % rid
    names = {x.lower(): x for x in DESIGN_SECTIONS}
    heads = [(m.start(), m.end(), names.get((m.group("h") or m.group("b")).strip("*: ").lower()) or "", len(m.group("lv") or ""))
             for m in re.finditer(r"^\s*(?:(?P<lv>#{1,6})\s*(?P<h>.+?)|(?P<b>%s))\**\s*:?\s*$" % "|".join(DESIGN_SECTIONS), body, re.M | re.I)]
    text = {}
    for i, h in enumerate(heads):  # a # section runs to a design heading or a # heading of its level or above; a bold or bare one to any # heading
        if h[2]:
            end = next((g[0] for g in heads[i + 1:] if g[2] or not h[3] or g[3] <= h[3]), len(body))
            text[h[2]] = body[h[1]:end].strip()
    empty = [x for x in DESIGN_SECTIONS if not text.get(x)]
    if empty:
        return "record %s lacks non-empty section(s): %s" % (rid, ", ".join(empty))
    if not re.search(r"\S+\.py::\w\S*|`[^`\n]*[ \t][^`\n]*`|^\s*```[^\n]*\n\s*\S[\s\S]*?^\s*```|^\s*\$ \S", text["Verify"], re.M):
        return "record %s: its Verify section has no test id (path::name), no command in backticks (an inline code span containing a space, or a fenced block) and no line starting with `$ `" % rid
    return ""


def _shell_words(cmd: str) -> List[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    return list(lex)


def add_script_flag(cmd: str, script: str, flag: str) -> str:
    """Return cmd with flag after each invocation of script whose command lacks it; text is inserted, never re-quoted.
    Raises Refuse when an insertion cannot be placed so that the shell words come out as intended."""
    try:
        words = _shell_words(cmd)
    except ValueError:
        return cmd
    for _ in range(len(words)):
        seg: List[int] = []
        need = None
        for i, w in enumerate(words + [";"]):
            if w and set(w) <= set(";&|()\n"):
                if need is None:
                    need = next((j for j in seg if words[j] == script or words[j].endswith("/" + script)), None) \
                        if not any(words[j] == flag or words[j].startswith(flag + "=") for j in seg) else None
                seg = []
            else:
                seg.append(i)
        if need is None:
            return cmd
        want = words[:need + 1] + [flag] + words[need + 1:]
        for m in re.finditer(re.escape(script), cmd):
            at = m.end() + (1 if cmd[m.end():m.end() + 1] in ("'", '"') else 0)
            new = cmd[:at] + " " + flag + cmd[at:]
            try:
                if _shell_words(new) == want:
                    cmd, words = new, want
                    break
            except ValueError:
                continue
        else:
            raise Refuse("verify_cmd runs %s without %s; add the flag yourself" % (script, flag))
    return cmd


def validate_spec(spec: Any, cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(spec, dict):
        raise Refuse("spec must be one JSON object on stdin")
    if "pool" in spec:
        raise Refuse("spec.pool is no longer accepted; set spec.difficulty (1-5) and spec.difficulty_reason")
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        raise Refuse("unknown spec fields: %s" % ", ".join(unknown))
    for k in ("goal", "verify_cmd", "branch") + (() if spec.get("wave") else ("base",)):
        if not isinstance(spec.get(k), str) or not spec[k].strip():
            raise Refuse("spec.%s is required (non-empty string)" % k)
    for k in ("base", "wave"):
        if k in spec and (not isinstance(spec[k], str) or not spec[k].strip()):
            raise Refuse("spec.%s must be a non-empty string" % k)
    for rule in cfg.get("verify_cmd_flags") or []:
        fixed = add_script_flag(spec["verify_cmd"], rule["script"], rule["flag"])
        if fixed != spec["verify_cmd"]:
            spec["verify_cmd"] = fixed
            print("rdispatch: verify_cmd runs %s without %s; appended it" % (rule["script"], rule["flag"]))
    n = goal_sentences(spec["goal"])
    if n > cfg["limits"]["goal_sentences"]:
        raise Refuse("spec.goal has %d sentences, more than %d; state the goal in one sentence and put the rest in spec.steps"
                     % (n, cfg["limits"]["goal_sentences"]))
    for k in ("red_test", "must_not_change"):
        v = spec.get(k, [])
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() and not re.search(r"\s", x) for x in v):
            raise Refuse("spec.%s must be a list of non-blank strings without spaces" % k)
        for x in v:
            p = x.split("::")[0]
            if p.startswith("/") or {"..", "."} & set(p.split("/")) or "" in p.split("/")[:-1] or (k == "red_test" and ("::" not in x or not p.endswith(".py"))):
                raise Refuse("spec.%s entry %r must be %s" % (k, x, "a pytest node id such as tests/test_x.py::test_y" if k == "red_test" else
                                                               "a normalized repo-relative path, directory prefix or path::function (no ., .. or //)"))
    if "seed_dispatch" in spec and not re.fullmatch(r"d\d{8}-[0-9a-f]{6}", str(spec["seed_dispatch"])):
        raise Refuse("spec.seed_dispatch must be a dispatch id such as d12081200-abc123")
    if "allow_duplicate" in spec:
        if not isinstance(spec["allow_duplicate"], str) or not spec["allow_duplicate"].strip():
            raise Refuse("spec.allow_duplicate must be the reason, a non-empty string")
        if "--allow-duplicate" not in run_flags():
            raise Refuse("spec.allow_duplicate needs `local-agents-run.py run --allow-duplicate`, which this local-agents-run.py does not offer")
    paths = spec.get("allowed_write_paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise Refuse("spec.allowed_write_paths is required: a non-empty list of repo-relative paths, dir/ prefixes or globs")
    for p in paths:
        if p.startswith("/") or ".." in p.split("/") or re.fullmatch(r"[*/]+", p) or \
                (any(c in p for c in "*?[") and fnmatch.fnmatchcase("a", p) and fnmatch.fnmatchcase("z/q.y", p)):
            raise Refuse("allowed path %r is absolute, climbs out, or allows everything" % p)
    for k in ("item", "dest"):
        if k in spec and (not isinstance(spec[k], str) or not spec[k].strip() or "\0" in spec[k]):
            raise Refuse("spec.%s must be a non-empty string without NUL (local-agents-run --%s)" % (k, k))
        if k in spec and "--" + k not in run_flags():
            raise Refuse("spec.%s needs `local-agents-run.py run --%s`, which this local-agents-run.py does not offer" % (k, k))
    arts = spec.get("artifacts", [])
    if not isinstance(arts, list) or not all(isinstance(p, str) and p.strip() and not p.startswith("/") and ".." not in p.split("/") for p in arts):
        raise Refuse("spec.artifacts must be a list of relative paths without .. (local-agents-run --artifact)")
    if arts and "--artifact" not in run_flags():
        raise Refuse("spec.artifacts needs `local-agents-run.py run --artifact`, which this local-agents-run.py does not offer")
    diff = spec.get("difficulty")
    if not isinstance(diff, int) or isinstance(diff, bool) or not 1 <= diff <= 5:
        raise Refuse("spec.difficulty is required: an integer 1-5")
    if not isinstance(spec.get("difficulty_reason"), str) or not spec["difficulty_reason"].strip():
        raise Refuse("spec.difficulty_reason is required: one sentence on why spec.difficulty fits")
    rr = spec.get("review_round")
    if rr is not None and (not isinstance(rr, int) or isinstance(rr, bool) or rr < 0):
        raise Refuse("spec.review_round must be a non-negative integer")
    level = diff
    steps = spec.get("steps", [])
    if not isinstance(steps, list) or not all(isinstance(s, str) and s.strip() for s in steps):
        raise Refuse("spec.steps must be a list of non-blank strings")
    if spec.get("package") is not None:
        rule = cfg.get("packages", {}).get(spec["package"]) if isinstance(spec["package"], str) else None
        if not rule:
            raise Refuse("spec.package must be one of %s" % ", ".join(sorted(cfg.get("packages", {}))))
        if rule.get("require_steps") and not steps:
            raise Refuse("package %s needs its checked requirements in spec.steps" % spec["package"])
        level = max(level, int(rule.get("min_difficulty") or 1))
    design = spec.get("design_record")
    if design is not None and (not isinstance(design, str) or not re.fullmatch(r"task-[A-Za-z0-9._-]{1,80}", design)):
        raise Refuse("spec.design_record must name the design task record (task-...)")
    if design:
        design_record_text(design)
    rdr = cfg.get("require_design_record") or {}
    if rdr.get("enabled") and level >= 4:
        reg = read_json(os.path.join(TOOLS, "local-agents-run.repos.json"), {})
        repo_path = ((reg if isinstance(reg, dict) else {}).get(spec.get("repo") or cfg.get("default_repo") or "") or {}).get("repo")
        base_sha: List[str] = []

        def is_dir(entry: str) -> bool:  # not a file at the dispatch base (resolver's: the branch tip on a fix round); no readable base: True
            if not base_sha:
                base = spec.get("base")
                if not base and spec.get("wave"):
                    try:
                        base = wave_tool().load(spec["wave"]).get("base")
                    except Exception:  # an unreadable wave keeps the gate strict
                        base = None
                refs = (["refs/heads/" + spec["branch"]] if spec.get("apply", True) and spec.get("branch") else []) + ([base] if base else [])
                rs = [subprocess.run(["git", "-C", repo_path, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}"],
                                     capture_output=True, text=True, timeout=60) for ref in refs] if repo_path else []
                base_sha.append(next((r.stdout.strip() for r in rs if r.returncode == 0), ""))
            if not base_sha[0]:
                return True
            t = subprocess.run(["git", "-C", repo_path, "cat-file", "-t", "%s:%s" % (base_sha[0], entry.rstrip("/"))],
                               capture_output=True, text=True, timeout=60)
            if t.returncode:  # absent at the base: only a name.ext stays one file; a dotless or dot-led name (.github) may become a directory
                return not os.path.splitext(os.path.basename(entry.rstrip("/")))[1]
            return t.stdout.strip() == "tree"
        hit = touches_paths(paths, list(rdr.get("paths") or []), is_dir)
        gap = (design_record_gap(design) if design else "spec.design_record is not set") if hit else ""
        if hit and gap:
            raise Refuse("difficulty L%d touching a path of require_design_record.paths (%s) needs spec.design_record: %s" % (level, hit[0], gap))
    rb = spec["review_round_budget"] if "review_round_budget" in spec else cfg["limits"]["review_round_budget"]
    if not isinstance(rb, int) or isinstance(rb, bool) or rb < 1:
        raise Refuse("spec.review_round_budget (or limits.review_round_budget) must be a positive integer")
    ta = spec.get("test_approval")
    if ta is not None and (not isinstance(ta, str) or not ta.strip()):
        raise Refuse("spec.test_approval must be the approval id, a non-empty string")
    if ta is not None and (cfg.get("refuse_added_tests") or {}).get("enabled"):
        gap = approval_gap(ta.strip())
        if gap:
            raise Refuse("spec.test_approval is not a stored approval: %s" % gap)
    if spec.get("provider") and level <= cfg["limits"]["provider_reason_max_level"] and not (isinstance(spec.get("provider_reason"), str) and spec["provider_reason"].strip()):
        raise Refuse("spec.provider pins an executor at L%d; leave it unset so the ladder picks, or give spec.provider_reason" % level)
    if spec.get("timeout_sec") is not None:
        raise Refuse("runs have no time limit; drop spec.timeout_sec")
    for k in ("timeout_sec", "max_turns", "max_diff_lines", "repair_rounds", "max_rungs"):
        if k in spec and (not isinstance(spec[k], int) or isinstance(spec[k], bool) or spec[k] < 0):
            raise Refuse("spec.%s must be a non-negative integer" % k)
    if spec.get("kind", "fix") != "fix":
        raise Refuse("rdispatch v1 runs kind=fix only")
    own = json.dumps([spec.get(k) for k in ("goal", "steps", "allow_duplicate", "rulings")], ensure_ascii=False)
    if "「" in own or "」" in own:
        raise Refuse("spec.goal, steps, allow_duplicate or rulings quote text in 「」; cite record ids instead")
    if spec.get("task") is not None and not TASK_RE.fullmatch(str(spec["task"])):
        raise Refuse("spec.task must match %s" % TASK_RE.pattern)
    out = dict(spec)
    out["repo"] = out.get("repo") or cfg.get("default_repo") or ""
    if not out["repo"]:
        raise Refuse("spec.repo is required (rdispatch.json sets no default_repo)")
    out["effective_level"] = level
    out["review_first"] = review_first(cfg, out["repo"])
    if out["review_first"]:
        why = "spec.red_test is a test" if spec.get("red_test") else static_verify_refusal(cfg, out["repo"], spec["verify_cmd"])
        if why:
            raise Refuse("spec.verify_cmd must be a static check before the head's clean review verdict: %s" % why)
    if "fallback_provider" in spec:
        fb = spec["fallback_provider"]
        if not (cfg["providers"].get(spec.get("provider") or "") or {}).get("rungs"):
            raise Refuse("spec.fallback_provider needs spec.provider to name a provider that has rungs")
        if not isinstance(fb, str) or fb == spec["provider"] or not provider_rungs(cfg, fb, level):
            raise Refuse("spec.fallback_provider must name another provider that has rungs or a level entry in rdispatch.json")
    lim = cfg["limits"]
    for k in ("timeout_sec", "max_turns", "max_diff_lines", "repair_rounds", "max_rungs"):
        out.setdefault(k, lim[k])
    out.setdefault("apply", True)
    if not isinstance(out["apply"], bool):
        raise Refuse("spec.apply must be true or false")
    out.setdefault("review_round_budget", lim["review_round_budget"])
    out.setdefault("run_checks", True)
    if not isinstance(out["run_checks"], bool):
        raise Refuse("spec.run_checks must be true or false")
    out.setdefault("steps", [])
    out.setdefault("red_test", [])
    out.setdefault("must_not_change", [])
    out.setdefault("rulings", [])
    out.setdefault("context", {})
    return out


def goal_sentences(goal: str) -> int:
    """Sentences in a goal: code spans count as one word; a sentence ends at . ! ? before a space, at 。！？, or at a line break."""
    text = re.sub(r"`[^`]*`", "x", goal.strip())
    return len([s for s in re.split(r"(?<=[.!?])\s+|(?<=[。！？])|\n+", text) if s and s.strip()])


def guard_ranges(spec: Dict[str, Any], repo_path: str, base: str) -> List[Dict[str, Any]]:
    """spec.must_not_change resolved at the base commit; a path::function entry gets the lines of every def of that name, decorators included.
    A def inside a try, except, else or finally block keeps the name of the function or class around it."""
    blocks = tuple(getattr(ast, n) for n in ("Try", "TryStar") if hasattr(ast, n)) + (ast.ExceptHandler,)
    out: List[Dict[str, Any]] = []
    for entry in spec.get("must_not_change") or []:
        path, _, func = entry.partition("::")
        if not func:
            out.append({"entry": entry, "path": path, "func": None, "lines": None})
            continue
        try:
            tree = ast.parse(git_show(repo_path, base, path))
        except SyntaxError as e:
            raise Refuse("must_not_change %s: %s does not parse at the base commit (%s)" % (entry, path, e))
        found: List[Any] = []
        stack: List[Tuple[Any, str]] = [(tree, "")]
        while stack:
            node, prefix = stack.pop()
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    name = prefix + ch.name
                    if name == func and not isinstance(ch, ast.ClassDef):
                        found.append(ch)
                        continue
                    stack.append((ch, name + "."))
                elif isinstance(ch, blocks):
                    stack.append((ch, prefix))
        if not found:
            raise Refuse("must_not_change %s: the base commit has no function %s in %s" % (entry, func, path))
        for fn in sorted(found, key=lambda n: n.lineno):
            first = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
            out.append({"entry": entry, "path": path, "func": func, "lines": [first, fn.end_lineno]})
    return out


def touched_old_lines(lines: List[str]) -> List[Tuple[str, int]]:
    """Old-file positions a file's hunks change: ("del", line) per removed line, ("ins", line) for text inserted before that line."""
    out: List[Tuple[str, int]] = []
    old = 0
    for ln in lines:
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+", ln)
        if m:
            old = int(m.group(1)) + (1 if m.group(2) == "0" else 0)  # a zero-length old range names the line before the insertion
        elif ln.startswith("-"):
            out.append(("del", old))
            old += 1
        elif ln.startswith("+"):
            out.append(("ins", old))
        elif ln.startswith(" "):
            old += 1
    return out


def guard_hits(files: List[Dict[str, Any]], guard: List[Dict[str, Any]]) -> List[str]:
    """must_not_change entries a patch touches: any change to a listed path, or a changed line inside a listed function."""
    hits: List[str] = []
    for g in guard:
        if g["entry"] in hits:  # another def of the same name already hit
            continue
        for f in files:
            if not any(path_allowed(p, [g["path"]]) for p in f["paths"]):
                continue
            if not g["func"] or len(f["paths"]) > 1 or f["binary"]:  # a rename or binary change moves the whole file
                hits.append(g["entry"])
                break
            a, b = g["lines"]
            if any((a <= n <= b) if kind == "del" else (a < n <= b + 1) for kind, n in touched_old_lines(f["lines"])):
                hits.append(g["entry"])
                break
    return hits


def change_checks(spec: Dict[str, Any], cfg: Dict[str, Any], base_sha: str) -> str:
    """Verify steps chosen on the node by what the tree changed against base_sha, from rdispatch.json repos.<repo>.change_checks; "" without it."""
    cc = ((cfg.get("repos") or {}).get(spec.get("repo")) or {}).get("change_checks") or {}
    if not cc:
        return ""
    q, b = shlex.quote, shlex.quote(base_sha)
    L = ['CC="$TMPDIR/rdispatch-change"; rm -rf "$CC"; mkdir -p "$CC"',
         '{ git diff --name-only --no-renames %s; git ls-files -o --exclude-standard; } > "$CC/changed" 2>/dev/null' % b]
    if cc.get("surface_test") and not review_first(cfg, spec.get("repo")):
        t = q(cc["surface_test"])
        L += ['if [ -f %s ]; then { grep -oE "\\"[^\\"]+\\"|\'[^\']+\'" %s | sed \'s/^.//;s/.$//\'; echo %s; } > "$CC/surface"' % (t, t, t),
              '  if grep -qxF -f "$CC/surface" "$CC/changed"; then echo "rdispatch: the change touches a file %s pins; running it"; %s %s || exit $?; fi' % (t, cc["pytest"], t),
              'fi']
    if cc.get("mypy"):
        L += ['{ git diff --name-only --diff-filter=A %s -- \'*.py\'; git ls-files -o --exclude-standard -- \'*.py\'; } > "$CC/added" 2>/dev/null' % b,
              'git diff %s -- \'*.py\' > "$CC/py.diff" 2>/dev/null' % b,
              'if [ -s "$CC/added" ] && grep -qE \'^-[[:space:]]*(async[[:space:]]+)?(def|class)[[:space:]]\' "$CC/py.diff"; then',
              '  echo "rdispatch: the change adds a module and removes definitions; running the type check"; %s || exit $?' % cc["mypy"],
              'fi']
    return "\n".join(L)


def verify_script(spec: Dict[str, Any], cfg: Dict[str, Any], base_sha: str) -> str:
    """The verify file's body: verify_cmd and the change checks, then with red_test the green run on the checkout and the red run on a base copy that has only the test-file hunks."""
    cv = cfg.get("cheap_verify_first") or {}
    first = ""
    if cv.get("enabled") and cv.get("cmd") and spec.get("repo") in (cv.get("repos") or []):
        first = ('C="$TMPDIR/rdispatch-cheap.log"; ( %s ) > "$C" 2>&1 || { echo "cheap phase failed: %s"; tail -n 40 "$C"; exit 1; }\n'
                 % (cv["cmd"], cv["cmd"].replace('"', "'")))
    ext = change_checks(spec, cfg, base_sha)
    # a subshell keeps verify_cmd's cd, exec or exit 0 from skipping the change checks, which run from the checkout root
    body = '(\n%s%s\n)\nrc=$?; [ "$rc" = 0 ] || exit "$rc"\n%s' % (first, spec["verify_cmd"], ext) if ext else first + spec["verify_cmd"]
    if not spec.get("red_test") or review_first(cfg, spec.get("repo")):
        return body
    q = shlex.quote
    ids = " ".join(q(i) for i in spec["red_test"])
    py = " ".join(q(x) for x in cfg["pytest"])
    specs = " ".join(q(s) for s in TEST_PATHSPECS + tuple(sorted({i.split("::")[0] for i in spec["red_test"]})))
    return "\n".join([
        'R="$TMPDIR/rdispatch-red"; rm -rf "$R"; mkdir -p "$R"',
        "(",
        body,
        ")",
        'rc=$?; echo "$rc" > "$R/verify.rc"; [ "$rc" = 0 ] || exit "$rc"',
        "git add -N . >/dev/null 2>&1",
        '%s --junitxml="$R/green.xml" -- %s > "$R/green.log" 2>&1' % (py, ids),
        "{ export GIT_INDEX_FILE=\"$R/base.index\"; git read-tree %s && git checkout-index -a --prefix=\"$R/base/\"; unset GIT_INDEX_FILE;"
        " git diff --binary %s -- %s > \"$R/tests.patch\" && { [ ! -s \"$R/tests.patch\" ] ||"
        " (cd \"$R/base\" && GIT_CEILING_DIRECTORIES=\"$R\" git apply --whitespace=nowarn \"$R/tests.patch\"); }; } > \"$R/base.log\" 2>&1"
        % (q(base_sha), q(base_sha), specs),
        'PP="$R/base"; [ -d "$R/base/src" ] && PP="$PP:$R/base/src"',
        '(cd "$R/base" && PYTHONPATH="$PP${PYTHONPATH:+:$PYTHONPATH}" %s --junitxml="$R/red.xml" -- %s) > "$R/red.log" 2>&1' % (py, ids),
        'rm -rf "$R/base" "$R/base.index"',
        "exit 0",
    ])


def junit_outcomes(xml: Optional[str], ids: List[str]) -> Dict[str, str]:
    """Per node id from pytest's junit XML: passed, failed, error, skipped or uncollected; an id without [params] covers every case."""
    import xml.etree.ElementTree as ET
    try:
        cases = [(c.get("classname", ""), c.get("name", ""), c) for c in ET.fromstring(xml or "").iter("testcase")]
    except ET.ParseError:
        return {i: "no junit report" for i in ids}
    out: Dict[str, str] = {}
    for i in ids:
        path, br, params = i.partition("[")
        names = path.split("::")
        names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))  # pytest's own mangling of a node id into classname and name
        cls, name = ".".join(names[:-1]), names[-1] + br + params
        hit = [c for k, n, c in cases if k == cls and (n == name or (not br and n.startswith(name + "[")))]
        kinds = {"error" if c.find("error") is not None else "failed" if c.find("failure") is not None else
                 "skipped" if c.find("skipped") is not None else "passed" for c in hit}
        out[i] = "uncollected" if not hit else kinds.pop() if len(kinds) == 1 else "mixed (%s)" % ", ".join(sorted(kinds))
    return out


def check_report(text: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(report, problem): report.json parsed and checked for shape and types only; problem is "" when it passes."""
    if text is None:
        return None, "report.json is missing from the directory that holds task.md"
    try:
        rep = json.loads(text)
    except ValueError as e:
        return None, "report.json is not valid JSON (%s)" % e
    if not isinstance(rep, dict):
        return None, "report.json must be one JSON object"
    missing = [k for k in REPORT_KEYS if k not in rep]
    if missing:
        return None, "report.json lacks %s" % ", ".join(missing)
    num = lambda x: isinstance(x, int) and not isinstance(x, bool)  # noqa: E731
    rows = {"changed": {"file": str, "line": int, "reason": str}, "red": {"test": str, "base_outcome": str, "evidence_line": str}}
    for k, fields in rows.items():
        if not isinstance(rep[k], list) or not all(isinstance(e, dict) and all(num(e.get(f)) if t is int else isinstance(e.get(f), t)
                                                                               for f, t in fields.items()) for e in rep[k]):
            return None, "report.json %s must be a list of {%s}" % (k, ", ".join("%s: %s" % (f, t.__name__) for f, t in fields.items()))
    g = rep["green"]
    if not (isinstance(g, dict) and isinstance(g.get("cmd"), str) and num(g.get("passed")) and num(g.get("failed"))):
        return None, "report.json green must be {cmd: str, passed: int, failed: int}"
    for k in ("pins_to_rerecord", "not_done"):
        if not isinstance(rep[k], list) or not all(isinstance(x, str) for x in rep[k]):
            return None, "report.json %s must be a list of strings" % k
    return rep, ""


def synth_report(spec: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    """The report rdispatch writes itself from its own checks when the executor left none; pins and open work stay unknown."""
    rc = res.get("verify_rc")
    return {"synthesized": True, "reason": "report.json missing or unreadable; every rdispatch check passed on the diff",
            "changed": [{"file": f, "line": 0, "reason": "from the diff"} for f in res["check"]["files"]],
            "red": [{"test": r["test"], "base_outcome": r["base"], "evidence_line": "verified by rdispatch"} for r in res.get("red_test") or []],
            "green": {"cmd": spec["verify_cmd"], "passed": 0, "failed": 0}, "verify_cmd": spec["verify_cmd"], "verify_rc": rc,
            "verify_tail": res.get("verify_tail") or [], "pins_to_rerecord": [],
            "not_done": ["executor wrote no report: pins to re-record and open work are unknown"]}


# ---------------------------------------------------------------- patch checks

def patch_files(patch: str) -> List[Dict[str, Any]]:
    """Per-file entries of a git diff: paths (old and new), added and deleted line counts, binary flag."""
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$', line)
            cur = {"paths": [m.group(1), m.group(2)] if m else [line[11:]], "add": 0, "del": 0, "binary": False, "lines": [],
                   "quoted": '"' in line[11:], "new": False}
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            m = re.match(r"^(?:rename|copy) (?:from|to) (.+)$", line)
            if m:
                cur["paths"].append(m.group(1))
                cur["quoted"] = cur["quoted"] or m.group(1).startswith('"')
            cur["new"] = cur["new"] or line.startswith("new file mode")
            if line.startswith("GIT binary patch") or line.startswith("Binary files"):
                cur["binary"] = True
            continue
        elif line.startswith("+"):
            cur["add"] += 1
        elif line.startswith("-"):
            cur["del"] += 1
        cur["lines"].append(line)
    for f in files:
        f["paths"] = list(dict.fromkeys(p for p in f["paths"] if p and p != "/dev/null"))
    return files


def path_allowed(path: str, patterns: List[str]) -> bool:
    for pat in patterns:
        if pat.endswith("/"):
            if path.startswith(pat):
                return True
        elif any(c in pat for c in "*?["):
            if fnmatch.fnmatchcase(path, pat):
                return True
        elif path == pat or path.startswith(pat + "/"):
            return True
    return False


def is_test_path(path: str) -> bool:
    """Whether path matches a TEST_PATHSPECS glob (`**/` any directories, `/**` anything below, `*` within a name)."""
    for g in TEST_PATHSPECS:
        rx = re.escape(g[len(":(glob)"):]).replace(r"\*\*/", "(?:.*/)?").replace(r"/\*\*", "/.*").replace(r"\*", "[^/]*")
        if re.fullmatch(rx, path):
            return True
    return False


def _old_source(repo_path: str, base_sha: str, path: str) -> Optional[str]:
    if not (repo_path and base_sha):
        return None
    try:
        r = subprocess.run(["git", "-C", repo_path, "show", "%s:%s" % (base_sha, path)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _apply_hunks(old: str, lines: List[str]) -> Optional[str]:
    """The text old becomes under a file's hunk lines, or None when a hunk does not fit it."""
    src, out, pos = old.splitlines(), [], 0
    for l in lines:
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+", l)
        if m:
            at = int(m.group(1)) - (0 if m.group(2) == "0" else 1)
            if at < pos or at > len(src):
                return None
            out += src[pos:at]
            pos = at
        elif l.startswith("\\"):
            continue
        elif l[:1] in ("+",):
            out.append(l[1:])
        elif l[:1] in ("-", " ", ""):
            if pos >= len(src) or src[pos] != l[1:]:
                return None
            out += [l[1:]] if l[:1] != "-" else []
            pos += 1
    return "\n".join(out + src[pos:])


def _test_names(source: str) -> Optional["collections.Counter[str]"]:
    """Qualified names (enclosing classes and functions, then the name) of the test definitions in source; None when it does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    names: "collections.Counter[str]" = collections.Counter()

    def walk(node: ast.AST, prefix: str) -> None:
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not isinstance(c, ast.ClassDef) and c.name.startswith("test"):
                    names[prefix + c.name] += 1
                walk(c, prefix + c.name + ".")
            else:
                walk(c, prefix)
    walk(tree, "")
    return names


def added_tests(files: List[Dict[str, Any]], repo_path: str = "", base_sha: str = "") -> List[str]:
    """Added test files, and test definitions a changed test file has more of than at base_sha (every added `def test` line when that cannot be compared)."""
    out = []
    for f in files:
        path = f["paths"][-1]
        if not is_test_path(path):
            continue
        if f["new"]:
            out.append(path)
            continue
        found: Optional[List[str]] = None
        old = _old_source(repo_path, base_sha, f["paths"][0]) if path.endswith(".py") else None
        new = _apply_hunks(old, f["lines"]) if old is not None else None
        before, after = (_test_names(old), _test_names(new)) if new is not None else (None, None)
        if before is not None and after is not None:
            found = sorted((after - before).elements())
        if found is None:
            found = [m.group(1) for l in f["lines"] for m in [re.match(r"^\+\s*(?:async\s+)?def\s+(test\w*)", l)] if m]
        out += ["%s::%s" % (path, n) for n in found]
    return out


def check_patch(patch: str, allowed: List[str], max_lines: int, guard: Optional[List[Dict[str, Any]]] = None, refuse_tests: bool = False,
                repo_path: str = "", base_sha: str = "") -> Dict[str, Any]:
    files = patch_files(patch)
    changed = sorted({p for f in files for p in f["paths"]})
    quoted = {p for f in files if f["quoted"] for p in f["paths"]}  # git C-quoted the name: its exact bytes are unknown here
    outside = [p for p in changed if p in quoted or not path_allowed(p, allowed)]
    size = sum(f["add"] + f["del"] for f in files)
    res = {"files": changed, "outside": outside, "size": size, "add": sum(f["add"] for f in files),
           "del": sum(f["del"] for f in files), "ok": True, "reason": "", "guarded": guard_hits(files, guard or []),
           "added_tests": added_tests(files, repo_path, base_sha) if refuse_tests else []}
    if not files:
        res.update(ok=False, reason="empty")
    elif outside:
        res.update(ok=False, reason="path_violation")
    elif res["guarded"]:
        res.update(ok=False, reason="must_not_change")
    elif res["added_tests"]:
        res.update(ok=False, reason="added_test")
    elif size > max_lines:
        res.update(ok=False, reason="diff_cap")
    return res


def _may_meet(x: str, y: str) -> bool:
    """False only when the literal text before the first or after the last wildcard proves the patterns disjoint."""
    if x == y or y.startswith(x.rstrip("/") + "/") or x.startswith(y.rstrip("/") + "/"):
        return True
    wild = re.compile(r"\*|\?|\[[^\]]*\]")
    if not (wild.search(x) or wild.search(y)):
        return False
    px, py = wild.split(x, 1)[0], wild.split(y, 1)[0]
    if not (wild.search(x) and wild.search(y)):
        return px.startswith(py) or py.startswith(px)  # a plain entry also covers everything below it
    sx, sy = wild.split(x)[-1], wild.split(y)[-1]
    return (px.startswith(py) or py.startswith(px)) and (sx.endswith(sy) or sy.endswith(sx))


def touches_paths(allowed: List[str], patterns: List[str], is_dir: Optional[Callable[[str], bool]] = None) -> List[str]:
    """Allowed entries that can change a file under patterns; a plain entry stands for itself, and for everything below it
    only when it ends with "/" or is_dir (a directory at the base) says so."""
    wild = re.compile(r"[*?\[]")
    below = {a: a.endswith("/") or bool(is_dir and is_dir(a)) for a in dict.fromkeys(allowed) if not wild.search(a)}
    return ["%s ~ %s" % (a, p) for a in allowed for p in patterns if
            (_may_meet(a, p) if wild.search(a) else path_allowed(a, [p]) or (below[a] and _may_meet(a.rstrip("/") + "/*", p)))]


def paths_overlap(a: List[str], b: List[str]) -> List[str]:
    """Pairs of allowed-path patterns that can name the same file."""
    return ["%s ~ %s" % (x, y) for x in a for y in b if _may_meet(x, y)]


# ---------------------------------------------------------------- errors, fingerprints, hints

ERR_RE = re.compile(r"(FAILED|ERROR|Error|error:|AssertionError|assert |Traceback|^E\s{2,}|failed|Exception)")
PYTEST_FINAL_RE = re.compile(r"^=* ?\d+ (failed|passed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.* in [\d.]+s\b")


def env_failure(log: str, rules: List[Dict[str, str]]) -> str:
    """The rdispatch.json env_verify cause when pytest ran last and every failed or errored test ends in one rule, else ""."""
    lines = [x.rstrip() for x in log.splitlines()]
    shown = [x for x in lines if x.strip()]
    entries = [x for x in lines if re.match(r"^(FAILED|ERROR) \S", x)]
    if not rules or not shown or not PYTEST_FINAL_RE.match(shown[-1]) or not entries:
        return ""
    sections = pfail.failure_sections(lines)
    if len(sections) != len(entries):
        return ""
    causes = set()
    for sec in sections:
        end = pfail.section_end(sec)
        hit = next((r["cause"] for r in rules if end and end == (r["file"], r["exception"]) and any(r["text"] in x for x in sec)), None)
        if hit is None:
            return ""
        causes.add(hit)
    return "; ".join(sorted(causes))


def compress_error(log: str, limit: int) -> str:
    lines = log.splitlines()
    pick: List[str] = []
    for i, l in enumerate(lines):
        if "short test summary info" in l:
            pick = [x for x in lines[i + 1:] if x.strip()]
            break
    if not pick:
        pick = [l for l in lines if ERR_RE.search(l)] or lines[-12:]
    seen, out = set(), []
    for l in pick:
        s = l.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s[:240])
    text = "\n".join(out)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def volatile_free(compressed: str) -> str:
    """The error text with only run-to-run noise (durations, memory addresses) masked; every other number stays."""
    s = re.sub(r"0x[0-9a-fA-F]+", "0xH", compressed)
    return re.sub(r"\b\d+(\.\d+)?s\b|\(\d+:\d\d:\d\d\)", "T", s)


def fingerprint(compressed: str) -> str:
    norm = set()
    for l in compressed.splitlines():
        s = re.sub(r"0x[0-9a-fA-F]+|\b[0-9a-f]{7,}\b", "H", l)
        s = re.sub(r"\d+(\.\d+)?", "N", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s:
            norm.add(s)
    return hashlib.sha1("\n".join(sorted(norm)).encode("utf-8")).hexdigest()[:12] if norm else "none"


def negative_hint(model: str, reason: str, detail: str, limit: int) -> str:
    text = "An earlier attempt (%s) was refused: %s; %s" % (model, reason, " ".join(detail.split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- task body

def interface_summary(path: str, source: str, limit: int) -> List[str]:
    if not path.endswith(".py"):
        return source.splitlines()[:min(limit, 40)]
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source.splitlines()[:min(limit, 40)]
    out: List[str] = []

    def sig(n: Any, indent: str) -> None:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ret = " -> %s" % ast.unparse(n.returns) if n.returns else ""
            doc = (ast.get_docstring(n) or "").strip().splitlines()[:1]
            out.append("%s%sdef %s(%s)%s%s" % (indent, "async " if isinstance(n, ast.AsyncFunctionDef) else "", n.name,
                                             ast.unparse(n.args), ret, ("  # " + doc[0][:100]) if doc else ""))
        elif isinstance(n, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in n.bases)
            out.append("%sclass %s%s:" % (indent, n.name, "(%s)" % bases if bases else ""))
            for c in n.body:
                if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)) and not c.name.startswith("__") or \
                        isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)) and c.name == "__init__":
                    sig(c, indent + "    ")
    for n in tree.body:
        sig(n, "")
    return out[:limit]


def git_show(repo_path: str, base: str, path: str) -> str:
    r = subprocess.run(["git", "-C", repo_path, "show", "%s:%s" % (base, path)], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise Refuse("cannot read %s at %s: %s" % (path, base[:12], r.stderr.strip()[:160]))
    return r.stdout


def context_section(spec: Dict[str, Any], repo_path: str, base: str, limit: int) -> List[str]:
    ctx = spec.get("context") or {}
    out: List[str] = []
    budget = limit
    for path in ctx.get("interfaces") or []:
        lines = interface_summary(path, git_show(repo_path, base, path), budget)
        budget -= len(lines)
        out += ["### Interface of `%s`" % path, "```", *lines, "```"]
        if budget <= 0:
            break
    for sl in ctx.get("slices") or []:
        if budget <= 0:
            out.append("(context budget of %d lines reached; remaining slices omitted)" % limit)
            break
        path, rng = sl.get("path"), str(sl.get("lines") or "1-80")
        m = re.fullmatch(r"(\d+)-(\d+)", rng)
        if not path or not m:
            raise Refuse("context slice needs path and lines 'A-B': %r" % sl)
        a, b = int(m.group(1)), int(m.group(2))
        src = git_show(repo_path, base, path).splitlines()
        b = min(b, len(src), a + budget - 1)
        budget -= b - a + 1
        out += ["### `%s` lines %d-%d" % (path, a, b), "```", *src[a - 1:b], "```"]
    return (["## Context (at the base commit)", *out, ""]) if out else []


def seed_patch(cfg: Dict[str, Any], spec: Dict[str, Any], base_sha: str) -> Tuple[Optional[bytes], str]:
    """The last patch spec.seed_dispatch kept, which must have been made at the same base; (None, "") without that key."""
    did = spec.get("seed_dispatch")
    if not did:
        return None, ""
    _, st = find_state(cfg, did)
    if st.get("status") not in FINAL:
        raise Refuse("seed_dispatch %s is still %s" % (did, st.get("status")))
    if st.get("base_sha") != base_sha:
        raise Refuse("seed_dispatch %s ran at base %s, not at this spec's base %s" % (did, str(st.get("base_sha"))[:12], base_sha[:12]))
    path = next((a["patch"] for a in reversed(st.get("attempts") or []) if a.get("patch")), "")
    data = open(path, "rb").read() if path and os.path.isfile(path) else b""
    if not data.strip():
        raise Refuse("seed_dispatch %s kept no non-empty patch" % did)
    return data, path


def design_record_text(rid: str) -> str:
    """The body of design record rid from records.py; refuses the dispatch when it cannot be read or is empty."""
    try:
        r = subprocess.run([sys.executable, os.path.expanduser("~/.claude/tools/records.py"), "get", rid], capture_output=True, text=True, timeout=60)
        body = str(((json.loads(r.stdout) if r.returncode == 0 else {}).get("data") or {}).get("body") or "").strip()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        body = ""
    if not body:
        raise Refuse("spec.design_record %s cannot be read or has no body; the executor needs its text" % rid)
    return body


def task_body(spec: Dict[str, Any], att: Dict[str, Any], context: List[str]) -> str:
    goal = spec["goal"].strip()
    L = ["# Task: %s" % goal.splitlines()[0][:120], "",
         "Dispatched by rdispatch %s, attempt %d (%s %s)." % (att["dispatch"], att["n"], att["model"], att["effort"]),
         "Rulings: %s." % (", ".join(spec["rulings"]) or "none"), "", "## Goal", goal, ""]
    if spec.get("design_record"):
        L += ["## Design record %s" % spec["design_record"], design_record_text(spec["design_record"]), ""]
    if spec["steps"]:
        L += ["## Steps", *["%d. %s" % (i + 1, s) for i, s in enumerate(spec["steps"])], ""]
    L += ["## Files you may change",
          "Only these paths (a file or directory with everything below it, or a glob). A change to any other path is refused and the attempt is discarded:",
          *["- `%s`" % p for p in spec["allowed_write_paths"]], ""]
    if spec.get("must_not_change"):
        L += ["## Must not change",
              "A change that touches any of these (a path, a directory, or `path::function` for one function's lines) is refused:",
              *["- `%s`" % p for p in spec["must_not_change"]], ""]
    if spec.get("red_test"):
        L += ["## Red tests",
              "These pytest node ids must pass on your change and fail on the code before it:", *["- `%s`" % t for t in spec["red_test"]],
              "After you exit, the dispatcher runs them on your checkout, where each must pass, and on a copy of the base commit that has only "
              "your test-file changes (test_*.py, *_test.py, conftest.py, files under tests/ or test/, and the files of these ids), where each "
              "must end failed through a failing assertion. An import or collection error, a skip, or a test that is not collected does not "
              "count as failed.", ""]
    L += ["## Acceptance",
          "After you exit, the dispatcher runs this command in your checkout, outside your sandbox, and accepts the change only on exit code 0:",
          "`%s`" % spec["verify_cmd"],
          *(["Do not run pytest or any test suite: tests run only after the pushed head's review passes."
             + (" Check with mypy --strict on the changed files and the repository's static checks." if spec.get("run_checks", True) else "")]
            if spec.get("review_first") else []),
          *(["Run it yourself before you finish. Do not weaken tests or checks to make it pass unless a step says so."] if spec.get("run_checks", True) else
            ["Run no tests and no checks: no test suites, linters or structure checks, even where the repository's own instructions ask for them. "
             "The dispatcher runs the acceptance command after you exit."]), "",
          "## Limits",
          "%sThe diff may have at most %d changed lines. Leave the changes uncommitted in the working tree." % (
              limit_clause(spec), spec["max_diff_lines"]),
          "Review-round budget: %d reviewed heads. At that budget stop, change nothing more and report in not_done that the redesign packet is due "
          "(workflow section 5)." % spec.get("review_round_budget", LIMITS["review_round_budget"]), ""]
    L += context
    if spec.get("seed_dispatch") and not att.get("error"):
        L += ["## Starting point", "This checkout already holds the change that dispatch %s made for this goal. Run the acceptance command first; "
              "change files only where it fails." % spec["seed_dispatch"], ""]
    if att.get("error"):
        why = {"green": "A red test did not pass on your change:", "red": "A red test did not fail on the base commit with only your test-file changes:",
               "report": "Your report.json was missing or invalid:"}.get(att.get("repair_kind") or "", "The acceptance command failed with:")
        L += ["## Repair round %d" % att["repair"],
              "Your previous attempt's changes are already applied in this checkout. " + why,
              "```", att["error"], "```", "Fix the cause and keep the rest of the change.", ""]
    if att.get("hint"):
        L += ["## Note from an earlier attempt", att["hint"], ""]
    L += ["## Report",
          "Before you finish, write `report.json` in the directory that holds this task file (task.md), one JSON object of this shape:",
          "`%s`" % REPORT_SHAPE,
          "changed: one entry per changed place, with its file, the line and why. red: per red test, its outcome on the base code "
          "(failed, with the assertion line as evidence_line); an empty list without red tests. %s; cmd \"\" and zeros if you ran none. "
          "pins_to_rerecord: hash pins your change makes stale. not_done: what you left undone. A missing or invalid report.json fails the attempt."
          % ("green: the last static check you ran (mypy --strict or the repository's static checks) and its pass and fail counts" if spec.get("review_first")
             else "green: the last test command you ran and its pass and fail counts"), "",
          "## Final message", "At most 10 lines: what changed and the acceptance command's result."]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- providers

class Provider:
    """Adapter interface; every method that talks to a node raises InfraError on node, network or API trouble."""
    name = "base"

    def available(self, model: str, now: float) -> Tuple[bool, str]:
        return True, ""

    def nodes(self, repo: str) -> List[Tuple[str, int]]:
        """Candidate nodes with free slots, best first."""
        return []

    def live_count(self) -> int:
        """Runs of this provider's slot class live now; the ladder orders a balance group by it."""
        return 0

    def launch(self, att: Dict[str, Any], node: str, body: str, verify_cmd: str, seed: Optional[bytes]) -> Dict[str, Any]:
        raise NotImplementedError

    def poll(self, h: Dict[str, Any]) -> Dict[str, Any]:
        """{phase: running|gate|exited|lost, steps: int, exit_code, exit_line}."""
        raise NotImplementedError

    def abort(self, h: Dict[str, Any], reason: str) -> None:
        raise NotImplementedError

    def fetch_patch(self, h: Dict[str, Any]) -> bytes:
        raise NotImplementedError

    def run_files(self, h: Dict[str, Any], names: List[str]) -> Dict[str, Optional[str]]:
        raise NotImplementedError

    def gate(self, h: Dict[str, Any], go: str) -> None:
        raise NotImplementedError

    def verify_result(self, h: Dict[str, Any]) -> Tuple[Optional[int], str]:
        raise NotImplementedError

    def integrity(self, h: Dict[str, Any]) -> bool:
        return True

    def exit_class(self, h: Dict[str, Any], p: Dict[str, Any]) -> Optional[str]:
        """Infra kind of a non-clean exit, or None when the worker itself ended."""
        return None

    def usage(self, h: Dict[str, Any]) -> Dict[str, int]:
        return {}

    def finish(self, h: Dict[str, Any], accepted: bool, apply: bool, reason: str) -> str:
        return ""


LOAD_PROBE = "echo \"LOADCORES $(python3 -c 'import os;print(os.getloadavg()[0], os.cpu_count())' 2>/dev/null)\"\n"


def load_full(text: str) -> bool:
    """True when the probe's 1-minute load is at or above the node's core count."""
    m = re.search(r"^LOADCORES ([\d.]+) (\d+)\s*$", text, re.M)
    return bool(m) and float(m.group(1)) >= int(m.group(2))


def launch_failure_kind(rc: int, text: str) -> Optional[str]:
    """Infra kind of a failed local-agents-run launch, or None for a refusal; a timeout without ssh errors is local queueing, not a down node."""
    if re.search(r"runs active on \S+ \(limit|runs active \(limit|Codex runs active on|at or above its \d+ cores|another `codex-local.py run` held", text):
        return "busy"
    if re.search(r"cannot reach host|shipping to|starting the run on|returned no home|ssh timed out", text):
        return "down"
    return "busy" if rc == 124 else None


def in_peak(now: float, peak: Dict[str, Any]) -> bool:
    t = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    if t.weekday() not in (peak.get("weekdays") or []):
        return False
    minutes = t.hour * 60 + t.minute
    for rng in peak.get("ranges") or []:
        a, b = rng.split("-")
        lo, hi = (int(a[:2]) * 60 + int(a[3:5])), (int(b[:2]) * 60 + int(b[3:5]))
        if lo <= minutes < hi:
            return True
    return False


def load_local_agents_run() -> Any:
    spec = importlib.util.spec_from_file_location("local_agents_run_engine", LOCAL_AGENTS_RUN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class CodexProvider(Provider):
    """Codex models on the build nodes through local-agents-run.py (subprocess for run/report/retire, imported helpers for probes)."""
    name = "codex"
    engine = "codex"
    runs_memo: Dict[str, Any] = {}  # one read of the local run list per ladder; Dispatcher.ladder clears it

    def __init__(self, cfg: Dict[str, Any], health: Health, logdir_of: Callable[[Dict[str, Any]], str]):
        self.cfg, self.health, self.logdir_of = cfg, health, logdir_of
        self.lim = cfg["limits"]
        self._cl: Any = None
        self.api_re = re.compile("|".join(cfg["api_error_patterns"]), re.I)

    @property
    def cl(self) -> Any:
        if self._cl is None:
            self._cl = load_local_agents_run()
        return self._cl

    def fresh(self, fn: str, *args: Any) -> Any:
        """Call a local-agents-run helper that re-reads its config files, reloading local-agents-run once if it refuses them.

        An install can give those files a field that only the new local-agents-run.py accepts, while this process still holds the old module.
        """
        try:
            return getattr(self.cl, fn)(*args)
        except SystemExit:
            self._cl = None
            return getattr(self.cl, fn)(*args)

    def available(self, model: str, now: float) -> Tuple[bool, str]:
        try:
            models = self.cl.load_models()
        except SystemExit as e:
            return False, "Codex models cache unreadable: %s" % e
        if model not in models:
            return False, "model %s not in the Codex models cache" % model
        if self.engine == "codex" and hasattr(self.cl, "quota_gate"):  # a spent weekly quota skips Codex rungs; pi rungs still run
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    self.cl.quota_gate(argparse.Namespace(engine="codex", dry_run=False))
            except SystemExit:
                return False, (err.getvalue().strip().splitlines() or ["Codex weekly quota gate closed"])[-1]
        return True, ""

    slot_class = "codex"

    def slot_limit(self, h: Dict[str, Any], node: str = "") -> int:
        n = ranged_slots(self.cfg["providers"].get(self.name) or {}, node)
        return h["max_runs"] if n is None else n

    def nodes(self, repo: str) -> List[Tuple[str, int]]:
        pc = self.cfg["providers"].get(self.name, {})
        allow, flag = pc.get("nodes") or [], (pc.get("host_flag_by_repo") or {}).get(repo)
        registry = self.fresh("enabled_hosts" if hasattr(self.cl, "enabled_hosts") else "load_hosts")
        cl = self.cl
        hosts = {n: h for n, h in registry.items()
                 if (not allow or n in allow) and h.get("enabled", True) and not h.get("reverted") and not h.get("cloud")
                 and not h.get("local_shell")  # local-agents-run refuses --verify-file there, and every launch carries one
                 and (not flag or h.get(flag)) and (self.engine == "codex" or h.get(self.engine))}
        out: Dict[str, int] = {}

        def probe(name: str, h: Dict[str, Any]) -> None:
            if self.health.cooling(name):
                return
            scan = '"%s"/*/' % cl.remote_path(h["work_root"], "$HOME").rstrip("/")
            r = cl.ssh_run(h, "bash -s", (LOAD_PROBE + cl.probe_script(h, [], scan=scan)).encode(), timeout=30)
            if r.returncode:
                self.health.fail(name, "down", cl.ssh_err(r))
                return
            if load_full(cl.ssh_text(r)):  # local-agents-run refuses a launch at this load, so skip the node rather than spend an attempt
                return
            info = cl.parse_probe(cl.ssh_text(r))
            live = [d for d, x in info["runs"].items() if x["alive"] and not x["exit"]]
            other = cl.foreign_codex(info["ps"], cl.remote_path(h["work_root"], info["home"]))
            classes = cl.live_slot_classes(name, live)
            mine = [d for d in live if classes[d] == self.slot_class]
            out[name] = self.slot_limit(h, name) - len(mine) - (0 if self.engine != "codex" else len(other))
        threads = [threading.Thread(target=probe, args=(n, h)) for n, h in hosts.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        return sorted(((n, f) for n, f in out.items() if f > 0), key=lambda kv: (-kv[1], kv[0]))

    def live_count(self) -> int:
        allow = (self.cfg["providers"].get(self.name) or {}).get("nodes") or []
        try:
            self.cl.refresh_hosts()  # records the exits of detached runs, which have no local exit line yet
            if "runs" not in CodexProvider.runs_memo:
                CodexProvider.runs_memo["runs"] = self.cl.host_runs_local()
            runs, seen = CodexProvider.runs_memo["runs"], self.cl.load_host_cache()["hosts"]
        except (SystemExit, OSError):
            return 0
        return sum(1 for h, ms in runs.items() if not allow or h in allow for m in ms if self.cl.run_slot_class(m) == self.slot_class
                   and not self.cl.same_run_ended(((seen.get(h) or {}).get("runs") or {}).get(m["remote_dir"]) or {}, m.get("pid")))

    def _ssh(self, h: Dict[str, Any], script: str, timeout: int = 60, stdin_extra: bytes = b"") -> Any:
        host = h.get("host") or self.fresh("host_cfg", h["node"])
        return self.cl.ssh_run(host, "bash -s", script.encode() + stdin_extra, timeout=timeout)

    def launch(self, att: Dict[str, Any], node: str, body: str, verify_cmd: str, seed: Optional[bytes]) -> Dict[str, Any]:
        repo, task = att["repo"], att["task"]
        cfg_repo, tdir, tfile = self.fresh("task_paths", repo, task)
        host = self.fresh("host_cfg", node)  # kept in the handle: polls must not re-read a hosts file a later install may change
        cl = self.cl
        rid = cl.task_rid(repo, task)
        rec_mod, con = cl.records_store()
        rec = rec_mod.get_record(con, rid)
        con.close()
        if os.path.exists(tdir) or (rec and not att.get("reuse")):
            raise Refuse("record %s or %s already exists; pick a new spec.task" % (rid, tdir))
        logdir = self.logdir_of(att)
        vfile = os.path.join(logdir, "verify.sh")
        with open(vfile, "w", encoding="utf-8") as f:
            f.write("set -o pipefail\n%s\n" % verify_cmd)
        cmd = [PY, LOCAL_AGENTS_RUN, "run", task, "--repo", repo, "--base", att["base_sha"], "--branch", att["branch"],
               "--model", self.worker_model(att), "--effort", att["effort"], "--host", node, "--no-wait",
               "--verify-file", vfile, "--verify-timeout", str(self.lim["verify_timeout_sec"]),
               "--verify-gate-sec", str(self.lim["verify_gate_sec"])]
        if self.engine != "codex":
            cmd += ["--engine", self.engine]
        for k in ("item", "dest", "allow_duplicate"):
            if att.get(k):
                cmd += ["--" + k.replace("_", "-"), att[k]]
        for rel in att.get("artifacts") or []:
            cmd += ["--artifact", rel]
        wt = branch_worktree(cfg_repo["repo"], att["branch"])
        if wt:
            cmd += ["--wt", wt]
        if seed:
            sfile = os.path.join(logdir, "seed.patch")
            with open(sfile, "wb") as f:
                f.write(seed)
            cmd += ["--seed-patch", sfile]
        env = dict(os.environ, CODEX_HOST_LOAD_WAIT_S=str(self.lim["launch_wait_sec"]), RDISPATCH_ID=att["dispatch"])
        if "--slot-limit" in run_flags():  # the launcher's slot wait uses the same per-node limit the scheduler admitted on
            cmd += ["--slot-limit", str(self.slot_limit(host, node))]
        if "--quotes-checked" in run_flags():  # rdispatch checked its own text for 「」; context slices and logs may quote UI text
            cmd += ["--quotes-checked"]
        if "--gate-only" in run_flags():  # the launch gates refuse before the task record is written, so a refusal leaves none behind
            try:
                g = subprocess.run(cmd + ["--gate-only"], capture_output=True, text=True, env=env, timeout=self.lim["launch_timeout_sec"])
            except subprocess.TimeoutExpired:
                raise InfraError("busy", node, "local-agents-run run --gate-only timed out after %ss" % self.lim["launch_timeout_sec"], reusable=True)
            if g.returncode:
                glast = ((g.stderr + g.stdout).strip().splitlines() or ["rc=%d" % g.returncode])[-1][:300]
                gkind = launch_failure_kind(g.returncode, g.stderr + g.stdout)
                if gkind:
                    raise InfraError(gkind, node, glast, reusable=True)
                raise Refuse("local-agents-run refused the launch: %s" % glast)
        if rec:  # an earlier attempt of this dispatch wrote it, then its launch started no run
            try:
                r = subprocess.run([PY, cl.RECORDS_PY, "task-update", rid, "--body-file", "-", "--reason", "rdispatch %s retry" % att["dispatch"]],
                                   input=body, encoding="utf-8", capture_output=True, timeout=120,
                                   env=dict(os.environ, RECORDS_ACTOR=os.environ.get("RECORDS_ACTOR") or "rdispatch"))
            except subprocess.TimeoutExpired:
                raise Refuse("records.py task-update %s timed out; the update may have committed, check the record before retrying" % rid)
            if r.returncode:
                raise Refuse("records.py task-update %s failed: %s" % (rid, (r.stderr or r.stdout).strip()[-200:]))
        else:
            rec_mod, con = cl.records_store()
            rec_mod.task_put(con, rid, body, os.environ.get("RECORDS_ACTOR") or "rdispatch", "rdispatch %s" % att["dispatch"],
                             path=tfile, repo=repo, task=task)
            con.close()
        log = os.path.join(logdir, "launch.log")
        with open(log, "wb") as lf:
            p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env)
            deadline = time.monotonic() + self.lim["launch_timeout_sec"]
            while True:
                left = deadline - time.monotonic()
                try:
                    rc = p.wait(timeout=min(5, left) if left > 0 else 5)
                    break
                except subprocess.TimeoutExpired:
                    # Once run-meta names the remote dir, local-agents-run is starting the run (ssh step capped at 300 s): killing it would orphan the run.
                    if time.monotonic() < deadline or (cl.load_meta(tdir).get("remote_dir") and time.monotonic() < deadline + LAUNCH_GRACE_SEC):
                        continue
                    p.kill()
                    p.wait()
                    rc = 124
                    break
        with open(log, encoding="utf-8", errors="replace") as f:
            text = f.read()
        meta = cl.load_meta(tdir)
        if rc or not meta.get("remote_dir"):
            last = (text.strip().splitlines() or ["rc=%d" % rc])[-1]
            kind = launch_failure_kind(rc, text)
            if kind:
                raise InfraError(kind, node, last if rc != 124 else "launch timed out after %ss: %s" % (self.lim["launch_timeout_sec"], last),
                                 reusable=not meta.get("remote_dir") and not os.path.exists(tdir))
            raise Refuse("local-agents-run refused the launch: %s" % last[:300])
        return {"node": node, "host": host, "task": task, "repo": repo, "tdir": tdir, "rdir": meta["remote_dir"], "pid": meta["pid"],
                "base_sha": meta.get("base_sha") or att["base_sha"], "gate": meta["gate_dir"] + "/" + task,
                "repo_dir": meta.get("repo_dir"), "run_sh_sha256": meta.get("run_sh_sha256"),
                "verify_sha256": hashlib.sha256(open(vfile, "rb").read()).hexdigest(), "logdir": logdir, "lost": 0, "dead": 0}

    def worker_model(self, att: Dict[str, Any]) -> str:
        return att["model"]

    def tokens_capped(self) -> bool:
        """Whether polls read live input tokens: a pi-engine run under an idle_abort_input_tokens cap."""
        pl = (getattr(self, "pcfg", None) or {}).get("limits") or {}
        return self.engine == "pi" and pl.get("idle_abort_input_tokens", self.lim.get("idle_abort_input_tokens")) is not None

    def poll(self, h: Dict[str, Any]) -> Dict[str, Any]:
        d, g = shlex.quote(h["rdir"]), shlex.quote(h["gate"])
        script = "\n".join([
            "[ -d %s ] || echo MISSING" % d,
            "echo \"EXIT $(cat %s/exit-status 2>/dev/null)\"" % d,
            "if kill -0 %d 2>/dev/null; then echo ALIVE 1; else echo ALIVE 0; fi" % int(h["pid"]),
            "[ -e %s.wait ] && echo WAIT" % g,
            "[ -e %s.go ] && echo GO" % g,
            "echo \"STEPS $(grep -cE %s %s/events.jsonl 2>/dev/null)\"" % (shlex.quote(STEP_RE), d),
            "echo \"IDLE $(python3 -c %s %s/events.jsonl %s/pi-events.jsonl 2>/dev/null)\"" % (shlex.quote(IDLE_PY), d, d),
            # DIFF only when the checkout, base commit and every untracked file read cleanly; no line disables the idle abort for this poll
            "r=''; for x in %s/src/%s %s/src/*/; do [ -e \"$x/.git\" ] && { r=$x; break; }; done; "
            "[ -n \"$r\" ] && git -C \"$r\" rev-parse -q --verify %s^{commit} >/dev/null 2>&1 && "
            "s=$(set -o pipefail; { git -C \"$r\" diff --binary %s && cd \"$r\" && git ls-files -z -o --exclude-standard | sort -z | xargs -0 cksum; } 2>/dev/null | cksum) && "
            "echo \"DIFF $s\"" % (
                d, shlex.quote(h["repo_dir"] or "") if h.get("repo_dir") else "__none__", d, shlex.quote(h["base_sha"]), shlex.quote(h["base_sha"])),
            "true",
        ]) + "\n"
        if self.tokens_capped():
            script += "echo \"TOKENS $(python3 -c %s %s/pi-events.jsonl 2>/dev/null)\"\n" % (shlex.quote(TOKENS_PY), d)
        r = self._ssh(h, script, timeout=30)
        if r.returncode:
            h["lost"] += 1
            return {"phase": "lost" if h["lost"] >= self.lim["lost_polls"] else "running", "steps": h.get("steps", 0)}
        h["lost"] = 0
        out = self.cl.ssh_text(r)
        m = re.search(r"^STEPS (\d+)", out, re.M)
        h["steps"] = int(m.group(1)) if m else h.get("steps", 0)
        m = re.search(r"^IDLE (\d+)", out, re.M)
        h["idle_s"] = int(m.group(1)) if m else None
        m = re.search(r"^TOKENS (\d+)", out, re.M)
        h["tokens"] = int(m.group(1)) if m else h.get("tokens", 0)
        diff = re.search(r"^DIFF (\d+ \d+)$", out, re.M)
        if diff and diff.group(1) != h.get("diff_sig"):
            h["diff_sig"], h["diff_at"], h["diff_tokens"] = diff.group(1), time.time(), h["tokens"]
        ex = re.search(r"^EXIT (.*)$", out, re.M)
        line = ex.group(1).strip() if ex else ""
        if "MISSING" in out.split():
            return {"phase": "exited", "steps": h["steps"], "exit_code": None, "exit_line": "remote dir missing"}
        if line:
            code = self.cl.exit_code_of(line)
            return {"phase": "exited", "steps": h["steps"], "exit_code": code, "exit_line": line}
        alive = re.search(r"^ALIVE 1", out, re.M) is not None
        if re.search(r"^WAIT$", out, re.M) and not re.search(r"^GO$", out, re.M) and not h.get("gated"):
            return {"phase": "gate", "steps": h["steps"]}
        if not alive:
            h["dead"] += 1
            if h["dead"] >= 2:
                return {"phase": "exited", "steps": h["steps"], "exit_code": None, "exit_line": "ended without an exit-status file"}
        return {"phase": "running", "steps": h["steps"], "idle_s": h.get("idle_s"),
                "diff_idle_s": time.time() - h["diff_at"] if diff and h.get("diff_at") else 0,
                "diff_idle_tokens": h["tokens"] - h.get("diff_tokens", h["tokens"]) if diff and h.get("diff_at") else 0}

    def abort(self, h: Dict[str, Any], reason: str) -> None:
        d, g = h["rdir"], h["gate"]
        self._ssh(h, ": > %s.abort\npkill -TERM -f -- %s || true\n" % (shlex.quote(g), shlex.quote("--events %s/events.jsonl" % d)))

    def fetch_patch(self, h: Dict[str, Any]) -> bytes:
        src = "%s/src/%s" % (h["rdir"], h["repo_dir"])
        r = self._ssh(h, "cd %s && git add -N . && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.quotepath GIT_CONFIG_VALUE_0=false git diff --binary %s\n" % (shlex.quote(src), shlex.quote(h["base_sha"])), timeout=300)
        if r.returncode:
            raise InfraError("down", h["node"], "cannot read the node checkout: %s" % self.cl.ssh_err(r))
        return r.stdout if isinstance(r.stdout, bytes) else str(r.stdout).encode()

    def run_files(self, h: Dict[str, Any], names: List[str]) -> Dict[str, Optional[str]]:
        """Text of files below the run directory on the node (the last 200 kB of each); None for a missing file."""
        py = ("import json,os,sys\nd=sys.argv[1]\nout={}\nfor n in sys.argv[2:]:\n p=os.path.join(d,n)\n"
              " out[n]=open(p,'rb').read()[-200000:].decode('utf-8','replace') if os.path.isfile(p) else None\nprint(json.dumps(out))")
        r = self._ssh(h, "python3 -c %s %s %s\n" % (shlex.quote(py), shlex.quote(h["rdir"]), " ".join(shlex.quote(n) for n in names)), timeout=120)
        if r.returncode:
            raise InfraError("down", h["node"], "cannot read the run directory: %s" % self.cl.ssh_err(r))
        try:
            return json.loads(self.cl.ssh_text(r).strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise InfraError("down", h["node"], "unreadable run-directory listing")

    def gate(self, h: Dict[str, Any], go: str) -> None:
        g = shlex.quote(h["gate"])
        r = self._ssh(h, "printf %%s %s > %s.go.tmp && mv %s.go.tmp %s.go\n" % (go, g, g, g))
        if r.returncode:
            raise InfraError("down", h["node"], "cannot write the go file: %s" % self.cl.ssh_err(r))
        h["gated"] = go

    def verify_result(self, h: Dict[str, Any]) -> Tuple[Optional[int], str]:
        g, d = shlex.quote(h["gate"]), shlex.quote(h["rdir"])
        r = self._ssh(h, "echo \"RC $(cat %s.verify-rc 2>/dev/null)\"\necho ---\ntail -c 400000 %s/verify.log 2>/dev/null || true\n" % (g, d), timeout=120)
        if r.returncode:
            raise InfraError("down", h["node"], "cannot read the verify result: %s" % self.cl.ssh_err(r))
        text = self.cl.ssh_text(r)
        head, _, log = text.partition("\n---\n")
        m = re.search(r"RC (-?\d+)", head)
        with open(os.path.join(h["logdir"], "verify.log"), "w", encoding="utf-8") as f:
            f.write(log)
        return (int(m.group(1)) if m else None), log

    def integrity(self, h: Dict[str, Any]) -> bool:
        py = "import hashlib,sys\nfor p in sys.argv[1:]: print(hashlib.sha256(open(p,'rb').read()).hexdigest())"
        r = self._ssh(h, "python3 -c %s %s/run.sh %s.verify.sh\n" % (shlex.quote(py), shlex.quote(h["rdir"]), shlex.quote(h["gate"])))
        got = self.cl.ssh_text(r).split()
        return not r.returncode and got == [h["run_sh_sha256"], h["verify_sha256"]]

    def exit_class(self, h: Dict[str, Any], p: Dict[str, Any]) -> Optional[str]:
        code, line = p.get("exit_code"), p.get("exit_line") or ""
        if code == 0:
            return None
        if code is None:
            return "lost"
        if code == 70:
            return "env"
        if code == 124:
            return "stall"
        r = self._ssh(h, "tail -c 20000 %s/stderr.log 2>/dev/null\n" % shlex.quote(h["rdir"]))
        tail = self.cl.ssh_text(r) if not r.returncode else ""
        with open(os.path.join(h["logdir"], "stderr-tail.log"), "w", encoding="utf-8") as f:
            f.write(tail)
        return "api" if self.api_re.search(tail) else "worker"

    def usage(self, h: Dict[str, Any]) -> Dict[str, int]:
        cl = self.cl
        dest = os.path.join(h["tdir"], "events.jsonl")
        host = h.get("host") or self.fresh("host_cfg", h["node"])
        for name in ("events.jsonl", "last-message.md", "stderr.log"):
            cl.fetch_remote(host, "%s/%s" % (h["rdir"], name), os.path.join(h["tdir"], name), required=False)
        tot = {k: 0 for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")}
        try:
            with open(dest, "rb") as f:
                for line in f:
                    if line.startswith(b'{"type":"turn.completed"'):
                        u = json.loads(line).get("usage") or {}
                        for k in tot:
                            tot[k] += int(u.get(k) or 0)
        except (OSError, ValueError):
            pass
        return tot

    def finish(self, h: Dict[str, Any], accepted: bool, apply: bool, reason: str) -> str:
        g = shlex.quote(h["gate"])
        self._ssh(h, "rm -f %s.go %s.wait %s.abort %s.verify-rc %s.verify.sh\n" % (g, g, g, g, g))
        if accepted and apply:
            log = os.path.join(h["logdir"], "report.log")
            with open(log, "wb") as lf:
                try:
                    r = subprocess.run([PY, LOCAL_AGENTS_RUN, "report", h["task"], "--repo", h["repo"], "--expect-sha256", h["digest"]],
                                       stdout=lf, stderr=subprocess.STDOUT, timeout=900)
                except subprocess.TimeoutExpired:
                    return "apply failed: report timed out after 900 s; check whether the patch was applied before applying it again"
            meta = self.cl.load_meta(h["tdir"])
            if r.returncode or meta.get("patch_applied") != h["digest"]:
                with open(log, encoding="utf-8", errors="replace") as f:
                    return "apply failed: %s" % ((f.read().strip().splitlines() or ["?"])[-1][:200])
            return "applied to %s" % meta.get("wt")
        log = os.path.join(h["logdir"], "retire.log")
        with open(log, "wb") as lf:
            try:
                r = subprocess.run([PY, LOCAL_AGENTS_RUN, "retire", h["task"], "--repo", h["repo"], "--reason",
                                    "rdispatch %s: %s" % (h.get("dispatch", "?"), reason)], stdout=lf, stderr=subprocess.STDOUT, timeout=600)
            except subprocess.TimeoutExpired:
                return "retire failed: timed out after 600 s"
        if r.returncode or not os.path.exists(os.path.join(h["tdir"], "RETIRED")):
            with open(log, encoding="utf-8", errors="replace") as f:
                return "retire failed: %s" % ((f.read().strip().splitlines() or ["?"])[-1][:200])
        return "retired"


# ---------------------------------------------------------------- dispatcher

class Dispatcher:
    def __init__(self, cfg: Dict[str, Any], providers: Dict[str, Provider], clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, health: Optional[Health] = None):
        self.cfg, self.providers, self.clock, self.sleep = cfg, providers, clock, sleep
        self.lim = cfg["limits"]
        self.state_dir = cfg["state_dir"]
        self.health = health or Health(os.path.join(self.state_dir, "node-health.json"), self.lim, clock)

    # -- state
    def run_dir(self, did: str) -> str:
        return os.path.join(self.state_dir, "runs", did)

    def save(self, st: Dict[str, Any]) -> None:
        st["updated"] = now_iso(self.clock())
        atomic_json(os.path.join(self.run_dir(st["id"]), "state.json"), st)

    def last_dispatch(self, provider: str, scan: int = 60) -> str:
        """Start time of the newest recent run that used the provider; "" when unknown, which keeps config order."""
        if not hasattr(self, "_last"):
            self._last: Dict[str, str] = {}
            root = os.path.join(self.state_dir, "runs")
            try:
                paths = sorted((os.path.join(root, d, "state.json") for d in os.listdir(root)), key=os.path.getmtime, reverse=True)[:scan]
            except OSError:
                paths = []
            for path in paths:
                try:
                    with open(path, encoding="utf-8") as f:
                        st = json.load(f)
                    for name in {a.get("provider") for a in st.get("attempts") or []}:
                        self._last[name] = max(self._last.get(name, ""), str(st.get("started") or ""))
                except (OSError, ValueError, AttributeError):
                    continue
        return self._last.get(provider, "")

    def balanced(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Each run of adjacent entries sharing a `balance` group is stable-sorted by its providers' live runs, fewest first, then least recently dispatched."""
        counts: Dict[str, int] = {}
        self.__dict__.pop("_last", None)

        def live(e: Dict[str, Any]) -> int:
            prov = self.providers.get(e["provider"])
            if e["provider"] not in counts:
                counts[e["provider"]] = prov.live_count() if prov else 0
            return counts[e["provider"]]
        out: List[Dict[str, Any]] = []
        i = 0
        while i < len(entries):
            j = i + 1
            while entries[i].get("balance") and j < len(entries) and entries[j].get("balance") == entries[i]["balance"]:
                j += 1
            out += sorted(entries[i:j], key=lambda e: (live(e), self.last_dispatch(e["provider"]))) if j - i > 1 else entries[i:j]
            i = j
        return out

    def ladder(self, spec: Dict[str, Any], now: float, task: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
        CodexProvider.runs_memo.clear()
        named = self.cfg["providers"].get(spec.get("provider") or "") or {}
        own = named.get("rungs")
        # spec.fallback_provider: a trial provider whose rungs follow the named one's, so its outage moves the work there
        fb = spec.get("fallback_provider") if own else None
        fb_rungs = provider_rungs(self.cfg, fb, spec["effective_level"]) if fb else None
        trial = {spec.get("provider"), fb} if fb_rungs else {spec.get("provider")}
        entries, seen = [], {}
        for n in range(spec["effective_level"], 6):
            lvl = level_entries(self.cfg, n)
            if share_applies(self.cfg, n, task or spec.get("task") or ""):
                sh = self.cfg["levels"]["L%d" % n]["share"]
                lvl = [dict(sh, role="primary")] + [dict(e, role="fallback") for e in lvl]
            lvl = self.balanced(lvl)
            for e in lvl:
                key = (e["provider"], e["model"], e["effort"])
                if key in seen:
                    seen[key]["levels"].append(n)
                else:
                    seen[key] = {k: v for k, v in e.items() if k != "fraction"} | {"tier": "L%d" % n, "levels": [n]}
                    entries.append(seen[key])
        if spec.get("provider") and own:  # a trial provider sits in no level: its own rungs, then the level ladder as usual
            # tier "trial": an infra failure there hands the work back instead of moving sideways into the levels
            entries = ([dict(e, provider=spec["provider"], tier="trial") for e in own] + [dict(e, provider=fb, tier="trial") for e in fb_rungs or []]
                       + [e for e in entries if e["provider"] not in trial])
        elif spec.get("provider"):
            entries = [e for e in entries if e["provider"] == spec["provider"]]
        out, skipped = [], []
        for e in [e for e in entries if e["provider"] not in trial and (self.cfg["providers"].get(e["provider"]) or {}).get("rungs")]:
            entries.remove(e)
            skipped.append("%s %s: trial provider, used only when spec.provider names it" % (e["provider"], e["model"]))
        for e in entries:
            prov = self.providers.get(e["provider"])
            ok, why = (prov.available(e["model"], now) if prov else (False, "provider %s not configured" % e["provider"]))
            if ok:
                out.append(dict(e, warmup=prov.warmup) if getattr(prov, "warmup", "") else e)
            else:
                skipped.append("%s %s: %s" % (e["provider"], e["model"], why))
        if spec.get("provider") and own and not any(e["provider"] in trial for e in out):
            out = []  # work named for a trial provider never skips it: while it and its fallback are unavailable the work is handed back
        return out, skipped

    def overlap(self, spec: Dict[str, Any], did: str) -> List[str]:
        warn = []
        root = os.path.join(self.state_dir, "runs")
        for other in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            if other == did:
                continue
            st = read_json(os.path.join(root, other, "state.json"), {})
            if st.get("status") in FINAL or st.get("spec", {}).get("repo") != spec["repo"] or not pid_alive(st.get("pid")):
                continue
            hits = paths_overlap(spec["allowed_write_paths"], st["spec"].get("allowed_write_paths") or [])
            if hits:
                warn.append("%s: %s" % (other, "; ".join(hits[:3])))
        return warn

    def run(self, spec: Dict[str, Any], resolve: Callable[[Dict[str, Any]], Tuple[str, str, List[str]]]) -> Dict[str, Any]:
        """resolve(spec) -> (base sha, repo path, context lines); raises Refuse."""
        start = self.clock()
        base_sha, repo_path, context = resolve(spec)
        spec = dict(spec, guard=guard_ranges(spec, repo_path, base_sha), repo_path=repo_path)
        seed, seed_path = seed_patch(self.cfg, spec, base_sha)
        for _ in range(20):
            did = "d%s-%s" % (datetime.datetime.fromtimestamp(start, datetime.timezone.utc).strftime("%m%d%H%M"), secrets.token_hex(3))
            try:
                os.makedirs(self.run_dir(did))
                break
            except FileExistsError:
                continue
        else:
            raise Refuse("cannot reserve a run directory under %s" % self.state_dir)
        task = spec.get("task") or "rd-" + did[1:]
        ladder, skipped = self.ladder(spec, start, task)
        share = share_applies(self.cfg, spec["effective_level"], task)
        st = {"id": did, "task": task, "spec": spec, "status": "running", "pid": os.getpid(),
              "owner": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "started": now_iso(start), "base_sha": base_sha,
              "skipped": skipped, "overlap": self.overlap(spec, did), "attempts": [], "acked": False,
              "level": {"requested": spec["difficulty"], "effective": spec["effective_level"], "review_round": spec.get("review_round"), "share": share}}
        if seed_path:
            st["seed"] = seed_path
        self.save(st)
        if not ladder:
            return self.final(st, "handback", "no available model at level %s (%s)" % (spec["effective_level"], "; ".join(skipped)), start)
        if spec.get("wave"):
            try:
                wave_join(spec, did, st["owner"])
            except Refuse as e:
                return self.final(st, "refused", str(e), start)
            st["wave_member"] = True
            self.save(st)
        try:
            return self._ladder(spec, st, ladder, task, base_sha, context, start, seed)
        except Refuse as e:
            return self.final(st, "refused", str(e), start)

    def _ladder(self, spec: Dict[str, Any], st: Dict[str, Any], ladder: List[Dict[str, Any]], task: str, base_sha: str,
                context: List[str], start: float, seed0: Optional[bytes] = None) -> Dict[str, Any]:
        did = st["id"]
        hint, n, rungs, checks = "", 0, 0, 0
        reuse: Optional[str] = None  # task name whose launch started no run; its record is reused, not left open
        i = 0
        last: Dict[str, Any] = {}
        vfail: Optional[tuple] = None  # (error text without noise, patch hash) of the preceding verify failure of this dispatch
        while i < len(ladder) and rungs < spec["max_rungs"]:
            rung = ladder[i]
            rungs += 1
            rs = rung_spec(self.cfg, rung["provider"], spec)
            seed = seed0  # each rung starts from the seed dispatch's patch, if any
            error, kind, prev_fp, repairs, infra = "", "", None, 0, 0
            lateral = False
            while True:
                n += 1
                if os.path.exists(os.path.join(self.run_dir(did), "ABORT")):
                    return self.final(st, "handback", "aborted by request", start)
                att = {"dispatch": did, "n": n, "task": reuse or "%s-a%d" % (task, n), "reuse": bool(reuse), "repo": spec["repo"], "branch": spec["branch"],
                       "item": spec.get("item"), "dest": spec.get("dest"), "artifacts": spec.get("artifacts"),
                       "allow_duplicate": spec.get("allow_duplicate"),
                       "base_sha": base_sha, "provider": rung["provider"], "model": rung["model"], "effort": rung["effort"], "warmup": rung.pop("warmup", None),
                       "tier": rung["tier"], "repair": repairs + checks, "repair_kind": kind, "error": error, "hint": hint, "started": now_iso(self.clock()),
                       "timeout_sec": rs["timeout_sec"]}
                peers = [e["provider"] for e in ladder[i + 1:] if e["tier"] == rung["tier"] and rung.get("balance") and e.get("balance") == rung["balance"]]
                res = self.attempt(rs, att, context, seed, st, peers)
                if res.get("reason") != "no_capacity":
                    reuse = res.get("reuse_task")
                st.pop("current", None)
                st["attempts"].append({k: v for k, v in res.items() if k not in ("patch_bytes", "patch_text")})
                self.save(st)
                last = res
                if res["outcome"] == "infra" and res["reason"] == "verify_env":  # another node or model meets the same environment
                    return self.final(st, "handback", "verify_env: %s" % res["detail"], start, res)
                if res["outcome"] == "infra":
                    infra += 1
                    n_left = self.lim["infra_retries"] - infra
                    if n_left >= 0 and res.get("retry_node", True):
                        continue
                    nxt = next((j for j in range(i + 1, len(ladder)) if ladder[j]["tier"] == rung["tier"]), None)
                    if nxt is None:  # no same-tier peer: an infra failure moves up a level, counted as a rung
                        nxt = self.next_level(ladder, i)
                        if nxt >= len(ladder):
                            return self.final(st, "handback", "infra: %s (no healthy node or alternate model left)" % res["reason"], start)
                    else:
                        rungs -= 1
                    i, lateral = nxt, True
                    break
                if res["outcome"] == "accepted":
                    if str(res.get("applied", "")).startswith("apply failed"):
                        return self.final(st, "handback", "%s; verified patch kept at %s" % (res["applied"], res["patch"]), start, res)
                    return self.final(st, "accepted", "", start, res)
                if res["reason"] in CHECK_REASONS:  # a red, green or report miss gets its own repair rounds, then goes back to Claude
                    if checks < self.lim["check_repairs"]:
                        checks += 1
                        seed, error, kind = res["patch_bytes"], res["error"], res["reason"]
                        continue
                    return self.final(st, "handback", "%s: %s" % (res["reason"], res["detail"]), start, res)
                if res["reason"] == "verify" and (res.get("error") or "").strip():
                    # not the coarse fingerprint: only the same error, numbers and all, points at the spec or environment
                    cur = (volatile_free(res["error"]), hashlib.sha256(res["patch_bytes"]).hexdigest())
                    if vfail and vfail[0] == cur[0] and vfail[1] != cur[1]:
                        return self.final(st, "handback", "verify_same_failure: verify failed identically on two different patches (spec or environment fault): %s" % res["detail"], start, res)
                    vfail = cur
                else:
                    vfail = None
                if res["reason"] == "verify" and repairs < rs["repair_rounds"]:
                    if prev_fp is not None and res["fingerprint"] == prev_fp:
                        res["note"] = st["attempts"][-1]["note"] = "same error fingerprint twice; repairs stopped"
                        self.save(st)
                    else:
                        prev_fp = res["fingerprint"]
                        repairs += 1
                        seed, error, kind = res["patch_bytes"], res["error"], "verify"
                        continue
                hint = negative_hint(rung["model"], res["reason"], res.get("detail", ""), self.lim["hint_chars"])
                break
            if not lateral:
                i = self.next_level(ladder, i)
        return self.final(st, "handback", "ladder exhausted: %s" % (last.get("reason") or "no attempt"), start)

    @staticmethod
    def next_level(ladder: List[Dict[str, Any]], i: int) -> int:
        """Index of the first later entry that belongs to a level above ladder[i]'s tier; a trial rung moves to the next entry."""
        tier = ladder[i]["tier"]
        if not tier.startswith("L"):
            return i + 1
        return next((j for j in range(i + 1, len(ladder)) if max(ladder[j].get("levels") or [0]) > int(tier[1:])), len(ladder))

    def attempt(self, spec: Dict[str, Any], att: Dict[str, Any], context: List[str], seed: Optional[bytes],
                st: Optional[Dict[str, Any]] = None, peers: Optional[List[str]] = None) -> Dict[str, Any]:
        prov = self.providers[att["provider"]]
        logdir = os.path.join(self.run_dir(att["dispatch"]), "a%d" % att["n"])
        os.makedirs(logdir, exist_ok=True)
        t0 = self.clock()
        res = {"n": att["n"], "task": att["task"], "provider": att["provider"], "model": att["model"], "effort": att["effort"],
               "tier": att["tier"], "repair": att["repair"], "node": "", "outcome": "", "reason": "", "detail": "", "logdir": logdir}
        if att.get("warmup"):
            res["warmup"] = att["warmup"]
        body = task_body(spec, att, context)
        with open(os.path.join(logdir, "task-body.log"), "w", encoding="utf-8") as f:
            f.write(body)
        cands = prov.nodes(spec["repo"])
        waited = 0.0
        while not cands:
            if any(self.providers[q].nodes(spec["repo"]) for q in peers or [] if q in self.providers):
                res.update(outcome="infra", reason="no_capacity", detail="no usable node; a balance-group peer has one", retry_node=False,
                           wall=int(self.clock() - t0))
                return res
            if waited >= self.lim["no_capacity_wait_sec"]:
                res.update(outcome="infra", reason="no_capacity", detail="no healthy node", retry_node=False, wall=int(self.clock() - t0))
                return res
            self.sleep(self.lim["poll_sec"] * 3)
            waited += self.lim["poll_sec"] * 3
            cands = prov.nodes(spec["repo"])
        node = cands[0][0]
        res["node"] = node
        h: Dict[str, Any] = {}
        try:
            h = prov.launch(dict(att), node, body, verify_script(spec, self.cfg, att["base_sha"]), seed)
        except InfraError as e:
            return self.infra(prov, h, res, e, t0)
        h["dispatch"] = att["dispatch"]
        res["remote"] = {k: h.get(k) for k in ("rdir", "pid", "gate")}
        if st is not None:
            st["current"] = {"n": att["n"], "task": att["task"], "provider": att["provider"], "model": att["model"], "effort": att["effort"],
                             "tier": att["tier"], "repair": att["repair"], "node": node, "since": now_iso(self.clock()), "remote": res["remote"]}
            self.save(st)
        return self.follow(prov, spec, h, res, t0, self.clock() + (math.inf if spec["timeout_sec"] is None else spec["timeout_sec"]), st)

    def follow(self, prov: Provider, spec: Dict[str, Any], h: Dict[str, Any], res: Dict[str, Any], t0: float, deadline: float,
               st: Optional[Dict[str, Any]] = None, digest: str = "") -> Dict[str, Any]:
        """Watch a launched run through gate, verify and integrity to its result; `collect` resumes here for a gone dispatcher."""
        logdir = res["logdir"]
        try:
            aborted, idle_for = "", ""
            check: Optional[Dict[str, Any]] = None
            patch = b""
            while True:
                p = prov.poll(h)
                if p["phase"] == "lost":
                    raise InfraError("lost", res["node"], "lost contact for %d polls" % self.lim["lost_polls"])
                if p["phase"] == "running" and (p.get("idle_s") or 0) > self.lim["idle_sec"]:  # a worker whose model call never returns
                    prov.abort(h, "idle")
                    raise InfraError("stall", res["node"], "no worker event for %d s" % p["idle_s"])
                if not aborted:
                    idle = self.idle_note(res["provider"], p) if p["phase"] == "running" else ""
                    if spec["max_turns"] is not None and p.get("steps", 0) > spec["max_turns"]:
                        aborted = "max_turns"
                    elif p["phase"] != "exited" and self.clock() > deadline:
                        aborted = "timeout"
                    elif idle:
                        aborted, idle_for = "idle", idle
                    if aborted and p["phase"] != "exited":
                        prov.abort(h, aborted)
                if p["phase"] == "gate" and not aborted:
                    patch = prov.fetch_patch(h)
                    if self.clock() > deadline:
                        aborted = "timeout"
                        prov.abort(h, aborted)
                        continue
                    digest = hashlib.sha256(patch).hexdigest()
                    check = self.check(spec, patch, h.get("base_sha") or "")
                    if st and st.get("current"):  # collect compares the post-verify tree with this digest
                        st["current"]["digest"] = digest
                        self.save(st)
                    prov.gate(h, "verify" if check["ok"] else "skip")
                    continue
                if p["phase"] == "exited":
                    break
                self.sleep(self.lim["poll_sec"])
            res["steps"] = p.get("steps", 0)
            res["usage"] = prov.usage(h)
            if aborted:
                patch = prov.fetch_patch(h)
                res.update(outcome="fail", reason=aborted, detail="stopped after %s" % (
                    "%d s" % spec["timeout_sec"] if aborted == "timeout" else idle_for if aborted == "idle" else "%d tool steps" % spec["max_turns"]))
                return self.close_fail(prov, h, res, patch, logdir, t0)
            kind = prov.exit_class(h, p)
            if kind:
                raise InfraError(kind, res["node"], p.get("exit_line") or "")
            self.health.ok(res["node"])
            if check is None:
                patch = prov.fetch_patch(h)
                if res.get("collected") and not digest:
                    res["note"] = "collected after its gate; no pre-verify digest on record, so tree_changed covers only the time after collect"
                digest = digest or hashlib.sha256(patch).hexdigest()
                check = self.check(spec, patch, h.get("base_sha") or "")
            res["check"] = {k: check[k] for k in ("files", "outside", "size", "add", "del")}
            if not check["ok"]:
                detail = {"empty": "made no change",
                          "path_violation": "changed %s outside the allowed paths" % ", ".join(check["outside"][:3]),
                          "must_not_change": "touched must_not_change %s" % ", ".join(check["guarded"][:3]),
                          "added_test": "added test(s) %s; %s" % (", ".join(check["added_tests"][:3]), check.get("approval_gap") or "no spec.test_approval"),
                          "diff_cap": "diff of %d lines exceeds the cap of %d" % (check["size"], spec["max_diff_lines"])}[check["reason"]]
                res.update(outcome="fail", reason=check["reason"], detail=detail)
                return self.close_fail(prov, h, res, patch, logdir, t0)
            rc, vlog = prov.verify_result(h)
            after = hashlib.sha256(prov.fetch_patch(h)).hexdigest()
            res["verify_rc"] = rc
            res["verify_tail"] = vlog.splitlines()[-self.lim["verify_tail_lines"]:]
            if not prov.integrity(h):
                res.update(outcome="fail", reason="tamper", detail="run.sh or the verify script changed on the node")
                return self.close_fail(prov, h, res, patch, logdir, t0)
            if after != digest:
                res.update(outcome="fail", reason="tree_changed", detail="the checkout changed while verify ran")
                return self.close_fail(prov, h, res, patch, logdir, t0)
            if rc is None:
                with open(os.path.join(logdir, "unverified.patch"), "wb") as f:
                    f.write(patch)
                raise InfraError("gate", res["node"], "verify did not run (gate missed or verify-rc unreadable); patch kept in unverified.patch")
            red = self.red_check(prov, h, spec, res) if spec.get("red_test") else None
            if rc != 0 and not (red and red["verify_rc"] == "0"):
                rules = self.cfg.get("env_verify") or []
                env = env_failure(vlog, rules) if rc == 1 and not set(check["files"]) & {r["file"] for r in rules} else ""
                if env:
                    res["patch"] = os.path.join(logdir, "unverified.patch")
                    with open(res["patch"], "wb") as f:
                        f.write(patch)
                    raise InfraError("verify_env", res["node"], "verify failed only because %s; patch kept in unverified.patch" % env)
                err = compress_error(vlog, self.lim["error_chars"])
                if rc == 124:
                    err = "verify timed out after %d s" % self.lim["verify_timeout_sec"]
                res.update(outcome="fail", reason="verify", detail=(err.splitlines() or [""])[0], error=err,
                           fingerprint="timeout" if rc == 124 else fingerprint(err))
                return self.close_fail(prov, h, res, patch, logdir, t0)
            miss = self.spec_miss(prov, h, spec, res, red, rc)
            if miss:
                res.update(outcome="fail", reason=miss[0], detail=miss[1], error=miss[2])
                return self.close_fail(prov, h, res, patch, logdir, t0)
            with open(os.path.join(logdir, "accepted.patch"), "wb") as f:
                f.write(patch)
            res.update(outcome="accepted", patch=os.path.join(logdir, "accepted.patch"), patch_text=patch.decode("utf-8", "replace"))
            h["digest"] = digest
            res["applied"] = prov.finish(h, True, spec["apply"], "accepted")
            res["wall"] = int(self.clock() - t0)
            return res
        except InfraError as e:
            return self.infra(prov, h, res, e, t0)

    def idle_note(self, provider: str, p: Dict[str, Any]) -> str:
        """Why a running attempt with no diff progress ends as idle (time or input tokens past its limit), else ""."""
        pl = ((self.cfg["providers"].get(provider) or {}).get("limits") or {})
        if p.get("diff_idle_s", 0) > 60 * (pl.get("idle_abort_min") or self.lim["idle_abort_min"]):
            return "no diff change for %d s" % p["diff_idle_s"]
        cap = pl.get("idle_abort_input_tokens", self.lim.get("idle_abort_input_tokens"))
        if cap is not None and p.get("diff_idle_tokens", 0) > cap:
            return "no diff change over %d input tokens" % p["diff_idle_tokens"]
        return ""

    def check(self, spec: Dict[str, Any], patch: bytes, base_sha: str = "") -> Dict[str, Any]:
        text, args = patch.decode("utf-8", "replace"), (spec["allowed_write_paths"], spec["max_diff_lines"], spec.get("guard"))
        enabled = bool((self.cfg.get("refuse_added_tests") or {}).get("enabled"))
        res = check_patch(text, *args, enabled, spec.get("repo_path") or "", base_sha)
        if not res["added_tests"]:
            return res
        ta = str(spec.get("test_approval") or "").strip()
        gap = approval_gap(ta) if ta else ""
        if ta and not gap:
            return check_patch(text, *args, False)
        return dict(res, approval_gap=("spec.test_approval is not a stored approval: " + gap) if gap else "")

    def red_check(self, prov: Provider, h: Dict[str, Any], spec: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
        """The red_test outcomes the verify script left: per id on the change (green) and on the base copy (red)."""
        files = prov.run_files(h, ["%s/%s" % (RED_DIR, n) for n in RED_FILES])
        with open(os.path.join(res["logdir"], "red-check.json"), "w", encoding="utf-8") as f:
            json.dump(files, f, ensure_ascii=False, indent=1)
        get = lambda n: files.get("%s/%s" % (RED_DIR, n))  # noqa: E731
        ids = spec["red_test"]
        green, red = junit_outcomes(get("green.xml"), ids), junit_outcomes(get("red.xml"), ids)
        vrc = (get("verify.rc") or "").strip()
        if vrc == "0":  # the red tests ran only after verify_cmd passed
            res["red_test"] = [{"test": i, "change": green[i], "base": red[i]} for i in ids]
        return {"verify_rc": vrc, "green": green, "red": red,
                "logs": {n: get(n) or "" for n in ("green.log", "red.log", "base.log")}}

    def spec_miss(self, prov: Provider, h: Dict[str, Any], spec: Dict[str, Any], res: Dict[str, Any], red: Optional[Dict[str, Any]],
                  rc: int) -> Optional[Tuple[str, str, str]]:
        """(reason, detail, repair text) when a red test or report.json misses after verify passed; None when all hold."""
        cut = self.lim["error_chars"]
        if red is not None:
            if rc != 0:
                return "red", "the red test runs did not finish after verify passed (rc=%s)" % rc, "The red test runs stopped with rc=%s." % rc
            bad = ["%s (%s)" % (i, o) for i, o in red["green"].items() if o != "passed"]
            if bad:
                return "green", "red_test does not pass on the change: %s" % ", ".join(bad), \
                    "Not passing: %s\n%s" % (", ".join(bad), compress_error(red["logs"]["green.log"], cut))
            bad = ["%s (%s)" % (i, o) for i, o in red["red"].items() if o != "failed"]
            if bad:
                return "red", "red_test does not fail on the base commit: %s" % ", ".join(bad), \
                    "Not failing through an assertion: %s\n%s" % (", ".join(bad), compress_error(red["logs"]["red.log"] + "\n" + red["logs"]["base.log"], cut))
        text = prov.run_files(h, ["report.json"]).get("report.json")
        if text is not None:
            with open(os.path.join(res["logdir"], "report.json"), "w", encoding="utf-8") as f:
                f.write(text)
        rep, problem = check_report(text)
        if problem and (text is None or not self.report_parses(text)):
            rep, problem = synth_report(spec, res), ""  # every check rdispatch runs itself has passed; only the executor's report is absent
            if text is not None:
                os.replace(os.path.join(res["logdir"], "report.json"), os.path.join(res["logdir"], "report.executor.json"))
            with open(os.path.join(res["logdir"], "report.json"), "w", encoding="utf-8") as f:
                json.dump(rep, f, ensure_ascii=False, indent=1)
        if problem:
            return "report", problem, "%s. Write it in the shape %s." % (problem, REPORT_SHAPE)
        res["report"] = rep
        return None

    @staticmethod
    def report_parses(text: str) -> bool:
        try:
            return isinstance(json.loads(text), dict)
        except ValueError:
            return False

    def infra(self, prov: Provider, h: Dict[str, Any], res: Dict[str, Any], e: InfraError, t0: float) -> Dict[str, Any]:
        if e.kind in ("endpoint", "verify_env") or res.get("collected"):  # the model's server, the build environment or the dispatcher failed: no cooldown
            res["retry_node"] = False
        else:
            self.health.fail(e.node, e.kind, e.detail)
        if not h and e.reusable:
            res["reuse_task"] = res["task"]
        if h:
            with contextlib.suppress(Exception):
                if e.kind in ("lost",):
                    prov.abort(h, "lost")
                res["usage"] = res.get("usage") or prov.usage(h)
                prov.finish(h, False, False, "infra %s" % e.kind)
        res.update(outcome="infra", reason=e.kind, detail=e.detail[:300], wall=int(self.clock() - t0))
        return res

    def close_fail(self, prov: Provider, h: Dict[str, Any], res: Dict[str, Any], patch: bytes, logdir: str, t0: float) -> Dict[str, Any]:
        pfile = os.path.join(logdir, "failed.patch")
        with open(pfile, "wb") as f:
            f.write(patch)
        res["patch"] = pfile
        res["patch_bytes"] = patch if patch.strip() else None
        res["applied"] = prov.finish(h, False, False, "%s: %s" % (res["reason"], res.get("detail", "")[:120]))
        res["wall"] = int(self.clock() - t0)
        return res

    def final(self, st: Dict[str, Any], status: str, reason: str, start: float, res: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if st.get("wave_member") and not st.get("wave_ended"):
            note = wave_end(st["spec"])
            st["wave_ended"] = not note
            reason = "%s; %s" % (reason, note) if note else reason
        st["status"], st["reason"] = status, reason
        st["wall"] = int(self.clock() - start)
        st["receipt"] = receipt(st, res, self.lim)
        st["acked"] = status in ("accepted", "refused")
        self.save(st)
        telemetry(self.state_dir, st)
        return st


def pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def tokens_of(st: Dict[str, Any]) -> Dict[str, int]:
    tot = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    for a in st["attempts"]:
        for k in tot:
            tot[k] += int((a.get("usage") or {}).get(k) or 0)
    return tot


def telemetry(state_dir: str, st: Dict[str, Any]) -> None:
    last = st["attempts"][-1] if st["attempts"] else {}
    line = {"ts": now_iso(), "task_id": st["task"], "dispatch": st["id"], "level": level_label(st), "model": last.get("model"),
            "effort": last.get("effort"), "node": last.get("node"), "status": st["status"],
            "escalated": any(a.get("tier", "").startswith("L") and a["tier"] > "L%s" % (st.get("level") or {}).get("effective", 9) for a in st["attempts"]),
            "attempts": len(st["attempts"]), "repairs": sum(1 for a in st["attempts"] if a.get("repair")),
            "infra": sum(1 for a in st["attempts"] if a.get("outcome") == "infra"), "tokens": tokens_of(st), "wall_time": st.get("wall")}
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "telemetry.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def human(n: int) -> str:
    return "%.1fM" % (n / 1e6) if n >= 1e6 else "%.1fk" % (n / 1e3) if n >= 1e3 else str(n)


def receipt(st: Dict[str, Any], res: Optional[Dict[str, Any]], lim: Dict[str, Any]) -> str:
    cut = lambda s: s if len(s) <= lim["line_chars"] else s[: lim["line_chars"] - 1] + "…"  # noqa: E731
    atts = st["attempts"]
    last = res or (atts[-1] if atts else {})
    tok = tokens_of(st)
    L = ["rdispatch %s %s task=%s level=%s provider=%s model=%s/%s node=%s attempts=%d (repairs %d, infra %d) wall=%ss tokens in=%s cached=%s out=%s"
         % (st["id"], st["status"].upper(), st["task"], level_label(st), last.get("provider", "-"), last.get("model", "-"), last.get("effort", "-"),
            last.get("node") or "-", len(atts), sum(1 for a in atts if a.get("repair")), sum(1 for a in atts if a.get("outcome") == "infra"),
            st.get("wall", "?"), human(tok["input_tokens"]), human(tok["cached_input_tokens"]), human(tok["output_tokens"]))]
    if st.get("reason"):
        L.append(cut("reason: " + st["reason"]))
    for n in (st.get("spec") or {}).get("verify_path_notes") or []:
        L.append(cut("note: " + n))
    red = next((a["red_test"] for a in reversed(atts) if a.get("red_test")), [])
    for r in red:
        L.append(cut("  red_test %s: change=%s base=%s" % (r["test"], r["change"], r["base"])))
    rep = (res or {}).get("report")
    if rep:
        g, ch = rep["green"], rep["changed"]
        L.append(cut("report%s: changed %s | green %s %d passed %d failed | pins %s | not done %s"
                     % ("=synth" if rep.get("synthesized") else "", ", ".join("%s:%d" % (c["file"], c["line"]) for c in ch[:4]) + (" (+%d)" % (len(ch) - 4) if len(ch) > 4 else "") or "-",
                        ("`%s`" % g["cmd"]) if g["cmd"] else "-", g["passed"], g["failed"], ", ".join(rep["pins_to_rerecord"]) or "-",
                        "; ".join(rep["not_done"]) or "-")))
        for r in rep["red"]:
            L.append(cut("  red %s base=%s: %s" % (r["test"], r["base_outcome"], r["evidence_line"])))
    for a in atts:
        if not res or a.get("n") != res.get("n"):
            L.append(cut("  a%d %s %s/%s %s: %s %s%s" % (a["n"], a.get("provider", "-"), a["model"], a["effort"], a.get("node") or "-", a.get("outcome"),
                                                     a.get("reason"), (" — " + a["detail"]) if a.get("detail") else "")))
    for a in atts:
        if a.get("warmup"):
            L.append(cut("  a%d %s" % (a["n"], a["warmup"])))
    for s in st.get("skipped") or []:
        L.append(cut("  skipped " + s))
    for w in st.get("overlap") or []:
        L.append(cut("  overlap with in-flight " + w))
    if res and res.get("check"):
        c = res["check"]
        L.append("checks: paths ok (%d files) | diff +%d -%d <= %d | verify rc=%s | integrity ok"
                 % (len(c["files"]), c["add"], c["del"], st["spec"]["max_diff_lines"], res.get("verify_rc")))
        files = patch_files(res.get("patch_text") or "")
        for f in files[: lim["stat_lines"]]:
            L.append(cut("  %s | +%d -%d%s" % (" -> ".join(f["paths"]), f["add"], f["del"], " (binary)" if f["binary"] else "")))
        if len(files) > lim["stat_lines"]:
            L.append("  … %d more files" % (len(files) - lim["stat_lines"]))
        L.append("key hunks:")
        budget = lim["hunk_lines"]
        for f in files:
            if budget <= 0:
                break
            body = [x for x in f["lines"] if x.startswith(("+", "-", "@@"))][:budget]
            budget -= len(body)
            L += [cut("  " + x) for x in body]
        if res.get("verify_tail"):
            L.append("verify tail:")
            L += [cut("  " + x) for x in res["verify_tail"]]
        L.append(cut("result: %s; patch %s" % (res.get("applied"), res.get("patch"))))
        if st["status"] == "handback" and res.get("outcome") == "accepted":
            L.append(cut("next: `local-agents-run.py report %s --repo %s --wt <clean worktree at %s>` applies the verified patch, then `rdispatch.py ack %s`"
                         % (res["task"], st["spec"]["repo"], str(st.get("base_sha") or "-")[:12], st["id"])))
        elif st["status"] == "handback":
            L.append(cut("next: re-dispatch with a corrected spec and \"seed_dispatch\": \"%s\" to start from %s, or take it over; then `rdispatch.py ack %s`"
                         % (st["id"], res.get("patch"), st["id"])))
        elif st["spec"].get("apply", True):
            L.append("next: review the hunks, then local-agents-run.py commit %s --repo %s -m ... (or discard)" % (res["task"], st["spec"]["repo"]))
        else:
            L.append(cut("next: the run is retired; to use the change, dispatch it with \"seed_dispatch\": \"%s\" and \"apply\": true (or discard)"
                         % st["id"]))
    elif st["status"] == "handback":
        lp = next((a.get("patch") for a in reversed(atts) if a.get("patch")), None)
        L.append(cut("handback: Claude takes it over; last failed patch %s" % (lp or "-")))
        L.append(cut("next: re-dispatch with \"seed_dispatch\": \"%s\" to start from that patch, or read the attempt logs; then `rdispatch.py ack %s`"
                     % (st["id"], st["id"])) if lp else "next: read the attempt logs if needed, then `rdispatch.py ack %s`" % st["id"])
    L.append("logs: %s" % os.path.dirname(atts[-1]["logdir"]) if atts else "logs: -")
    if len(L) > lim["receipt_lines"]:
        keep = max(1, min(3, lim["receipt_lines"] - 1))  # result, next and logs outrank hunks and stats
        L = L[: lim["receipt_lines"] - keep] + L[-keep:]
    return "\n".join(cut(x) for x in L)


# ---------------------------------------------------------------- CLI

def verify_path_gap(spec: Dict[str, Any], path: str, sha: str) -> List[str]:
    """Advisory notes for verify_cmd tokens that look like repo files absent on the base and outside the write paths; never refuses.

    Each note also goes to stderr, so stdout stays receipt-only; the token-to-file match is a guess."""
    if not isinstance(spec.get("verify_cmd"), str):
        return []
    allowed, out = spec.get("allowed_write_paths") or [], []
    try:
        for tok in re.split(r"[\s;&|<>()=]+", spec["verify_cmd"]):
            tok = tok.strip("'\"").split("::", 1)[0]
            if tok.startswith("./"):
                tok = tok[2:]
            if not re.fullmatch(r"[\w.-]+(/[\w.-]+)*\.(py|sh|ts|tsx|js)", tok) or tok.startswith("..") or path_allowed(tok, allowed):
                continue
            if subprocess.run(["git", "-C", path, "cat-file", "-e", "%s:%s" % (sha, tok)], capture_output=True, timeout=60).returncode == 0:
                continue
            if subprocess.run(["git", "-C", path, "cat-file", "-e", sha + "^{commit}"], capture_output=True, timeout=60).returncode:
                out = ["verify_cmd path check skipped: base %s unreadable" % sha[:12]]
                break
            out.append("verify_cmd names %s, absent on base %s and outside allowed_write_paths; check the spec" % (tok, sha[:12]))
    except (OSError, subprocess.SubprocessError):
        out.append("verify_cmd path check skipped: git lookup failed")
    for n in out:
        print("rdispatch: " + n, file=sys.stderr)
    return out


def resolver(cfg: Dict[str, Any]) -> Callable[[Dict[str, Any]], Tuple[str, str, List[str]]]:
    def resolve(spec: Dict[str, Any]) -> Tuple[str, str, List[str]]:
        reg = read_json(os.path.join(TOOLS, "local-agents-run.repos.json"), {})
        repo = reg.get(spec["repo"])
        if not isinstance(repo, dict) or not repo.get("repo"):
            raise Refuse("repo %s is not a local-agents-run repository with a path" % spec["repo"])
        path = repo["repo"]
        base, wave = spec.get("base"), None
        if spec.get("wave"):
            wave = open_wave(spec)[1]
            base = base or wave["base"]
        r = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "--quiet", "--end-of-options", base + "^{commit}"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise Refuse("base %s does not resolve in %s" % (base, path))
        if wave and r.stdout.strip() != wave["base"]:
            raise Refuse("base %s is %s, not the base %s of wave %s" % (base, r.stdout.strip()[:10], wave["base"][:10], spec["wave"]))
        sha = r.stdout.strip()
        head = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "--quiet", "refs/heads/" + spec["branch"] + "^{commit}"],
                              capture_output=True, text=True, timeout=60)
        if spec.get("apply", True) and head.returncode == 0:  # a fix round continues the branch from its head
            if wave:
                raise Refuse("branch %s already exists; a new wave member starts a new branch" % spec["branch"])
            tip = head.stdout.strip()
            if subprocess.run(["git", "-C", path, "merge-base", "--is-ancestor", sha, tip], capture_output=True, timeout=60).returncode:
                raise Refuse("base %s is not an ancestor of branch %s (%s); pass a base the branch contains" % (base, spec["branch"], tip[:10]))
            wt = branch_worktree(path, spec["branch"])
            if wt and subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True, timeout=60).stdout.strip():
                raise Refuse("worktree %s of branch %s is not clean; commit or discard its changes first" % (wt, spec["branch"]))
            sha = tip
        spec["verify_path_notes"] = verify_path_gap(spec, path, sha)  # shown in the receipt
        return sha, path, context_section(spec, path, sha, cfg["limits"]["context_lines"])
    return resolve


class PiProvider(CodexProvider):
    """A non-Codex model run through pi on nodes whose local-agents-run hosts entry has a pi wrapper; skipped, never failed, while disabled or in its peak window.

    With providers.<name>.tunnel, the model's server is reachable only from this machine: each run gets its own ssh reverse tunnel,
    closed at finish and bounded by a remote sleep, and a models file that points pi at the tunnel (README "pi 节点").
    """
    engine = "pi"

    def __init__(self, name: str, cfg: Dict[str, Any], health: Health, logdir_of: Callable[[Dict[str, Any]], str]):
        super().__init__(cfg, health, logdir_of)
        self.name, self.pcfg = name, cfg["providers"].get(name) or {}
        self.slot_class = name
        self.tunnels: Dict[str, subprocess.Popen] = {}
        atexit.register(lambda: [self.close_tunnel(t) for t in list(self.tunnels)])

    def slot_limit(self, h: Dict[str, Any], node: str = "") -> int:
        n = ranged_slots(self.pcfg, node)
        return n if n is not None else int(self.pcfg.get("slots_per_node") or h["max_runs"])

    def available(self, model: str, now: float) -> Tuple[bool, str]:
        if not self.pcfg.get("enabled"):
            return False, "%s is disabled in rdispatch.json" % self.name
        if in_peak(now, self.pcfg.get("peak_utc") or {}):
            return False, "%s peak window (UTC)" % self.name
        if "--engine" not in run_flags():
            return False, "local-agents-run.py run offers no --engine"
        if self.pcfg.get("tunnel"):
            why = self.endpoint_state()
            if why:
                return False, "%s: %s" % (self.name, why)
        return True, ""

    def endpoint_state(self) -> str:
        """'' when the tunnel target answers, else why not; a failure gets tunnel.warmup_cmd and one more check, noted in self.warmup."""
        self.warmup = ""
        first = self.slots()
        warm = self.pcfg["tunnel"].get("warmup_cmd")
        if not first.startswith("endpoint") or not warm:
            return first
        t0 = time.monotonic()
        try:
            rc: Any = subprocess.run(warm, capture_output=True, timeout=self.lim["slot_check_sec"]).returncode
        except (OSError, subprocess.SubprocessError) as e:
            rc = type(e).__name__
        why = self.slots()
        self.warmup = "warm-up rc=%s in %.1fs, then %s" % (rc, time.monotonic() - t0, why or "reachable")
        return "%s; %s" % (first, self.warmup) if why else ""

    def slots(self) -> str:
        """'' when the tunnel target answers /slots, else why not; asked directly, never through a proxy."""
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open("http://%s/slots" % self.pcfg["tunnel"]["target"], timeout=self.lim["slot_check_sec"]) as r:
                slots = json.load(r)
        except urllib.error.HTTPError as e:
            return "endpoint answered HTTP %d" % e.code
        except (OSError, ValueError) as e:
            return "endpoint unreachable: %s" % e
        return "" if isinstance(slots, list) else "endpoint answered a non-list"

    def worker_model(self, att: Dict[str, Any]) -> str:
        return "%s/%s" % (self.name, att["model"])

    def exit_class(self, h: Dict[str, Any], p: Dict[str, Any]) -> Optional[str]:
        kind = super().exit_class(h, p)
        return "endpoint" if kind == "api" else kind

    def launch(self, att: Dict[str, Any], node: str, body: str, verify_cmd: str, seed: Optional[bytes]) -> Dict[str, Any]:
        t = self.pcfg.get("tunnel")
        if not t and not self.pcfg.get("pi_models"):
            return super().launch(att, node, body, verify_cmd, seed)
        host = self.fresh("host_cfg", node)
        if not t:
            cl = self.cl
            gfile = cl.dq(cl.remote_path(host["work_root"], "$HOME").rstrip("/") + "/.rdispatch/" + att["task"] + ".pi-models.json")
            try:
                r = cl.ssh_run(host, "mkdir -p \"$(dirname %s)\" && cat > %s" % (gfile, gfile),
                               json.dumps({"providers": {self.name: self.pcfg["pi_models"]}}).encode(), timeout=30)
                if r.returncode:
                    raise InfraError("down", node, "cannot write the models file: %s" % cl.ssh_err(r))
                return super().launch(att, node, body, verify_cmd, seed)
            except BaseException:
                cl.ssh_run(host, "rm -f %s" % gfile, timeout=30)
                raise
        cl, task = self.cl, att["task"]
        if host.get("local_shell"):  # the endpoint is reachable from this host directly, so no reverse tunnel
            gfile = cl.dq(cl.remote_path(host["work_root"], "$HOME").rstrip("/") + "/.rdispatch/" + task + ".pi-models.json")
            models = {"providers": {self.name: dict(self.pcfg["pi_models"], baseUrl="http://%s/v1" % t["target"])}}
            try:
                r = cl.ssh_run(host, "mkdir -p \"$(dirname %s)\" && cat > %s" % (gfile, gfile), json.dumps(models).encode(), timeout=30)
                if r.returncode:
                    raise InfraError("down", node, "cannot write the models file: %s" % cl.ssh_err(r))
                return super().launch(att, node, body, verify_cmd, seed)
            except BaseException:
                cl.ssh_run(host, "rm -f %s" % gfile, timeout=30)
                raise
        cap = att.get("timeout_sec") or self.lim["timeout_sec"]  # null: no run time limit, so the tunnel lives until the run closes it
        life = 2147483647 if cap is None else self.lim["launch_timeout_sec"] + int(cap) + self.lim["tunnel_margin_sec"]
        tlog = os.path.join(self.logdir_of(att), "tunnel.log")
        log = open(tlog, "wb")
        self.tunnels[task] = subprocess.Popen(  # remote port 0: sshd picks a free port per run and ssh logs it to tunnel.log
            ["ssh"] + cl.SSH_OPTS + ["-o", "ExitOnForwardFailure=yes", "-R", "127.0.0.1:0:%s" % t["target"], host["ssh"], "sleep %d" % life],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        gfile = cl.dq(cl.remote_path(host["work_root"], "$HOME").rstrip("/") + "/.rdispatch/" + task + ".pi-models.json")
        try:
            deadline, code, port = time.monotonic() + self.lim["tunnel_wait_sec"], "", 0
            while not port and time.monotonic() < deadline and self.tunnels[task].poll() is None:
                m = re.search(rb"Allocated port (\d+) for remote forward", open(tlog, "rb").read())
                port = int(m.group(1)) if m else 0
                if not port:
                    time.sleep(0.2)
            probe = "curl -s --noproxy '*' -m 5 -o /dev/null -w '%%{http_code}' http://127.0.0.1:%d/slots" % port
            while port and time.monotonic() < deadline and self.tunnels[task].poll() is None:
                code = cl.ssh_text(cl.ssh_run(host, probe, timeout=20)).strip()
                if code == "200":
                    break
                time.sleep(2)
            if code != "200":
                raise InfraError("endpoint", node, "no answer through the tunnel (HTTP %s, tunnel %s)" % (
                    code or "none", "up" if self.tunnels[task].poll() is None else "exited"))
            models = {"providers": {self.name: dict(self.pcfg["pi_models"], baseUrl="http://127.0.0.1:%d/v1" % port)}}
            r = cl.ssh_run(host, "mkdir -p \"$(dirname %s)\" && cat > %s" % (gfile, gfile), json.dumps(models).encode(), timeout=30)
            if r.returncode:
                raise InfraError("down", node, "cannot write the models file: %s" % cl.ssh_err(r))
            return super().launch(att, node, body, verify_cmd, seed)
        except BaseException:
            self.close_tunnel(task)
            cl.ssh_run(host, "rm -f %s" % gfile, timeout=30)
            raise

    def finish(self, h: Dict[str, Any], accepted: bool, apply: bool, reason: str) -> str:
        try:
            return super().finish(h, accepted, apply, reason)
        finally:
            if self.pcfg.get("tunnel"):
                self.close_tunnel(h["task"])
            if self.pcfg.get("tunnel") or self.pcfg.get("pi_models"):
                self._ssh(h, "rm -f %s.pi-models.json\n" % shlex.quote(h["gate"]))

    def close_tunnel(self, task: str) -> None:
        p = self.tunnels.pop(task, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def make_dispatcher(cfg: Dict[str, Any]) -> Dispatcher:
    d = Dispatcher(cfg, {})
    logdir_of = lambda att: os.path.join(d.run_dir(att["dispatch"]), "a%d" % att["n"])  # noqa: E731
    d.providers = {n: PiProvider(n, cfg, d.health, logdir_of) for n in cfg["providers"] if n != "codex"}
    d.providers["codex"] = CodexProvider(cfg, d.health, logdir_of)
    return d


def cmd_run(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    raw = sys.stdin.read()
    try:
        spec = validate_spec(json.loads(raw) if raw.strip() else None, cfg)
    except ValueError as e:
        raise Refuse("spec is not valid JSON: %s" % e)
    d = make_dispatcher(cfg)
    if a.dry_run:
        base, path, ctx = resolver(cfg)(spec)
        guard_ranges(spec, path, base)
        _seed, seed_path = seed_patch(cfg, spec, base)
        ladder, skipped = d.ladder(spec, time.time())
        att = {"dispatch": "dry", "n": 1, "model": ladder[0]["model"] if ladder else "-", "effort": ladder[0]["effort"] if ladder else "-"}
        body = task_body(rung_spec(cfg, ladder[0]["provider"], spec) if ladder else spec, att, ctx)
        print("dry-run: base %s; seed %s; ladder %s; skipped %s; task body %d lines, %d chars; overlap %s"
              % (base[:12], seed_path or "-", " -> ".join("%s/%s" % (e["model"], e["effort"]) for e in ladder) or "-", "; ".join(skipped) or "-",
                 body.count("\n"), len(body), "; ".join(d.overlap(spec, "dry")) or "-"))
        print(body)
        return 0
    st = d.run(spec, resolver(cfg))
    print(st["receipt"])
    return 0 if st["status"] == "accepted" else 2 if st["status"] == "refused" else 3


def states(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    root = os.path.join(cfg["state_dir"], "runs")
    out = []
    for did in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        st = read_json(os.path.join(root, did, "state.json"), None)
        if isinstance(st, dict):
            out.append(st)
    return out


def cmd_status(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    cutoff = time.time() - 86400
    for st in states(cfg):
        live = pid_alive(st.get("pid"))
        status = st.get("status")
        if status not in FINAL and not live:
            status += " (dispatcher gone: %s)" % ("rdispatch.py collect %s finishes its live run, reap stops it" % st["id"]
                                                  if (st.get("current") or {}).get("remote") else "rdispatch.py reap %s" % st["id"])
        recent = iso_ts(st.get("updated", st["started"])) > cutoff
        if a.all or st.get("status") not in FINAL or (recent and not st.get("acked")):
            last = st.get("current") or (st.get("attempts") or [{}])[-1]
            print("%s %s task=%s level=%s attempts=%d last=%s/%s on %s%s" % (st["id"], status, st["task"], level_label(st),
                  len(st.get("attempts") or []), last.get("model", "-"), last.get("reason") or last.get("outcome") or "-",
                  last.get("node") or "-", "" if st.get("acked") or st.get("status") not in FINAL else " (not acked)"))
    return 0


def find_state(cfg: Dict[str, Any], did: str) -> Tuple[str, Dict[str, Any]]:
    path = os.path.join(cfg["state_dir"], "runs", did, "state.json")
    st = read_json(path, None)
    if not isinstance(st, dict):
        raise Refuse("no dispatch %s under %s" % (did, cfg["state_dir"]))
    return path, st


def cmd_receipt(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    _, st = find_state(cfg, a.id)
    print(st.get("receipt") or "dispatch %s is %s; no receipt yet" % (a.id, st.get("status")))
    return 0


def cmd_ack(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    path, st = find_state(cfg, a.id)
    st["acked"] = True
    atomic_json(path, st)
    print("acked %s (%s)" % (a.id, st.get("status")))
    return 0


def cmd_abort(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    path, st = find_state(cfg, a.id)
    if st.get("status") in FINAL:
        print("%s is already %s" % (a.id, st["status"]))
        return 0
    open(os.path.join(os.path.dirname(path), "ABORT"), "w").close()
    if pid_alive(st.get("pid")):
        print("abort requested; the dispatcher stops before its next attempt (a running attempt finishes or times out)")
        return 0
    return cmd_reap(argparse.Namespace(id=a.id), cfg)


def _run_dir_gone(prov: Any, h: Dict[str, Any]) -> bool:
    """True when the node answers but the run's checkout is missing; an unreachable node is False."""
    try:
        r = prov._ssh(h, "test -d %s\n" % shlex.quote("%s/src/%s" % (h["rdir"], h["repo_dir"])))
    except Exception:  # noqa: BLE001 - an unreadable node is down
        return False
    return r.returncode == 1


def cmd_reap(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    """Close dispatches whose dispatcher process is gone: abort the live attempt, keep its patch, retire the run."""
    d = make_dispatcher(cfg)
    prov = d.providers["codex"]
    n = 0
    for st in states(cfg):
        if (a.id and st["id"] != a.id) or st.get("status") in FINAL or pid_alive(st.get("pid")):
            continue
        notes, failed = [], False
        cl = prov.cl  # type: ignore[attr-defined]
        ours = {(r.get("rdir"), str(r.get("pid"))) for r in [a.get("remote") for a in st.get("attempts", [])]
                + [(st.get("current") or {}).get("remote")] if r}
        for att_dir in sorted(os.listdir(d.run_dir(st["id"]))):
            if not re.fullmatch(r"a\d+", att_dir):
                continue
            task = "%s-%s" % (st["task"], att_dir)
            _cfg, tdir, _ = cl.task_paths(st["spec"]["repo"], task)
            meta = cl.load_meta(tdir)
            if not meta.get("remote_dir") or os.path.exists(os.path.join(tdir, "RETIRED")) or meta.get("patch_applied"):
                continue
            if (meta["remote_dir"], str(meta.get("pid"))) not in ours:
                notes.append("%s skipped: started by another dispatch" % task)
                continue
            h = {"node": meta["host"], "rdir": meta["remote_dir"], "gate": (meta.get("gate_dir") or "") + "/" + task, "task": task,
                 "repo": st["spec"]["repo"], "tdir": tdir, "repo_dir": meta.get("repo_dir"), "base_sha": meta.get("base_sha"),
                 "logdir": os.path.join(d.run_dir(st["id"]), att_dir), "dispatch": st["id"], "pid": meta.get("pid")}
            try:
                prov.abort(h, "reap")
                for _ in range(12):
                    if prov.poll(dict(h, lost=0, dead=0)).get("phase") == "exited":
                        break
                    time.sleep(5)
                patch = prov.fetch_patch(h)
                with open(os.path.join(h["logdir"], "reaped.patch"), "wb") as f:
                    f.write(patch)
                outcome = prov.finish(h, False, False, "reaped orphan")
                failed = failed or outcome.startswith("retire failed")
                notes.append("%s %s" % (task, outcome))
            except Exception as e:  # noqa: BLE001 - keep reaping the others
                if isinstance(e, InfraError) and e.kind == "down" and _run_dir_gone(prov, h):
                    notes.append("run directory gone on %s; nothing live" % h["node"])
                    continue
                failed = True
                notes.append("%s not reaped: %s" % (task, e))
        if failed:
            print("reap %s incomplete, retry later: %s" % (st["id"], "; ".join(notes)))
            continue
        if st.get("wave_member") and not st.get("wave_ended"):
            note = wave_end(st["spec"])
            if re.search(r"branch .* is not a member of wave", note):
                note = ""
                notes.append("not a wave member (removed)")
            st["wave_ended"] = not note
            notes += [note] if note else []
        st.update(status="orphaned", reason="dispatcher process gone; reaped: %s" % ("; ".join(notes) or "nothing live"), acked=True)
        st["receipt"] = receipt(st, None, cfg["limits"])
        atomic_json(os.path.join(d.run_dir(st["id"]), "state.json"), st)
        telemetry(cfg["state_dir"], st)
        print("reaped %s: %s" % (st["id"], st["reason"]))
        n += 1
    if not n:
        print("nothing to reap")
    return 0


def cmd_collect(a: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    """Finish the live attempt of a dispatch whose dispatcher process is gone: gate, verify, integrity and receipt; no repair, no next rung."""
    d = make_dispatcher(cfg)
    path, st = find_state(cfg, a.id)
    with locked(path):
        st = read_json(path, {})
        cur = st.get("current") or {}
        if st.get("status") in FINAL:
            raise Refuse("%s is already %s" % (a.id, st["status"]))
        if pid_alive(st.get("pid")):
            raise Refuse("the dispatcher of %s (pid %s) is still running" % (a.id, st.get("pid")))
        if not cur.get("remote"):
            raise Refuse("%s has no launched attempt on record; close it with `rdispatch.py reap %s`" % (a.id, a.id))
        st["pid"], st["owner"] = os.getpid(), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        d.save(st)
    codex = d.providers["codex"]
    spec, task = st["spec"], cur["task"]
    _c, tdir, _ = codex.fresh("task_paths", spec["repo"], task)  # type: ignore[attr-defined]
    meta = codex.cl.load_meta(tdir)  # type: ignore[attr-defined]
    if (meta.get("remote_dir"), str(meta.get("pid"))) != (cur["remote"]["rdir"], str(cur["remote"]["pid"])):
        raise Refuse("run %s is not the one %s launched; close it with `rdispatch.py reap %s`" % (task, a.id, a.id))
    if os.path.exists(os.path.join(tdir, "RETIRED")) or meta.get("patch_applied"):
        raise Refuse("run %s is already retired or applied; close the dispatch with `rdispatch.py reap %s`" % (task, a.id))
    model = str(meta.get("model") or cur["model"])
    name = cur.get("provider") or (model.split("/", 1)[0] if "/" in model else "codex")
    prov = d.providers.get(name)
    if prov is None:
        raise Refuse("provider %s of run %s is not in rdispatch.json" % (name, task))
    rs = rung_spec(cfg, name, spec)
    logdir = os.path.join(d.run_dir(a.id), "a%d" % cur["n"])
    with open(os.path.join(logdir, "verify.sh"), "rb") as f:
        vsha = hashlib.sha256(f.read()).hexdigest()
    h = {"node": meta["host"], "host": prov.fresh("host_cfg", meta["host"]), "task": task, "repo": spec["repo"], "tdir": tdir,  # type: ignore[attr-defined]
         "rdir": meta["remote_dir"], "pid": meta["pid"], "base_sha": meta.get("base_sha") or st["base_sha"], "gate": meta["gate_dir"] + "/" + task,
         "repo_dir": meta.get("repo_dir"), "run_sh_sha256": meta.get("run_sh_sha256"), "verify_sha256": vsha, "logdir": logdir,
         "lost": 0, "dead": 0, "dispatch": a.id}
    res = {"n": cur["n"], "task": task, "provider": name, "model": cur["model"], "effort": cur.get("effort") or meta.get("effort") or "-",
           "tier": cur.get("tier") or "-", "repair": cur.get("repair") or 0, "node": meta["host"], "outcome": "", "reason": "", "detail": "",
           "logdir": logdir, "remote": cur["remote"], "collected": True}
    since = iso_ts(cur["since"])
    res = d.follow(prov, rs, h, res, since, since + (math.inf if rs["timeout_sec"] is None else rs["timeout_sec"]), st, cur.get("digest") or "")
    st.pop("current", None)
    st["attempts"].append({k: v for k, v in res.items() if k not in ("patch_bytes", "patch_text")})
    d.save(st)
    start, applied = iso_ts(st["started"]), str(res.get("applied", ""))
    if res["outcome"] == "accepted" and not applied.startswith("apply failed"):
        st = d.final(st, "accepted", res.get("note", ""), start, res)
    elif res["outcome"] == "accepted":
        st = d.final(st, "handback", "%s; verified patch kept at %s" % (applied, res["patch"]), start, res)
    else:
        st = d.final(st, "handback", "collected after the dispatcher exited: %s %s" % (res["reason"], res.get("detail", "")), start, res)
    print(st["receipt"])
    return 0 if st["status"] == "accepted" else 3


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="rdispatch.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="dispatch the JSON spec on stdin; prints only the compact receipt (run it with run_in_background)")
    p.add_argument("--dry-run", action="store_true", help="validate, resolve the base and context, show the ladder; launch nothing")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("status", help="one line per dispatch that is running, unacknowledged or orphaned")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_status)
    for name, fn, hlp in (("receipt", cmd_receipt, "print a dispatch's receipt"), ("ack", cmd_ack, "acknowledge a handback"),
                          ("abort", cmd_abort, "stop a dispatch before its next attempt (reaps it when its process is gone)")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("id")
        p.set_defaults(fn=fn)
    p = sub.add_parser("collect", help="finish the live run of a dispatch whose dispatcher process is gone, through verify to its receipt")
    p.add_argument("id")
    p.set_defaults(fn=cmd_collect)
    p = sub.add_parser("reap", help="close dispatches whose dispatcher process is gone (aborts their live run)")
    p.add_argument("id", nargs="?")
    p.set_defaults(fn=cmd_reap)
    a = ap.parse_args(argv)
    cfg = load_config()
    try:
        return a.fn(a, cfg)
    except Refuse as e:
        print("rdispatch: refused: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
