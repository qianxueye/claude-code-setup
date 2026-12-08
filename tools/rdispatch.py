#!/usr/bin/python3
"""One local entry point for coding work sent to remote models: spec on stdin, external acceptance, escalation ladder, compact receipt.

The Codex engine is codex-local.py next to this file; this tool drives it and never changes its run directories by hand.
"""
import argparse
import ast
import atexit
import contextlib
import datetime
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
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
CODEX_LOCAL = os.environ.get("RDISPATCH_CODEX_LOCAL") or os.path.join(TOOLS, "codex-local.py")
WAVE_TOOL = os.environ.get("RDISPATCH_WAVE_TOOL") or os.path.join(TOOLS, "wave.py")
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
_RUN_FLAGS: List[frozenset] = []


def run_flags() -> frozenset:
    """Options `codex-local.py run` accepts, read once from its --help; empty when that fails."""
    if not _RUN_FLAGS:
        try:
            out = subprocess.run([PY, CODEX_LOCAL, "run", "--help"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _RUN_FLAGS.append(frozenset(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", out)))
    return _RUN_FLAGS[0]

# Plain configuration; rdispatch.json "limits" overrides each.
LIMITS = {
    "timeout_sec": 2700, "max_turns": 150, "repair_rounds": 2, "max_rungs": 3, "max_diff_lines": 800,
    "hint_chars": 150, "error_chars": 600, "infra_retries": 3, "cooldown_sec": 300, "cooldown_max_sec": 3600,
    "busy_cooldown_sec": 120, "launch_wait_sec": 90, "launch_timeout_sec": 1200, "poll_sec": 20, "lost_polls": 8,
    "verify_timeout_sec": 1200, "verify_gate_sec": 900, "receipt_lines": 40, "hunk_lines": 20, "verify_tail_lines": 8,
    "stat_lines": 12, "context_lines": 400, "line_chars": 200, "no_capacity_wait_sec": 1800,
    "slot_check_sec": 10, "tunnel_wait_sec": 30, "tunnel_margin_sec": 600,
}
RUNG_CAPS = ("timeout_sec", "max_turns", "repair_rounds")  # rdispatch.json providers.<name>.limits may lower these for its rungs
DEFAULT_CONFIG = {
    "state_dir": "~/.claude/tools/remote-dispatch",
    "default_repo": "",
    "limits": {},
    "pools": {
        "fast": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "none"},
                 {"provider": "codex", "model": "gpt-6-luna", "effort": "medium"}],
        "standard": [{"provider": "deepseek", "model": "deepseek-flash", "effort": "high"},
                     {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}],
        "astra": [{"provider": "codex", "model": "gpt-6.2-astra", "effort": "xhigh"}],
        "slim": [{"provider": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
                 {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}],
        "refactor": [{"provider": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
                     {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}],
    },
    "escalate_to": "astra",
    "packages": {"refactor": {"pool": "refactor", "escalate": False, "require_steps": True}, "slim": {"pool": "slim", "escalate": False, "require_steps": True}},
    "providers": {"codex": {"nodes": []}, "deepseek": {"enabled": False, "peak_utc": {"weekdays": [0, 1, 2, 3, 4],
                                                                                        "ranges": ["01:00-04:00", "06:00-10:00"]}}},
    "api_error_patterns": [r"\b429\b", r"rate.?limit", r"\b5\d\d\b.*(error|status)", r"stream (error|disconnected)",
                           r"usage limit", r"unauthori[sz]ed", r"connection (reset|refused|closed)", r"timed? ?out"],
}
FINAL = {"accepted", "handback", "refused", "orphaned"}
LAUNCH_GRACE_SEC = 360  # above codex-local's 300 s ssh cap for the start step
STEP_RE = r'^\{"type":"item\.completed","item":\{"id":"[^"]*","type":"(command_execution|file_change|mcp_tool_call|web_search)"'
SPEC_KEYS = {"repo", "task", "pool", "provider", "fallback_provider", "goal", "steps", "allowed_write_paths", "verify_cmd", "timeout_sec", "max_turns",
             "base", "branch", "context", "rulings", "max_diff_lines", "repair_rounds", "max_rungs", "apply", "kind", "wave", "seed_dispatch",
             "item", "dest", "package", "allow_duplicate", "run_checks"}
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")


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
        elif isinstance(v, dict) and isinstance(cfg.get(k), dict) and k != "pools":
            cfg[k] = dict(cfg[k], **v)
        else:
            cfg[k] = v
    cfg["limits"] = dict(LIMITS, **(cfg.get("limits") or {}))
    cfg["state_dir"] = os.path.expanduser(cfg["state_dir"])
    if not os.path.isabs(cfg["state_dir"]):
        cfg["state_dir"] = os.path.join(os.path.dirname(os.path.abspath(path)), cfg["state_dir"])
    return cfg


def rung_spec(cfg: Dict[str, Any], provider: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    """The spec a rung of `provider` runs under: its limits lower the caps, and a null limits.max_turns removes the tool-step cap."""
    caps = (cfg["providers"].get(provider) or {}).get("limits") or {}
    rs = dict(spec, **{k: min(spec[k], int(caps[k])) for k in RUNG_CAPS if caps.get(k) is not None})
    if "max_turns" in caps and caps["max_turns"] is None:
        rs["max_turns"] = None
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


class Health:
    """Per-node cooldown with doubling backoff, shared by parallel dispatchers through a file lock."""

    def __init__(self, path: str, limits: Dict[str, Any], clock: Callable[[], float]):
        self.path, self.lim, self.clock = path, limits, clock

    def cooling(self, node: str) -> Optional[str]:
        ent = read_json(self.path, {}).get(node) or {}
        until = float(ent.get("cooldown_until") or 0)
        return ("cooling down until %s (%s)" % (now_iso(until), ent.get("last_error", ""))) if until > self.clock() else None

    def fail(self, node: str, kind: str, detail: str) -> None:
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
    """spec.wave as an open wave of spec.repo that spec.branch has not joined; a member branch's fix round stays with codex-local."""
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
        raise Refuse("branch %s is already a member of wave %s; its fix round runs as codex-local.py run --wave"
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


def validate_spec(spec: Any, cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(spec, dict):
        raise Refuse("spec must be one JSON object on stdin")
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        raise Refuse("unknown spec fields: %s" % ", ".join(unknown))
    for k in ("goal", "verify_cmd", "branch") + (() if spec.get("wave") else ("base",)):
        if not isinstance(spec.get(k), str) or not spec[k].strip():
            raise Refuse("spec.%s is required (non-empty string)" % k)
    for k in ("base", "wave"):
        if k in spec and (not isinstance(spec[k], str) or not spec[k].strip()):
            raise Refuse("spec.%s must be a non-empty string" % k)
    if "seed_dispatch" in spec and not re.fullmatch(r"d\d{8}-[0-9a-f]{6}", str(spec["seed_dispatch"])):
        raise Refuse("spec.seed_dispatch must be a dispatch id such as d12081200-abc123")
    if "allow_duplicate" in spec:
        if not isinstance(spec["allow_duplicate"], str) or not spec["allow_duplicate"].strip():
            raise Refuse("spec.allow_duplicate must be the reason, a non-empty string")
        if "--allow-duplicate" not in run_flags():
            raise Refuse("spec.allow_duplicate needs `codex-local.py run --allow-duplicate`, which this codex-local.py does not offer")
    paths = spec.get("allowed_write_paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise Refuse("spec.allowed_write_paths is required: a non-empty list of repo-relative paths, dir/ prefixes or globs")
    for p in paths:
        if p.startswith("/") or ".." in p.split("/") or re.fullmatch(r"[*/]+", p) or \
                (any(c in p for c in "*?[") and fnmatch.fnmatchcase("a", p) and fnmatch.fnmatchcase("z/q.y", p)):
            raise Refuse("allowed path %r is absolute, climbs out, or allows everything" % p)
    for k in ("item", "dest"):
        if k in spec and (not isinstance(spec[k], str) or not spec[k].strip() or "\0" in spec[k]):
            raise Refuse("spec.%s must be a non-empty string without NUL (codex-local --%s)" % (k, k))
        if k in spec and "--" + k not in run_flags():
            raise Refuse("spec.%s needs `codex-local.py run --%s`, which this codex-local.py does not offer" % (k, k))
    pool = spec.get("pool", "standard")
    steps = spec.get("steps", [])
    if not isinstance(steps, list) or not all(isinstance(s, str) and s.strip() for s in steps):
        raise Refuse("spec.steps must be a list of non-blank strings")
    if spec.get("package") is not None:
        rule = cfg.get("packages", {}).get(spec["package"]) if isinstance(spec["package"], str) else None
        if not rule:
            raise Refuse("spec.package must be one of %s" % ", ".join(sorted(cfg.get("packages", {}))))
        if "pool" in spec and spec["pool"] != rule["pool"]:
            raise Refuse("package %s runs on pool %s; drop spec.pool" % (spec["package"], rule["pool"]))
        if rule.get("require_steps") and not steps:
            raise Refuse("package %s needs its checked requirements in spec.steps" % spec["package"])
        pool = rule["pool"]
    if pool not in cfg["pools"]:
        raise Refuse("spec.pool must be one of %s" % ", ".join(sorted(cfg["pools"])))
    for k in ("timeout_sec", "max_turns", "max_diff_lines", "repair_rounds", "max_rungs"):
        if k in spec and (not isinstance(spec[k], int) or isinstance(spec[k], bool) or spec[k] < 0):
            raise Refuse("spec.%s must be a non-negative integer" % k)
    if spec.get("kind", "fix") != "fix":
        raise Refuse("rdispatch v1 runs kind=fix only")
    text = json.dumps(spec, ensure_ascii=False)
    if "「" in text or "」" in text:
        raise Refuse("spec quotes text in 「」; cite record ids instead (codex-local refuses quoted rulings)")
    if spec.get("task") is not None and not TASK_RE.fullmatch(str(spec["task"])):
        raise Refuse("spec.task must match %s" % TASK_RE.pattern)
    out = dict(spec)
    out["repo"] = out.get("repo") or cfg.get("default_repo") or ""
    if not out["repo"]:
        raise Refuse("spec.repo is required (rdispatch.json sets no default_repo)")
    out["pool"] = pool
    if "fallback_provider" in spec:
        fb = spec["fallback_provider"]
        if not (cfg["providers"].get(spec.get("provider") or "") or {}).get("rungs"):
            raise Refuse("spec.fallback_provider needs spec.provider to name a provider that has rungs")
        if not isinstance(fb, str) or fb == spec["provider"] or not (cfg["providers"].get(fb) or {}).get("rungs"):
            raise Refuse("spec.fallback_provider must name another provider that has rungs in rdispatch.json")
    lim = cfg["limits"]
    for k in ("timeout_sec", "max_turns", "max_diff_lines", "repair_rounds", "max_rungs"):
        out.setdefault(k, lim[k])
    out.setdefault("apply", True)
    if not isinstance(out["apply"], bool):
        raise Refuse("spec.apply must be true or false")
    out.setdefault("run_checks", True)
    if not isinstance(out["run_checks"], bool):
        raise Refuse("spec.run_checks must be true or false")
    out.setdefault("steps", [])
    out.setdefault("rulings", [])
    out.setdefault("context", {})
    return out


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
                   "quoted": '"' in line[11:]}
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


def check_patch(patch: str, allowed: List[str], max_lines: int) -> Dict[str, Any]:
    files = patch_files(patch)
    changed = sorted({p for f in files for p in f["paths"]})
    quoted = {p for f in files if f["quoted"] for p in f["paths"]}  # git C-quoted the name: its exact bytes are unknown here
    outside = [p for p in changed if p in quoted or not path_allowed(p, allowed)]
    size = sum(f["add"] + f["del"] for f in files)
    res = {"files": changed, "outside": outside, "size": size, "add": sum(f["add"] for f in files),
           "del": sum(f["del"] for f in files), "ok": True, "reason": ""}
    if not files:
        res.update(ok=False, reason="empty")
    elif outside:
        res.update(ok=False, reason="path_violation")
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


def paths_overlap(a: List[str], b: List[str]) -> List[str]:
    """Pairs of allowed-path patterns that can name the same file."""
    return ["%s ~ %s" % (x, y) for x in a for y in b if _may_meet(x, y)]


# ---------------------------------------------------------------- errors, fingerprints, hints

ERR_RE = re.compile(r"(FAILED|ERROR|Error|error:|AssertionError|assert |Traceback|^E\s{2,}|failed|Exception)")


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


def task_body(spec: Dict[str, Any], att: Dict[str, Any], context: List[str]) -> str:
    goal = spec["goal"].strip()
    L = ["# Task: %s" % goal.splitlines()[0][:120], "",
         "Dispatched by rdispatch %s, attempt %d (%s %s)." % (att["dispatch"], att["n"], att["model"], att["effort"]),
         "Rulings: %s." % (", ".join(spec["rulings"]) or "none"), "", "## Goal", goal, ""]
    if spec["steps"]:
        L += ["## Steps", *["%d. %s" % (i + 1, s) for i, s in enumerate(spec["steps"])], ""]
    L += ["## Files you may change",
          "Only these paths (a file or directory with everything below it, or a glob). A change to any other path is refused and the attempt is discarded:",
          *["- `%s`" % p for p in spec["allowed_write_paths"]], "",
          "## Acceptance",
          "After you exit, the dispatcher runs this command in your checkout, outside your sandbox, and accepts the change only on exit code 0:",
          "`%s`" % spec["verify_cmd"],
          *(["Run it yourself before you finish. Do not weaken tests or checks to make it pass unless a step says so."] if spec.get("run_checks", True) else
            ["Run no tests and no checks: no test suites, linters or structure checks, even where the repository's own instructions ask for them. "
             "The dispatcher runs the acceptance command after you exit."]), "",
          "## Limits",
          "Finish within %d minutes%s; the run is stopped past %s. The diff may have at most %d changed lines. "
          "Leave the changes uncommitted in the working tree." % (spec["timeout_sec"] // 60, "" if spec["max_turns"] is None else " and %d tool steps" % spec["max_turns"],
                                                                  "that" if spec["max_turns"] is None else "either", spec["max_diff_lines"]), ""]
    L += context
    if spec.get("seed_dispatch") and not att.get("error"):
        L += ["## Starting point", "This checkout already holds the change that dispatch %s made for this goal. Run the acceptance command first; "
              "change files only where it fails." % spec["seed_dispatch"], ""]
    if att.get("error"):
        L += ["## Repair round %d" % att["repair"],
              "Your previous attempt's changes are already applied in this checkout. The acceptance command failed with:",
              "```", att["error"], "```", "Fix the cause and keep the rest of the change.", ""]
    if att.get("hint"):
        L += ["## Note from an earlier attempt", att["hint"], ""]
    L += ["## Final message", "At most 10 lines: what changed and the acceptance command's result."]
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

    def launch(self, att: Dict[str, Any], node: str, body: str, verify_cmd: str, seed: Optional[bytes]) -> Dict[str, Any]:
        raise NotImplementedError

    def poll(self, h: Dict[str, Any]) -> Dict[str, Any]:
        """{phase: running|gate|exited|lost, steps: int, exit_code, exit_line}."""
        raise NotImplementedError

    def abort(self, h: Dict[str, Any], reason: str) -> None:
        raise NotImplementedError

    def fetch_patch(self, h: Dict[str, Any]) -> bytes:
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


def launch_failure_kind(rc: int, text: str) -> Optional[str]:
    """Infra kind of a failed codex-local launch, or None for a refusal; a timeout without ssh errors is local queueing, not a down node."""
    if re.search(r"Codex runs active on|at or above its \d+ cores|another `codex-local.py run` held", text):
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


def load_codex_local() -> Any:
    spec = importlib.util.spec_from_file_location("codex_local_engine", CODEX_LOCAL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class CodexProvider(Provider):
    """Codex models on the build nodes through codex-local.py (subprocess for run/report/retire, imported helpers for probes)."""
    name = "codex"
    engine = "codex"

    def __init__(self, cfg: Dict[str, Any], health: Health, logdir_of: Callable[[Dict[str, Any]], str]):
        self.cfg, self.health, self.logdir_of = cfg, health, logdir_of
        self.lim = cfg["limits"]
        self._cl: Any = None
        self.api_re = re.compile("|".join(cfg["api_error_patterns"]), re.I)

    @property
    def cl(self) -> Any:
        if self._cl is None:
            self._cl = load_codex_local()
        return self._cl

    def fresh(self, fn: str, *args: Any) -> Any:
        """Call a codex-local helper that re-reads its config files, reloading codex-local once if it refuses them.

        An install can give those files a field that only the new codex-local.py accepts, while this process still holds the old module.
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
        return True, ""

    def nodes(self, repo: str) -> List[Tuple[str, int]]:
        pc = self.cfg["providers"].get(self.name, {})
        allow, flag = pc.get("nodes") or [], (pc.get("host_flag_by_repo") or {}).get(repo)
        registry = self.fresh("enabled_hosts" if hasattr(self.cl, "enabled_hosts") else "load_hosts")
        cl = self.cl
        hosts = {n: h for n, h in registry.items()
                 if (not allow or n in allow) and h.get("enabled", True) and not h.get("reverted") and not h.get("cloud")
                 and (not flag or h.get(flag)) and (self.engine == "codex" or h.get(self.engine))}
        out: Dict[str, int] = {}

        def probe(name: str, h: Dict[str, Any]) -> None:
            if self.health.cooling(name):
                return
            scan = '"%s"/*/' % cl.remote_path(h["work_root"], "$HOME").rstrip("/")
            r = cl.ssh_run(h, "bash -s", cl.probe_script(h, [], scan=scan).encode(), timeout=30)
            if r.returncode:
                self.health.fail(name, "down", cl.ssh_err(r))
                return
            info = cl.parse_probe(cl.ssh_text(r))
            live = [d for d, x in info["runs"].items() if x["alive"] and not x["exit"]]
            other = cl.foreign_codex(info["ps"], cl.remote_path(h["work_root"], info["home"]))
            out[name] = h["max_runs"] - len(live) - len(other)
        threads = [threading.Thread(target=probe, args=(n, h)) for n, h in hosts.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        return sorted(((n, f) for n, f in out.items() if f > 0), key=lambda kv: (-kv[1], kv[0]))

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
        cmd = [PY, CODEX_LOCAL, "run", task, "--repo", repo, "--base", att["base_sha"], "--branch", att["branch"],
               "--model", self.worker_model(att), "--effort", att["effort"], "--host", node, "--no-wait",
               "--verify-file", vfile, "--verify-timeout", str(self.lim["verify_timeout_sec"]),
               "--verify-gate-sec", str(self.lim["verify_gate_sec"])]
        if self.engine != "codex":
            cmd += ["--engine", self.engine]
        for k in ("item", "dest", "allow_duplicate"):
            if att.get(k):
                cmd += ["--" + k.replace("_", "-"), att[k]]
        wt = branch_worktree(cfg_repo["repo"], att["branch"])
        if wt:
            cmd += ["--wt", wt]
        if seed:
            sfile = os.path.join(logdir, "seed.patch")
            with open(sfile, "wb") as f:
                f.write(seed)
            cmd += ["--seed-patch", sfile]
        env = dict(os.environ, CODEX_HOST_LOAD_WAIT_S=str(self.lim["launch_wait_sec"]), RDISPATCH_ID=att["dispatch"])
        if "--gate-only" in run_flags():  # the launch gates refuse before the task record is written, so a refusal leaves none behind
            try:
                g = subprocess.run(cmd + ["--gate-only"], capture_output=True, text=True, env=env, timeout=self.lim["launch_timeout_sec"])
            except subprocess.TimeoutExpired:
                raise InfraError("busy", node, "codex-local run --gate-only timed out after %ss" % self.lim["launch_timeout_sec"], reusable=True)
            if g.returncode:
                raise Refuse("codex-local refused the launch: %s" % ((g.stderr + g.stdout).strip().splitlines() or ["rc=%d" % g.returncode])[-1][:300])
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
                    # Once run-meta names the remote dir, codex-local is starting the run (ssh step capped at 300 s): killing it would orphan the run.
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
            raise Refuse("codex-local refused the launch: %s" % last[:300])
        return {"node": node, "host": host, "task": task, "repo": repo, "tdir": tdir, "rdir": meta["remote_dir"], "pid": meta["pid"],
                "base_sha": meta.get("base_sha") or att["base_sha"], "gate": meta["gate_dir"] + "/" + task,
                "repo_dir": meta.get("repo_dir"), "run_sh_sha256": meta.get("run_sh_sha256"),
                "verify_sha256": hashlib.sha256(open(vfile, "rb").read()).hexdigest(), "logdir": logdir, "lost": 0, "dead": 0}

    def worker_model(self, att: Dict[str, Any]) -> str:
        return att["model"]

    def poll(self, h: Dict[str, Any]) -> Dict[str, Any]:
        d, g = shlex.quote(h["rdir"]), shlex.quote(h["gate"])
        script = "\n".join([
            "[ -d %s ] || echo MISSING" % d,
            "echo \"EXIT $(cat %s/exit-status 2>/dev/null)\"" % d,
            "if kill -0 %d 2>/dev/null; then echo ALIVE 1; else echo ALIVE 0; fi" % int(h["pid"]),
            "[ -e %s.wait ] && echo WAIT" % g,
            "[ -e %s.go ] && echo GO" % g,
            "echo \"STEPS $(grep -cE %s %s/events.jsonl 2>/dev/null)\"" % (shlex.quote(STEP_RE), d),
        ]) + "\n"
        r = self._ssh(h, script, timeout=30)
        if r.returncode:
            h["lost"] += 1
            return {"phase": "lost" if h["lost"] >= self.lim["lost_polls"] else "running", "steps": h.get("steps", 0)}
        h["lost"] = 0
        out = self.cl.ssh_text(r)
        m = re.search(r"^STEPS (\d+)", out, re.M)
        h["steps"] = int(m.group(1)) if m else h.get("steps", 0)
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
        return {"phase": "running", "steps": h["steps"]}

    def abort(self, h: Dict[str, Any], reason: str) -> None:
        d, g = h["rdir"], h["gate"]
        self._ssh(h, ": > %s.abort\npkill -TERM -f -- %s || true\n" % (shlex.quote(g), shlex.quote("--events %s/events.jsonl" % d)))

    def fetch_patch(self, h: Dict[str, Any]) -> bytes:
        src = "%s/src/%s" % (h["rdir"], h["repo_dir"])
        r = self._ssh(h, "cd %s && git add -N . && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.quotepath GIT_CONFIG_VALUE_0=false git diff --binary %s\n" % (shlex.quote(src), shlex.quote(h["base_sha"])), timeout=300)
        if r.returncode:
            raise InfraError("down", h["node"], "cannot read the node checkout: %s" % self.cl.ssh_err(r))
        return r.stdout if isinstance(r.stdout, bytes) else str(r.stdout).encode()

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
                    r = subprocess.run([PY, CODEX_LOCAL, "report", h["task"], "--repo", h["repo"], "--expect-sha256", h["digest"]],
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
                r = subprocess.run([PY, CODEX_LOCAL, "retire", h["task"], "--repo", h["repo"], "--reason",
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

    def ladder(self, spec: Dict[str, Any], now: float) -> Tuple[List[Dict[str, Any]], List[str]]:
        esc = self.cfg.get("escalate_to")
        named = self.cfg["providers"].get(spec.get("provider") or "") or {}
        own = named.get("rungs")
        # spec.fallback_provider: a trial provider whose rungs follow the named one's, so its outage moves the work there
        fb = spec.get("fallback_provider") if own else None
        fb_rungs = (self.cfg["providers"].get(fb or "") or {}).get("rungs")
        trial = {spec.get("provider"), fb} if fb_rungs else {spec.get("provider")}
        entries = [dict(e, tier="pool") for e in self.cfg["pools"][spec["pool"]]]
        if esc and esc != spec["pool"] and self.cfg.get("packages", {}).get(spec.get("package") or "", {}).get("escalate", True):
            entries += [dict(e, tier="heavy") for e in self.cfg["pools"][esc]]
        if spec["pool"] == esc:
            entries = [dict(e, tier="heavy") for e in entries]
        if spec.get("provider") and own:  # a trial provider sits in no pool: its own rungs, then spec.pool's ladder as usual
            # tier "trial": an infra failure there hands the work back instead of moving sideways into the pool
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
        base_sha, _repo_path, context = resolve(spec)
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
        ladder, skipped = self.ladder(spec, start)
        st = {"id": did, "task": task, "spec": spec, "status": "running", "pid": os.getpid(),
              "owner": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "started": now_iso(start), "base_sha": base_sha,
              "skipped": skipped, "overlap": self.overlap(spec, did), "attempts": [], "acked": False}
        if seed_path:
            st["seed"] = seed_path
        self.save(st)
        if not ladder:
            return self.final(st, "handback", "no available model in pool %s (%s)" % (spec["pool"], "; ".join(skipped)), start)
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
        hint, n, rungs = "", 0, 0
        reuse: Optional[str] = None  # task name whose launch started no run; its record is reused, not left open
        i = 0
        last: Dict[str, Any] = {}
        while i < len(ladder) and rungs < spec["max_rungs"]:
            rung = ladder[i]
            rungs += 1
            rs = rung_spec(self.cfg, rung["provider"], spec)
            seed = seed0  # each rung starts from the seed dispatch's patch, if any
            error, prev_fp, repairs, infra = "", None, 0, 0
            lateral = False
            while True:
                n += 1
                if os.path.exists(os.path.join(self.run_dir(did), "ABORT")):
                    return self.final(st, "handback", "aborted by request", start)
                att = {"dispatch": did, "n": n, "task": reuse or "%s-a%d" % (task, n), "reuse": bool(reuse), "repo": spec["repo"], "branch": spec["branch"],
                       "item": spec.get("item"), "dest": spec.get("dest"), "allow_duplicate": spec.get("allow_duplicate"),
                       "base_sha": base_sha, "provider": rung["provider"], "model": rung["model"], "effort": rung["effort"], "warmup": rung.pop("warmup", None),
                       "tier": rung["tier"], "repair": repairs, "error": error, "hint": hint, "started": now_iso(self.clock()),
                       "timeout_sec": rs["timeout_sec"]}
                res = self.attempt(rs, att, context, seed, st)
                if res.get("reason") != "no_capacity":
                    reuse = res.get("reuse_task")
                st.pop("current", None)
                st["attempts"].append({k: v for k, v in res.items() if k not in ("patch_bytes", "patch_text")})
                self.save(st)
                last = res
                if res["outcome"] == "infra":
                    infra += 1
                    n_left = self.lim["infra_retries"] - infra
                    if n_left >= 0 and res.get("retry_node", True):
                        continue
                    nxt = next((j for j in range(i + 1, len(ladder)) if ladder[j]["tier"] == rung["tier"]), None)
                    if nxt is None:
                        return self.final(st, "handback", "infra: %s (no healthy node or alternate model left)" % res["reason"], start)
                    i, lateral = nxt, True
                    rungs -= 1
                    break
                if res["outcome"] == "accepted":
                    if str(res.get("applied", "")).startswith("apply failed"):
                        return self.final(st, "handback", "%s; verified patch kept at %s" % (res["applied"], res["patch"]), start, res)
                    return self.final(st, "accepted", "", start, res)
                if res["reason"] == "verify" and repairs < rs["repair_rounds"]:
                    if prev_fp is not None and res["fingerprint"] == prev_fp:
                        res["note"] = st["attempts"][-1]["note"] = "same error fingerprint twice; repairs stopped"
                        self.save(st)
                    else:
                        prev_fp = res["fingerprint"]
                        repairs += 1
                        seed, error = res["patch_bytes"], res["error"]
                        continue
                hint = negative_hint(rung["model"], res["reason"], res.get("detail", ""), self.lim["hint_chars"])
                break
            if not lateral:
                i += 1
        return self.final(st, "handback", "ladder exhausted: %s" % (last.get("reason") or "no attempt"), start)

    def attempt(self, spec: Dict[str, Any], att: Dict[str, Any], context: List[str], seed: Optional[bytes],
                st: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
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
        if not cands:
            waited = 0.0
            while not cands and waited < self.lim["no_capacity_wait_sec"]:
                self.sleep(self.lim["poll_sec"] * 3)
                waited += self.lim["poll_sec"] * 3
                cands = prov.nodes(spec["repo"])
            if not cands:
                res.update(outcome="infra", reason="no_capacity", detail="no healthy node", retry_node=False, wall=int(self.clock() - t0))
                return res
        node = cands[0][0]
        res["node"] = node
        h: Dict[str, Any] = {}
        try:
            h = prov.launch(dict(att), node, body, spec["verify_cmd"], seed)
        except InfraError as e:
            return self.infra(prov, h, res, e, t0)
        h["dispatch"] = att["dispatch"]
        res["remote"] = {k: h.get(k) for k in ("rdir", "pid", "gate")}
        if st is not None:
            st["current"] = {"n": att["n"], "task": att["task"], "provider": att["provider"], "model": att["model"], "effort": att["effort"],
                             "tier": att["tier"], "repair": att["repair"], "node": node, "since": now_iso(self.clock()), "remote": res["remote"]}
            self.save(st)
        return self.follow(prov, spec, h, res, t0, self.clock() + spec["timeout_sec"], st)

    def follow(self, prov: Provider, spec: Dict[str, Any], h: Dict[str, Any], res: Dict[str, Any], t0: float, deadline: float,
               st: Optional[Dict[str, Any]] = None, digest: str = "") -> Dict[str, Any]:
        """Watch a launched run through gate, verify and integrity to its result; `collect` resumes here for a gone dispatcher."""
        logdir = res["logdir"]
        try:
            aborted = ""
            check: Optional[Dict[str, Any]] = None
            patch = b""
            while True:
                p = prov.poll(h)
                if p["phase"] == "lost":
                    raise InfraError("lost", res["node"], "lost contact for %d polls" % self.lim["lost_polls"])
                if not aborted:
                    if spec["max_turns"] is not None and p.get("steps", 0) > spec["max_turns"]:
                        aborted = "max_turns"
                    elif p["phase"] != "exited" and self.clock() > deadline:
                        aborted = "timeout"
                    if aborted and p["phase"] != "exited":
                        prov.abort(h, aborted)
                if p["phase"] == "gate" and not aborted:
                    patch = prov.fetch_patch(h)
                    if self.clock() > deadline:
                        aborted = "timeout"
                        prov.abort(h, aborted)
                        continue
                    digest = hashlib.sha256(patch).hexdigest()
                    check = check_patch(patch.decode("utf-8", "replace"), spec["allowed_write_paths"], spec["max_diff_lines"])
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
                    "%d s" % spec["timeout_sec"] if aborted == "timeout" else "%d tool steps" % spec["max_turns"]))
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
                check = check_patch(patch.decode("utf-8", "replace"), spec["allowed_write_paths"], spec["max_diff_lines"])
            res["check"] = {k: check[k] for k in ("files", "outside", "size", "add", "del")}
            if not check["ok"]:
                detail = {"empty": "made no change",
                          "path_violation": "changed %s outside the allowed paths" % ", ".join(check["outside"][:3]),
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
            if rc != 0:
                err = compress_error(vlog, self.lim["error_chars"])
                if rc == 124:
                    err = "verify timed out after %d s" % self.lim["verify_timeout_sec"]
                res.update(outcome="fail", reason="verify", detail=(err.splitlines() or [""])[0], error=err,
                           fingerprint="timeout" if rc == 124 else fingerprint(err))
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

    def infra(self, prov: Provider, h: Dict[str, Any], res: Dict[str, Any], e: InfraError, t0: float) -> Dict[str, Any]:
        if e.kind == "endpoint" or res.get("collected"):  # the model's server failed, or the dispatcher did: no cooldown, no other node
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
    line = {"ts": now_iso(), "task_id": st["task"], "dispatch": st["id"], "pool": st["spec"]["pool"], "model": last.get("model"),
            "effort": last.get("effort"), "node": last.get("node"), "status": st["status"],
            "escalated": any(a.get("tier") == "heavy" for a in st["attempts"]) and st["spec"]["pool"] != "astra",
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
    L = ["rdispatch %s %s task=%s pool=%s provider=%s model=%s/%s node=%s attempts=%d (repairs %d, infra %d) wall=%ss tokens in=%s cached=%s out=%s"
         % (st["id"], st["status"].upper(), st["task"], st["spec"]["pool"], last.get("provider", "-"), last.get("model", "-"), last.get("effort", "-"),
            last.get("node") or "-", len(atts), sum(1 for a in atts if a.get("repair")), sum(1 for a in atts if a.get("outcome") == "infra"),
            st.get("wall", "?"), human(tok["input_tokens"]), human(tok["cached_input_tokens"]), human(tok["output_tokens"]))]
    if st.get("reason"):
        L.append(cut("reason: " + st["reason"]))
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
            L.append(cut("next: `codex-local.py report %s --repo %s --wt <clean worktree at %s>` applies the verified patch, then `rdispatch.py ack %s`"
                         % (res["task"], st["spec"]["repo"], str(st.get("base_sha") or "-")[:12], st["id"])))
        elif st["status"] == "handback":
            L.append(cut("next: re-dispatch with a corrected spec and \"seed_dispatch\": \"%s\" to start from %s, or take it over; then `rdispatch.py ack %s`"
                         % (st["id"], res.get("patch"), st["id"])))
        elif st["spec"].get("apply", True):
            L.append("next: review the hunks, then codex-local.py commit %s --repo %s -m ... (or discard)" % (res["task"], st["spec"]["repo"]))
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

def resolver(cfg: Dict[str, Any]) -> Callable[[Dict[str, Any]], Tuple[str, str, List[str]]]:
    def resolve(spec: Dict[str, Any]) -> Tuple[str, str, List[str]]:
        reg = read_json(os.path.join(TOOLS, "codex-local.repos.json"), {})
        repo = reg.get(spec["repo"])
        if not isinstance(repo, dict) or not repo.get("repo"):
            raise Refuse("repo %s is not a codex-local repository with a path" % spec["repo"])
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
        return sha, path, context_section(spec, path, sha, cfg["limits"]["context_lines"])
    return resolve


class PiProvider(CodexProvider):
    """A non-Codex model run through pi on nodes whose codex-local hosts entry has a pi wrapper; skipped, never failed, while disabled or in its peak window.

    With providers.<name>.tunnel, the model's server is reachable only from this machine: each run gets its own ssh reverse tunnel,
    closed at finish and bounded by a remote sleep, and a models file that points pi at the tunnel (README "pi 节点").
    """
    engine = "pi"

    def __init__(self, name: str, cfg: Dict[str, Any], health: Health, logdir_of: Callable[[Dict[str, Any]], str]):
        super().__init__(cfg, health, logdir_of)
        self.name, self.pcfg = name, cfg["providers"].get(name) or {}
        self.tunnels: Dict[str, subprocess.Popen] = {}
        atexit.register(lambda: [self.close_tunnel(t) for t in list(self.tunnels)])

    def available(self, model: str, now: float) -> Tuple[bool, str]:
        if not self.pcfg.get("enabled"):
            return False, "%s is disabled in rdispatch.json" % self.name
        if in_peak(now, self.pcfg.get("peak_utc") or {}):
            return False, "%s peak window (UTC)" % self.name
        if "--engine" not in run_flags():
            return False, "codex-local.py run offers no --engine"
        if self.pcfg.get("tunnel"):
            why = self.slot_state()
            if why:
                return False, "%s: %s" % (self.name, why)
        return True, ""

    def slot_state(self) -> str:
        """'' when the tunnel target has an idle slot, else why not; an endpoint failure gets tunnel.warmup_cmd and one more check, noted in self.warmup."""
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
        self.warmup = "warm-up rc=%s in %.1fs, then %s" % (rc, time.monotonic() - t0, why or "an idle slot")
        return "%s; %s" % (first, self.warmup) if why else ""

    def slots(self) -> str:
        """'' when the tunnel target answers /slots with an idle slot, else why not; asked directly, never through a proxy."""
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open("http://%s/slots" % self.pcfg["tunnel"]["target"], timeout=self.lim["slot_check_sec"]) as r:
                slots = json.load(r)
        except urllib.error.HTTPError as e:
            return "endpoint answered HTTP %d" % e.code
        except (OSError, ValueError) as e:
            return "endpoint unreachable: %s" % e
        if not isinstance(slots, list) or not any(isinstance(x, dict) and x.get("is_processing") is False for x in slots):
            return "no idle slot"
        return ""

    def worker_model(self, att: Dict[str, Any]) -> str:
        return "%s/%s" % (self.name, att["model"])

    def exit_class(self, h: Dict[str, Any], p: Dict[str, Any]) -> Optional[str]:
        kind = super().exit_class(h, p)
        return "endpoint" if kind == "api" else kind

    def launch(self, att: Dict[str, Any], node: str, body: str, verify_cmd: str, seed: Optional[bytes]) -> Dict[str, Any]:
        t = self.pcfg.get("tunnel")
        if not t:
            return super().launch(att, node, body, verify_cmd, seed)
        host = self.fresh("host_cfg", node)
        cl, task, port = self.cl, att["task"], int(t["port"])
        life = self.lim["launch_timeout_sec"] + int(att.get("timeout_sec") or self.lim["timeout_sec"]) + self.lim["tunnel_margin_sec"]
        log = open(os.path.join(self.logdir_of(att), "tunnel.log"), "wb")
        self.tunnels[task] = subprocess.Popen(
            ["ssh"] + cl.SSH_OPTS + ["-o", "ExitOnForwardFailure=yes", "-R", "127.0.0.1:%d:%s" % (port, t["target"]), host["ssh"], "sleep %d" % life],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        gfile = cl.dq(cl.remote_path(host["work_root"], "$HOME").rstrip("/") + "/.rdispatch/" + task + ".pi-models.json")
        try:
            probe = "curl -s --noproxy '*' -m 5 -o /dev/null -w '%%{http_code}' http://127.0.0.1:%d/slots" % port
            deadline, code = time.monotonic() + self.lim["tunnel_wait_sec"], ""
            while time.monotonic() < deadline and self.tunnels[task].poll() is None:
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
        base, _path, ctx = resolver(cfg)(spec)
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
            print("%s %s task=%s pool=%s attempts=%d last=%s/%s on %s%s" % (st["id"], status, st["task"], st["spec"]["pool"],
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
                failed = True
                notes.append("%s not reaped: %s" % (task, e))
        if failed:
            print("reap %s incomplete, retry later: %s" % (st["id"], "; ".join(notes)))
            continue
        if st.get("wave_member") and not st.get("wave_ended"):
            note = wave_end(st["spec"])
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
    res = d.follow(prov, rs, h, res, since, since + rs["timeout_sec"], st, cur.get("digest") or "")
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
