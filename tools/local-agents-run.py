#!/usr/bin/python3
"""Scaffold, launch, summarise and commit local Codex runs for registered projects."""
import argparse
import ast
import tokenize
import inspect
import io
import calendar
import contextlib
import datetime
import fcntl
import glob
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, Tuple

Cfg = Dict[str, Any]
PREV_RE = re.compile(r"\.prev-\d{6}$")  # the set-aside name `run` suggests for an occupied task dir
REGISTRY_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "local-agents-run.repos.json")
STRUCTURE_RULES_LOG = "structure-rules.log"
MODELS_CACHE = os.path.expanduser("~/.codex/models_cache.json")
SLOTS = 2
RETENTION_H = float(os.environ.get("LOCAL_AGENTS_RUN_RETENTION_H") or 24)  # plain configuration: hours an ended, collected run keeps its work
SLOT_LOCK = os.path.join(os.path.dirname(os.path.realpath(__file__)), ".codex-local-slots.lock")
RECORDS_PY = os.path.join(os.path.dirname(os.path.realpath(__file__)), "records.py")
FILL = "<<FILL"
BENIGN_STDERR = "Reading additional input from stdin..."
BLOCKED_RE = re.compile(r"symlinked writable roots are not supported|UnsupportedOperation\(\\?\"writable root")
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
CHECK_RE = re.compile(r"(?i)(\b\d+\s*/\s*\d+\s+passed|\b\d+\s+(passed|failed|errors?|warnings?|skipped|diagnostics)\b"
                      r"|\bexit(ed)?(\s+code)?\s*[:=]?\s*\**\d+\b)")
FILES_HEAD_RE = re.compile(r"(?i)\bfiles?\b.{0,40}\b(changed|added|modified|created|deleted|removed|touched|new)\b"
                           r"|\b(changed|modified|new|touched|added|created)\b.{0,30}\bfiles?\b\**\s*(\(\d+\))?\s*:"
                           r"|^\W*(\d+[.)]\s*)?\**files\**\s*[:(]")
HEADING_RE = re.compile(r"^(#+\s|\*\*|\d+[.)]\s+\*\*)|^[^|`].{0,100}:\**$")
COMMIT_HEAD_RE = re.compile(r"(?i)\bproposed\b.{0,30}\bcommit|\bcommit messages?\b\W*$|^\W*commit\s*\d+\W*$")
NOTDONE_HEAD_RE = re.compile(r"(?i)could ?n[o']t|not (be )?(done|performed|completed)|\blimits?\b|unable|blocked|boundaries")
NOTDONE_RE = re.compile(r"(?i)\b(could ?n[o']t|unable to|not (be )?(done|performed|completed|implemented|verified)"
                        r"|(was|were) not run|stopped on)\b")
OWNER_RE = re.compile(r"(?i)\b(needs? (an? )?owner|owner decision|for the owner to (decide|rule)|requires? (an? )?owner)\b")
UNMERGED = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
RUN_FILES = {"events.jsonl", "prompt.txt", "task.md", "stderr.log", "last-message.md", "run-meta.json",
             "refs-before.txt", "launch.log", "pg.log", "pg", "tmp", "gh-empty", "node.patch", STRUCTURE_RULES_LOG}


def die(msg: str) -> NoReturn:
    print("error: " + msg, file=sys.stderr)
    sys.exit(2)


def load_registry() -> Dict[str, Cfg]:
    try:
        with open(REGISTRY_PATH, encoding="utf-8") as f:
            entries = json.load(f)
        if not isinstance(entries, dict) or not entries:
            raise ValueError("expected a non-empty object of project entries")
        for key, cfg in entries.items():
            if not TASK_RE.fullmatch(key) or not isinstance(cfg, dict):
                raise ValueError("invalid project entry %r" % key)
            for field in ("home", "launcher", "wt_parent", "gh"):
                if not isinstance(cfg.get(field), str) or not cfg[field]:
                    raise ValueError("%s.%s must be a non-empty string" % (key, field))
            if "repo" not in cfg or (cfg["repo"] is not None and (not isinstance(cfg["repo"], str) or not cfg["repo"])):
                raise ValueError("%s.repo must be a repository path or null" % key)
            for field in ("home", "wt_parent", "repo", "triage_root"):
                if cfg.get(field) is not None and (not isinstance(cfg[field], str) or not os.path.isabs(cfg[field])):
                    raise ValueError("%s.%s must be an absolute path" % (key, field))
            if os.path.basename(cfg["launcher"]) != cfg["launcher"]:
                raise ValueError("%s.launcher must be a file name" % key)
            if not isinstance(cfg.get("artifacts", []), list) or not all(isinstance(v, str) for v in cfg.get("artifacts", [])):
                raise ValueError("%s.artifacts must be an array of strings" % key)
            if not isinstance(cfg.get("pg", False), bool) or not isinstance(cfg.get("mode", ""), str):
                raise ValueError("%s has an invalid pg or mode value" % key)
            if "structure" in cfg:
                structure = cfg["structure"]
                if not isinstance(structure, dict):
                    raise ValueError("%s.structure must be an object" % key)
                globs = structure.get("rule_globs")
                if not isinstance(globs, list) or not globs or not all(
                    isinstance(pattern, str) and PurePosixPath(pattern).parts and not pattern.startswith("/")
                    and ".." not in PurePosixPath(pattern).parts for pattern in globs
                ):
                    raise ValueError("%s.structure.rule_globs must be a non-empty array of repository-relative patterns" % key)
                commands = structure.get("static_checks")
                if not isinstance(commands, list) or not commands or not all(
                    isinstance(command, list) and len(command) > 1 and command[0] == "python"
                    and all(isinstance(arg, str) for arg in command) for command in commands
                ):
                    raise ValueError("%s.structure.static_checks must be a non-empty array of Python command argument arrays" % key)
        return entries
    except (OSError, ValueError) as e:
        die("cannot load registry %s: %s; next: restore a valid registry file" % (REGISTRY_PATH, e))


REPOS = load_registry()


def repo_key(key: str) -> str:
    if key not in REPOS:
        die("unknown repo %r in registry %s; next: use one of %s" % (key, REGISTRY_PATH, ", ".join(sorted(REPOS))))
    return key


def require_stall_watch(launcher: str) -> None:
    """Refuse a launcher that starts Codex without codex-stall-watch.py."""
    try:
        with open(launcher, encoding="utf-8", errors="replace") as f:
            body = f.read()
    except OSError:
        return
    if "codex-stall-watch.py" not in body:
        die("launcher %s does not contain codex-stall-watch.py; every Codex run goes through it with no total time limit "
            "; next: wrap its codex exec like generic-impl.sh" % launcher)


def trunc(s: str, n: int = 160) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def sh(args: List[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None, timeout: int = 120,
       stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, cwd=cwd, env=env, input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        die("command not found: %s; next: install it or fix PATH" % args[0])


def git(path: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return sh(["git", "--no-optional-locks", "-C", path] + list(args), timeout=timeout)


def records_store() -> Tuple[Any, Any]:
    """Load records.py as a module and open the store."""
    spec = importlib.util.spec_from_file_location("records", RECORDS_PY)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod, mod.connect()


def task_rid(repo: str, task: str) -> str:
    return "task-%s-%s" % (repo, task)


def task_paths(repo: str, task: str) -> Tuple[Cfg, str, str]:
    if not TASK_RE.match(task):
        die("task name %r must match %s; next: pick a name like fix-stops-1" % (task, TASK_RE.pattern))
    cfg = REPOS[repo_key(repo)]
    return cfg, os.path.join(cfg["home"], task), os.path.join(cfg["home"], "task-%s.md" % task)


def wt_for(cfg: Cfg, branch: str) -> str:
    return os.path.join(cfg["wt_parent"], branch.replace("/", "-"))


def load_meta(tdir: str) -> Dict[str, str]:
    try:
        with open(os.path.join(tdir, "run-meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def task_config(a: argparse.Namespace, cfg: Cfg, meta: Dict[str, str], kind: str = "fix") -> Cfg:
    supplied = getattr(a, "repo_path", None)
    if cfg["repo"] is not None:
        if supplied:
            die("--repo-path is not allowed for fixed repo %s; next: drop --repo-path" % a.repo)
        return cfg
    path = supplied or meta.get("repo_path") or (cfg.get("triage_root") if kind == "triage" else None)
    if not path:
        die("repo %s needs --repo-path <dir>; next: pass the task's repository" % a.repo)
    path = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(path):
        die("directory %s does not exist; next: pass an existing --repo-path" % path)
    if kind != "triage":
        result = git(path, "rev-parse", "--show-toplevel")
        if result.returncode:
            die("%s is not a git worktree; next: pass the task's repository with --repo-path" % path)
        path = os.path.realpath(result.stdout.strip())
    if supplied and meta.get("repo_path") and path != os.path.realpath(meta["repo_path"]):
        die("--repo-path differs from %s stored for this task; next: use a new task name for another repository" % meta["repo_path"])
    return dict(cfg, repo=path, gh=cfg["gh"].replace("<repo>", os.path.basename(path)), _generic=True)


def active_runs() -> List[Dict[str, str]]:
    """One entry per local run, merged by (repo, task): `codex exec` or its launcher still in setup."""
    homes = {os.path.realpath(c["home"]): r for r, c in REPOS.items()}
    launch_patterns = []
    for repo, cfg in REPOS.items():
        paths = [re.escape(os.path.join(h, cfg["launcher"])) for h in {cfg["home"], os.path.realpath(cfg["home"])}]
        if sum(c["launcher"] == cfg["launcher"] for c in REPOS.values()) == 1:
            paths.append(r"(?:\S*/)?" + re.escape(cfg["launcher"]))
        launch_patterns.append((repo, re.compile(r"^(?:\S*/)?(?:zsh|bash|sh)\s+(?:-\S+\s+)*(?:%s)\s+(\S+)\s+(.*)$"
                                                % "|".join(paths))))
    exec_re = re.compile(r"^(?:\S*node\s+)?\S*codex\s+exec\s+--json\s")
    rank = {"codex": 0, "setup": 1}
    runs: Dict[Tuple[str, str], Dict[str, str]] = {}
    me = str(os.getpid())
    for line in sh(["ps", "-axww", "-o", "pid=,etime=,command="]).stdout.splitlines():
        m = re.match(r"\s*(\d+)\s+(\S+)\s+(.*)$", line)
        if not m or m.group(1) == me:
            continue
        cmd = m.group(3)
        e = {"pid": m.group(1), "etime": m.group(2), "repo": "?", "task": "", "wt": "", "model": "?", "dir": ""}
        if exec_re.match(cmd):
            w = re.search(r" -C (.+?) -m (\S+)", cmd)
            o = re.search(r" -o (.+?)/last-message\.md", cmd)
            if w:
                e.update(wt=w.group(1), model=w.group(2))
            if o:
                e.update(dir=o.group(1), task=os.path.basename(o.group(1)),
                         repo=homes.get(os.path.realpath(os.path.dirname(o.group(1))), "?"))
                if e["repo"] in REPOS and REPOS[e["repo"]]["repo"] is None and load_meta(e["dir"]).get("kind") == "triage":
                    e["wt"] = ""
            e["phase"] = "codex"
        else:
            match = next(((repo, p.match(cmd)) for repo, p in launch_patterns if p.match(cmd)), None)
            if not match:
                continue
            repo, lm = match
            task = lm.group(1)
            if repo not in REPOS or not TASK_RE.match(task):
                continue
            tdir = os.path.join(REPOS[repo]["home"], task)
            meta = load_meta(tdir)
            triage = meta.get("kind") == "triage" and REPOS[repo]["repo"] is None
            parts = lm.group(2).split()
            if len(parts) < (2 if triage else 4):
                continue
            branch = "" if triage else parts[1]
            e.update(phase="setup", model=meta.get("model") or (parts[-2] if triage else parts[2]))
            e.update(repo=repo, task=task, dir=tdir,
                     wt="" if triage else
                     (meta.get("wt") or (wt_for(REPOS[repo], branch) if branch else "")))
        key = (e["repo"], e["task"]) if e["task"] else ("?", "wt:" + (e["wt"] or cmd[:200]))
        cur = runs.get(key)
        if cur is None or rank[e["phase"]] < rank[cur["phase"]]:
            e["wt"] = e["wt"] or (cur or {}).get("wt", "")
            runs[key] = e
        elif not cur["wt"]:
            cur["wt"] = e["wt"]
    return list(runs.values())


def run_label(r: Dict[str, str]) -> str:
    name = r["task"] or os.path.basename(r["wt"]) or "?"
    phase = "" if r["phase"] == "codex" else ", %s: no codex exec yet" % r["phase"]
    return "%s (pid %s, %s, %s%s)" % (name, r["pid"], r["model"], r["etime"], phase)


def runs_in_wt(runs: List[Dict[str, str]], wt: str) -> List[Dict[str, str]]:
    rw = os.path.realpath(wt)
    return [r for r in runs if r["wt"] and os.path.realpath(r["wt"]) == rw]


@contextlib.contextmanager
def slot_lock(wait: int = 120, path: Optional[str] = None) -> Iterator[None]:
    """Serialise start checks across `run` calls until the launcher process exists."""
    fd = os.open(path or SLOT_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        deadline = time.time() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    die("another `codex-local.py run` held %s for %d s; next: ps -axww | grep -E '(codex-local|local-agents-run)\\.py run', "
                        "wait for it, then rerun" % (path or SLOT_LOCK, wait))
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)


PG_PORT_BASE = int(os.environ.get("LOCAL_AGENTS_RUN_PG_PORT_BASE") or 55400)  # plain configuration
PG_PORT_SPAN = int(os.environ.get("LOCAL_AGENTS_RUN_PG_PORT_SPAN") or 400)  # plain configuration


def pg_port(task: str) -> int:
    """Port the webapp launcher derives: 55400 + cksum(task + newline) % 400."""
    r = sh(["cksum"], stdin=task + "\n")
    return 55400 + int(r.stdout.split()[0]) % 400


def port_busy(port: int) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return ""
    except OSError as e:
        return e.strerror or str(e)
    finally:
        s.close()


def heads(repo_path: str) -> Dict[str, str]:
    r = git(repo_path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
    if r.returncode:
        die("git for-each-ref failed in %s: %s; next: check the repo path" % (repo_path, trunc(r.stderr)))
    return dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)


def worktrees(repo_path: str) -> Dict[str, str]:
    """Map worktree path -> branch ref ('' when detached)."""
    r = git(repo_path, "worktree", "list", "--porcelain", "-z")
    res: Dict[str, str] = {}
    cur = ""
    for field in r.stdout.split("\0"):
        if field.startswith("worktree "):
            cur = field[len("worktree "):]
            res[cur] = ""
        elif field.startswith("branch ") and cur:
            res[cur] = field[len("branch "):]
    return res


_LOG_GLOB: Dict[str, Tuple[float, List[str]]] = {}


def home_logs(home: str) -> List[str]:
    """The home directory's *.log files, listed at most once per 10 s so a status pass does not re-glob per run."""
    now = time.time()
    hit = _LOG_GLOB.get(home)
    if hit is None or now - hit[0] > 10:
        hit = _LOG_GLOB[home] = (now, glob.glob(os.path.join(home, "*.log")))
    return hit[1]


def ended_before(line: str, since: float) -> bool:
    """True when the line's end= stamp is older than `since` (an earlier run under the same task name)."""
    m = re.search(r"(?<!\S)end=(\d+)", line)
    return bool(since and m and int(m.group(1)) < since)


def exit_line(cfg: Cfg, task: str, tdir: str, memo: Optional[Dict[str, Tuple[float, str]]] = None, since: float = 0) -> str:
    pat = re.compile(r"local codex %s (?:exit=\d+|launcher-failed rc=-?\d+)[^\n]*" % re.escape(task))
    best = (-1.0, "")
    for p in [os.path.join(tdir, "launch.log")] + home_logs(cfg["home"]):
        try:
            if os.path.getsize(p) > 1 << 20:
                continue
            mtime = os.path.getmtime(p)
            if memo is not None and p in memo and memo[p][0] == mtime:
                text = memo[p][1]
            else:
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                if memo is not None:
                    memo[p] = (mtime, text)
            hits = [h for h in pat.findall(text) if not ended_before(h, since)]
        except OSError:
            continue
        if hits and mtime >= best[0]:
            best = (mtime, hits[-1])
    return best[1]


def started_epoch(meta: Dict[str, Any]) -> int:
    try:
        return calendar.timegm(time.strptime(meta.get("started") or "", "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return 0


def exit_code_of(line: str) -> Optional[int]:
    """Exit status in an exit line; a launcher failure counts as non-zero."""
    m = re.search(r"\bexit=(\d+)", line)
    if m:
        return int(m.group(1))
    m = re.search(r"launcher-failed rc=(-?\d+)", line)
    return (int(m.group(1)) or 1) if m else None


def resolve_wt(args: argparse.Namespace, cfg: Cfg, task: str, tdir: str,
               meta: Dict[str, str], running: List[Dict[str, str]]) -> Tuple[str, str]:
    if getattr(args, "wt", None):
        return os.path.abspath(args.wt), "--wt"
    if meta.get("wt"):
        return meta["wt"], "run-meta.json"
    if getattr(args, "branch", None):
        return wt_for(cfg, args.branch), "--branch"
    for r in running:
        if r["wt"]:
            return r["wt"], "running process"
    m = re.search(r" wt=(.+?) dirty=", exit_line(cfg, task, tdir))
    if m:
        return m.group(1), "launcher log"
    guess = [p for p in worktrees(cfg["repo"]) if task in os.path.basename(p)]
    if len(guess) == 1:
        return guess[0], "guessed from worktree name"
    return "", ""


def runs_for(repo: str, task: str, runs: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    return [r for r in (active_runs() if runs is None else runs) if (r["repo"], r["task"]) == (repo, task)]


def split_artifacts(cfg: Cfg, ents: List[Tuple[str, str, str]]) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """Separate untracked links/files the launcher creates in every worktree from real changes."""
    art = [p for xy, p, _ in ents if xy == "??" and p.rstrip("/") in cfg.get("artifacts", [])]
    return [e for e in ents if not (e[0] == "??" and e[1].rstrip("/") in cfg.get("artifacts", []))], art


def status_entries(wt: str) -> Optional[List[Tuple[str, str, str]]]:
    r = git(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if r.returncode:
        return None
    parts = r.stdout.split("\0")
    out: List[Tuple[str, str, str]] = []
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path, orig = entry[:2], entry[3:], ""
        if xy[0] in "RC" and i < len(parts):
            orig = parts[i]
            i += 1
        out.append((xy, path, orig))
    return out


# ---------------------------------------------------------------- new

TEMPLATE_FIX = """# Task: <<FILL: one-line goal>>

Rulings: <<FILL: record ids, e.g. one id per ruling (Codex reads them with records.py get)>>.

## Inputs
GitHub is not reachable from here; use only these files (written by `local-agents-run.py inputs`):
- `{inputs}/<<FILL: N>>.json`: <<FILL: issue #N, what to read in it>>

## Files you may change
- `<<FILL: path>>`
You may also change any test file, and a source file the fix strictly needs (the direct caller or callee); list each extra file with one line on why. Never change `docs/governance/**`, `docs/adr/**`, migrations or model prompt text; skip and report an item that needs one of them.

## Items
1. **<<FILL: defect>>** at `<<FILL: file:line>>`.
   - Fix: <<FILL: minimal fix, one or two sentences>>.
   - Regression test: `<<FILL: test id>>` asserts <<FILL: the exact value>>.{red}

## Checks
{checks}- Hash pins (sha256 fingerprints, prompt byte hashes, identity pins, generated manifests): do not compute, recompute or edit them, and do not rerun pin tests to read new values. Leave those tests red and list them in the final message under `pins to re-record`; the land step re-records each pin once, after the last code change and the last main merge.

## Output
Extra files, if any, go under `{outdir}/`.
"""

CHECKS_REVIEW_FIRST = (
    "- Do not run pytest or any test suite; check with `mypy --strict` on the changed files and the repository's static checks. "
    "Tests run only after the pushed head's review passes.\n")
CHECKS_TESTS = (
    "- `<<FILL: red proof on the unchanged code, then the added or changed tests by node id; for a held or draft PR also select_related_tests.py --base origin/main --head HEAD --run once at the end; never whole directories>>`\n"
    "- Run only the tests this task adds or changes and the test files named above. Do not sweep every importer of a changed module (no `rg -l ... | xargs pytest` over a core module); the land step runs that selection in parallel on the build nodes.\n"
)


def repo_review_first(repo: str) -> bool:
    """repos.<repo>.review_first of rdispatch.json; an absent or unreadable file counts as off."""
    path = os.environ.get("RDISPATCH_CONFIG") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "rdispatch.json")
    try:
        with open(path, encoding="utf-8") as f:
            return bool((((json.load(f).get("repos") or {}).get(repo)) or {}).get("review_first"))
    except (OSError, ValueError, AttributeError):
        return False


TEMPLATE_TRIAGE = """# Task: <<FILL: what to inventory>> (read-only)

Rulings: <<FILL: record ids, e.g. one id per ruling (Codex reads them with records.py get)>>.

This task only reads. **Do not edit any file in the worktree.** Write only the output files named below.

## Inputs
GitHub is not reachable from here; use only these files (written by `local-agents-run.py inputs`):
- `{inputs}/<<FILL: N>>.json`: <<FILL: what it holds>>
- `{inputs}/inflight-pr-files.txt`: files that open PRs change, as `#<pr> <path>`.

The worktree is at <<FILL: base ref>>. Verify every claim against it; do not trust the item text.

## Files you may change
None in the worktree. Only the two output files below.

## Items
For each open item record:
1. `id`: source link and original issue number.
2. `status`: `present` (file:line evidence), `fixed` (the code that handles it), `obsolete`, or `unclear` (what you could not determine).
3. `recommendation`: `fix` (minimal fix, regression test naming the value it asserts, files, size S/M/L), `skip-trivial` (one-line reason), `needs-owner` (the question), or `blocked-inflight` (the PR).
<<FILL: extra fields or packaging rules, or delete this line>>

## Checks
Read-only commands only: `git grep`, `git log`, <<FILL: others>>.

## Output
Write to `{outdir}/`:
- `<<FILL: name>>.json`: an array of the records above.
- `<<FILL: name>>.md`: counts per status and recommendation, then the lists with reasons.

Final message: the output paths, the counts, and anything you could not determine.
"""


def cmd_new(a: argparse.Namespace) -> None:
    cfg, tdir, tfile = task_paths(a.repo, a.task)
    generic = cfg["repo"] is None
    cfg = task_config(a, cfg, load_meta(tdir), a.kind)
    rid = task_rid(a.repo, a.task)
    rec_mod, con = records_store()
    if rec_mod.get_record(con, rid):
        die("record %s exists; next: records.py task-update %s, or pick a new task name (for a follow-up use <task>-fix1)"
            % (rid, rid))
    if os.path.exists(tfile):
        die("%s exists but is not in the store; next: records.py import-task %s --repo %s --task %s"
            % (tfile, shlex.quote(tfile), a.repo, a.task))
    real_home = os.path.realpath(cfg["home"])
    red = ("\n   - Show the test failing on the unchanged code first (red proof), then passing."
           if a.repo == "mobile" else "")
    rf = repo_review_first(a.repo)
    tpl = TEMPLATE_TRIAGE if a.kind == "triage" else TEMPLATE_FIX
    text = tpl.format(date=datetime.date.today().isoformat(), inputs=os.path.join(real_home, a.task + "-inputs"),
                      outdir=os.path.join(real_home, a.task), red="" if rf else red,
                      checks=CHECKS_REVIEW_FIRST if rf else CHECKS_TESTS)
    rec_mod.task_put(con, rid, text, rec_mod.default_actor(), "local-agents-run new", path=tfile, repo=a.repo, task=a.task)
    if generic:
        os.makedirs(tdir, exist_ok=True)
        with open(os.path.join(tdir, "run-meta.json"), "w", encoding="utf-8") as f:
            json.dump({"repo_path": cfg["repo"], "kind": a.kind}, f, ensure_ascii=False, indent=1)
    print("wrote %s from record %s (%s, %d placeholders)" % (tfile, rid, a.kind, text.count(FILL)))
    print("next: fill every %s…>> placeholder with records.py task-update %s --replace OLD NEW, or --body-file F; "
          "`run` refuses while any remains" % (FILL, rid))


# ---------------------------------------------------------------- inputs

def cmd_inputs(a: argparse.Namespace) -> None:
    cfg, tdir, _ = task_paths(a.repo, a.task)
    cfg = task_config(a, cfg, load_meta(tdir))
    if not a.issue and not a.pr_files:
        die("nothing to fetch; next: pass --issue N and/or --pr-files N")
    out = os.path.join(os.path.realpath(cfg["home"]), a.task + "-inputs")
    os.makedirs(out, exist_ok=True)
    for n in a.issue or []:
        r = sh(["gh", "issue", "view", str(n), "--repo", cfg["gh"], "--json",
                "number,title,state,url,body,comments"])
        if r.returncode:
            die("gh issue view %s failed: %s; next: check the number and `gh auth status`" % (n, trunc(r.stderr)))
        p = os.path.join(out, "%s.json" % n)
        with open(p, "w", encoding="utf-8") as f:
            f.write(r.stdout)
        ncom = len(json.loads(r.stdout).get("comments") or [])
        print("%s  %d bytes, %d comments" % (p, os.path.getsize(p), ncom))
    if a.pr_files:
        lines = []
        for n in a.pr_files:
            r = sh(["gh", "pr", "diff", str(n), "--repo", cfg["gh"], "--name-only"])
            if r.returncode:
                die("gh pr diff %s failed: %s; next: check the PR number and `gh auth status`" % (n, trunc(r.stderr)))
            lines += ["#%s %s" % (n, x) for x in r.stdout.splitlines() if x.strip()]
        p = os.path.join(out, "inflight-pr-files.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print("%s  %d bytes, %d paths from %d PRs" % (p, os.path.getsize(p), len(lines), len(a.pr_files)))


# ---------------------------------------------------------------- run

def module_docstring(source: str) -> Optional[str]:
    """Module docstring read with tokenize, which accepts syntax newer than this interpreter."""
    skip = {tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in skip:
                continue
            if tok.type != tokenize.STRING:
                return None
            return inspect.cleandoc(ast.literal_eval(tok.string))
    except (tokenize.TokenError, SyntaxError, ValueError):
        return None
    return None


def load_static_checks(cfg: Cfg) -> List[List[str]]:
    return cfg.get("structure", {}).get("static_checks", [])


def cmd_static_checks(a: argparse.Namespace) -> None:
    commands = load_static_checks(REPOS[a.repo])
    if not a.run:
        for command in commands:
            print(shlex.join(command))
        return
    wt = os.path.abspath(a.wt)
    if not os.path.isdir(wt):
        die("worktree directory does not exist: %s" % wt)
    venv_python = os.path.join(wt, ".venv/bin/python")
    python = venv_python if os.path.isfile(venv_python) else "python3"
    failed = False
    total_start = time.monotonic()
    for command in commands:
        start = time.monotonic()
        result = subprocess.run([python, *command[1:]], cwd=wt)
        print("exit=%d wall=%.2fs  %s" % (result.returncode, time.monotonic() - start, shlex.join(command)), flush=True)
        failed |= result.returncode != 0
    print("total wall=%.2fs" % (time.monotonic() - total_start))
    if failed:
        sys.exit(1)


def resolve_run_base(repo: str, base: str) -> str:
    result = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", base + "^{commit}")
    if result.returncode:
        die("base %s does not resolve in %s; next: git -C %s fetch origin, or pass a sha" % (base, repo, shlex.quote(repo)))
    return result.stdout.strip()


def resolve_start_sha(repo: str, base: str, branch: str) -> Tuple[str, str]:
    """The commit a run starts from and the requested base: an existing local branch starts at its head, which must descend from the base."""
    requested = resolve_run_base(repo, base)
    head = git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch + "^{commit}")
    if head.returncode:
        return requested, requested
    tip = head.stdout.strip()
    if git(repo, "merge-base", "--is-ancestor", requested, tip).returncode:
        die("--base %s is not an ancestor of branch %s (%s); next: pass a base the branch contains, or a new --branch"
            % (base, branch, tip[:10]))
    return tip, requested


WAVE_TOOL = os.environ.get("WAVE_TOOL") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "wave.py")


def wave_module() -> Any:
    spec = importlib.util.spec_from_file_location("wave_tool", WAVE_TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def open_wave_of(mod: Any, repo_key: str, branch: str) -> str:
    """The id of an open wave of this repo that already lists the branch, else an empty string; unreadable wave state counts as none."""
    try:
        return next((w["id"] for w in mod.all_waves() if w.get("state") == "open" and w.get("repo") == repo_key
                     and any(m.get("branch") == branch for m in w["members"])), "")
    except (OSError, ValueError):
        return ""


def wave_check(a: argparse.Namespace, cfg: Cfg) -> None:
    """--wave: the wave is open and belongs to this repo key; a new branch starts from its base, a member branch is a fix round."""
    a.fix_round = ""
    if not getattr(a, "wave", None):
        if a.base and a.branch:
            try:
                a.fix_round = open_wave_of(wave_module(), a.repo, a.branch)
            except Exception:  # noqa: BLE001 - no readable wave state: the run is not a fix round
                pass
        return
    if not a.base or not a.branch:
        die("--wave needs --base and --branch; next: add them, or drop --wave")
    mod = wave_module()
    try:
        w = mod.load(a.wave)
    except mod.Refuse as e:
        die("%s; next: wave.py status" % e)
    if w.get("repo") != a.repo:
        die("wave %s belongs to repo %s, not %s; next: --repo %s, or run without --wave" % (a.wave, w.get("repo"), a.repo, w.get("repo")))
    if w.get("state") != "open":
        die("wave %s is %s; next: run without --wave, or open a new wave" % (a.wave, w.get("state")))
    if any(m.get("branch") == a.branch for m in w["members"]):
        a.fix_round = a.wave
        return
    sha = resolve_run_base(cfg["repo"], a.base)
    if sha != w["base"]:
        die("--base %s is %s, not the base %s of wave %s; next: --base %s" % (a.base, sha[:10], w["base"][:10], a.wave, w["base"]))
    a.wave_base = sha


def wave_join(a: argparse.Namespace, tdir: str, meta: Dict[str, Any]) -> None:
    """Record the started run as a wave member, or as a fix round of its wave; a failure leaves the run going and names the manual step."""
    if getattr(a, "fix_round", ""):
        meta["fix_round_of"] = a.fix_round
        save_meta(tdir, meta)
        try:  # the member's task follows the live run, so wave close waits for the fix round
            wv = wave_module()
            with wv.locked():
                w = wv.load(a.fix_round)
                for m in w["members"]:
                    if m.get("branch") == a.branch:
                        m["task"] = a.task
                wv.save(w)
        except Exception as e:  # noqa: BLE001 - the run already started; say how to record it
            print("warn: wave %s member task not updated (%s); next: edit the member of %s to task %s"
                  % (a.fix_round, e, a.branch, a.task))
        return
    if not getattr(a, "wave", None):
        return
    try:
        wave_module().add_member(a.wave, a.branch, a.task, meta.get("owner") or meta.get("claude_session") or "",
                                 [a.item] if getattr(a, "item", None) else [], None, "", getattr(a, "wave_base", ""))
        meta["wave"] = a.wave
        fresh = load_meta(tdir) or meta
        fresh["wave"] = a.wave
        save_meta(tdir, fresh)
        print("wave %s: %s recorded as a member" % (a.wave, a.branch))
    except Exception as e:  # noqa: BLE001 - the run already started; say how to record it
        print("warn: wave %s membership not recorded (%s); next: wave.py add %s --branch %s --task %s"
              % (a.wave, e, a.wave, shlex.quote(a.branch), a.task))


def assemble_run_prompt(cfg: Cfg, base: Optional[str], tdir: str, run_dir: str, preamble: Optional[str] = None,
                        *, dry_run: bool = False) -> Optional[Tuple[str, str]]:
    if not base or "structure" not in cfg:
        return None
    repo = cfg["repo"]
    if preamble is None:
        base = resolve_run_base(repo, base)
        preamble_path = os.environ.get("PREAMBLE") or os.path.join(cfg["home"], "preamble.txt")
        try:
            with open(preamble_path, encoding="utf-8") as f:
                preamble = f.read()
        except OSError as e:
            die("cannot read local preamble %s: %s" % (preamble_path, e))
    commands = load_static_checks(cfg)
    check_paths = dict.fromkeys(arg for command in commands for arg in command[1:] if arg.endswith(".py"))
    tree = git(repo, "ls-tree", "-r", "-z", "--full-tree", "--name-only", base)
    if tree.returncode:
        die("cannot list structure checks at %s: %s" % (base, tree.stderr.strip()))
    paths = tree.stdout.split("\0")[:-1]
    patterns = ["/" + pattern for pattern in cfg["structure"]["rule_globs"]]
    rules = []
    for path in paths:
        rule = PurePosixPath("/" + path)
        if not any(rule.match(pattern) for pattern in patterns):
            continue
        source = git(repo, "show", "%s:%s" % (base, path))
        if source.returncode:
            die("cannot read structure check at %s:%s: %s" % (base, path, source.stderr.strip()))
        doc = module_docstring(source.stdout)
        rules.append("- %s: %s\n" % (path, trunc(doc, 300) if doc is not None else "(no docstring)"))
    if not dry_run:
        os.makedirs(tdir, exist_ok=True)
        with open(os.path.join(tdir, STRUCTURE_RULES_LOG), "w", encoding="utf-8") as f:
            f.writelines(rules)
    section = [
        "## Structure rules and static gate",
        "Read `%s` before editing." % os.path.join(run_dir, STRUCTURE_RULES_LOG),
        "Run every command below from the repository root before your final message. Fix failures caused by your changes "
        "and report each command and its counts. Report failures that also occur on the base tree as pre-existing and leave them unchanged.",
        "",
        *["- `%s`" % shlex.join(command) for command in commands],
    ]
    present = set(paths)
    missing = [path for path in check_paths if PurePosixPath(path).as_posix() not in present]
    if missing:
        section += ["", "Missing on the base tree:", *["- `%s`" % path for path in missing]]
    return base, preamble.rstrip("\n") + "\n\n" + "\n".join(section) + "\n"


def worktree_checks(a: argparse.Namespace, cfg: Cfg, runs: List[Dict[str, str]], warns: List[str]) -> str:
    wt = os.path.abspath(a.wt) if a.wt else wt_for(cfg, a.branch)
    if cfg.get("_generic") and not a.wt:
        wt = next((p for p, branch in worktrees(cfg["repo"]).items() if branch == "refs/heads/" + a.branch), wt)
    busy = runs_in_wt(runs, wt)
    if busy:
        die("a run is active in %s: %s; next: wait for its exit line, then report and commit it before reusing the worktree"
            % (wt, run_label(busy[0])))
    if os.path.isdir(wt):
        if cfg.get("_generic"):
            common = git(cfg["repo"], "rev-parse", "--git-common-dir")
            wt_common = git(wt, "rev-parse", "--git-common-dir")
            if common.returncode or wt_common.returncode or os.path.realpath(os.path.join(cfg["repo"], common.stdout.strip())) != os.path.realpath(os.path.join(wt, wt_common.stdout.strip())):
                die("worktree %s belongs to another repository; next: choose another --branch or --wt" % wt)
        cur = git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != a.branch:
            warns.append("worktree %s is on %s, not %s; the launcher reuses it as is" % (wt, cur, a.branch))
        ents = status_entries(wt)
        dirty = split_artifacts(cfg, ents)[0] if ents else []
        if dirty:
            warns.append("worktree %s already has %d uncommitted paths (e.g. %s); `commit` would include them; next: "
                         "commit them first, or pass --exclude for each at commit time"
                         % (wt, len(dirty), trunc(", ".join(p for _, p, _ in dirty[:3]), 80)))
    else:
        if not cfg.get("_generic") and git(cfg["repo"], "rev-parse", "--verify", "--quiet", "refs/heads/" + a.branch).returncode == 0:
            other = [p for p, b in worktrees(cfg["repo"]).items() if b == "refs/heads/" + a.branch]
            die("branch %s exists but %s does not; next: pick a new --branch%s"
                % (a.branch, wt, ", or pass --wt %s" % shlex.quote(other[0]) if other else ""))
        if git(cfg["repo"], "rev-parse", "--verify", "--quiet", a.base + "^{commit}").returncode:
            die("base %s does not resolve in %s; next: git -C %s fetch origin, or pass a sha"
                % (a.base, cfg["repo"], shlex.quote(cfg["repo"])))
    return wt


def port_check(a: argparse.Namespace, cfg: Cfg, tdir: str, wt: str) -> str:
    if not cfg.get("pg"):
        return ""
    port = pg_port(a.task)
    why = port_busy(port)
    if not why:
        return "pg port %d free" % port
    if os.path.exists(os.path.join(tdir, "pg", "postmaster.pid")):
        nxt = "pg_ctl -D %s -m fast stop (this task's earlier server), then rerun" % shlex.quote(os.path.join(tdir, "pg"))
    else:
        nxt = ("the port follows the task name: copy task-%s.md to a new name and run that with --wt %s; "
               "lsof -nP -iTCP:%d -sTCP:LISTEN may show the holder; never kill an unknown one" % (a.task, shlex.quote(wt), port))
    die("PostgreSQL port %d for task %s is not bindable (%s); next: %s" % (port, a.task, why, nxt))
    return ""


def note_dispatch(task: str) -> None:
    """Tell the dispatch Stop guard a run is starting; a missing guard never stops the run."""
    path = os.path.expanduser("~/.claude/hooks/dispatch-stop-guard.py")
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        spec = importlib.util.spec_from_file_location("dispatch_stop_guard", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.note_dispatch("", via="local-agents-run " + task)
    except Exception:
        pass


def ruling_check(rulings: List[str]) -> str:
    """Run the command of ruling-check.json, if there is one, on the ruling ids of a dispatch; returns why the launch is refused, or "".

    Exit 3 refuses. A check that cannot run or fails in another way is reported and stops no dispatch."""
    path = os.environ.get("RULING_CHECK_CONFIG") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "ruling-check.json")
    if not rulings or not (os.environ.get("RULING_CHECK_CONFIG") or os.path.exists(path)):
        return ""
    ids = list(dict.fromkeys(i for i in rulings if isinstance(i, str) and re.match(r"rul-[^/\\\0]+\Z", i)))
    other = [i for i in rulings if i not in ids]
    if other:
        print("ruling check: not a ruling id, left out: %s" % ", ".join(map(repr, other)), file=sys.stderr)
    if not ids:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            conf = json.load(f)
        if not isinstance(conf["cmd"], list) or not conf["cmd"]:
            raise ValueError("cmd in %s names no program" % path)
        code = subprocess.run([os.path.expanduser(x) for x in conf["cmd"]] + ids, stdout=2, timeout=conf["timeout_s"] * len(ids) + 60).returncode
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        print("ruling check failed, dispatch goes on: %s" % e, file=sys.stderr)
        return ""
    if code == 3:
        return "answer the findings of the ruling check, then run the same command again"
    if code:
        print("ruling check failed, dispatch goes on: exit %d" % code, file=sys.stderr)
    return ""


def cmd_run(a: argparse.Namespace) -> None:
    cfg, tdir, tfile = task_paths(a.repo, a.task)
    quota_gate(a)
    if not getattr(a, "dry_run", False):
        note_dispatch(a.task)
    previous = load_meta(tdir)
    kind = getattr(a, "kind", None) or previous.get("kind", "fix")
    triage = cfg["repo"] is None and kind == "triage"
    cfg = task_config(a, cfg, previous, kind)
    if not triage and (not a.base or not a.branch):
        die("run needs --base and --branch for a worktree; next: supply both flags")
    if triage and (a.base or a.branch or a.wt):
        die("triage uses no branch or worktree; next: drop --base, --branch and --wt")
    wave_check(a, cfg)
    rid = task_rid(a.repo, a.task)
    rec_mod, con = records_store()
    rec = rec_mod.get_record(con, rid)
    if rec is None:
        if os.path.isfile(tfile):
            die("%s is not in the records store; next: records.py import-task %s --repo %s --task %s"
                % (tfile, shlex.quote(tfile), a.repo, a.task))
        die("record %s missing; next: local-agents-run.py new %s --repo %s, then fill it" % (rid, a.task, a.repo))
    if os.path.realpath(str(rec_mod.task_path(rec))) != os.path.realpath(tfile):
        die("record %s renders to %s, not %s; next: pick the task name that matches the record" % (rid, rec_mod.task_path(rec), tfile))
    text = rec["data"]["body"]
    if FILL in text:
        die("%s still has %d %s…>> placeholders; next: records.py task-update %s --replace OLD NEW"
            % (rid, text.count(FILL), FILL, rid))
    if not getattr(a, "quotes_checked", False) and ("「" in text or "」" in text):  # rdispatch checks only its own text: context slices may quote UI labels
        die("%s quotes text in 「」: rulings, copy and acceptance belong in the records store; "
            "cite their record ids instead (records.py add|update), then run again" % rid)
    if not getattr(a, "dry_run", False) and not getattr(a, "quotes_checked", False):  # rdispatch has checked its own rulings
        line = re.search(r"^Rulings:(.*)$", text, re.M)
        why = ruling_check(re.findall(r"\brul-[\w.-]*\w", line[1], re.ASCII) if line else [])
        if why:
            die(why)
    try:
        with open(tfile, encoding="utf-8") as f:
            disk: Optional[str] = f.read()
    except FileNotFoundError:
        disk = None
    if disk is not None and disk != text:
        die("%s differs from record %s (edited by hand?); next: records.py task-update %s --body-file %s to keep the "
            "edit, or delete the file to restore the stored text" % (tfile, rid, rid, shlex.quote(tfile)))
    warns = []
    if os.path.expanduser("~/briefs") in text:
        warns.append("task file names ~/briefs (a symlink); Codex can write only under %s"
                     % os.path.realpath(os.path.expanduser("~/briefs")))
    if getattr(a, "engine", "codex") == "pi":
        if not a.host or not host_cfg(a.host).get("pi"):
            die("--engine pi needs --host naming a node whose hosts entry has a pi field; next: add it in %s" % HOSTS_PATH)
    else:
        models = load_models()
        if a.model not in models:
            die("model %s not in %s; next: use one of %s" % (a.model, MODELS_CACHE, ", ".join(m for m in models if m)))
        if models[a.model] and a.effort not in models[a.model]:
            die("effort %s not supported by %s; next: use one of %s" % (a.effort, a.model, ", ".join(models[a.model])))
    mode = ""
    if a.web or a.android:
        mode = "web" if a.web else "android"
        if mode != cfg.get("mode"):
            die("--%s applies only to the %s repo; next: drop the flag" % (mode, "webapp" if mode == "web" else "mobile"))
    if os.path.exists(os.path.join(tdir, "events.jsonl")):
        stamp = datetime.datetime.now().strftime("%H%M%S")
        die("%s already holds a run; next: mv %s %s, or use a new task name such as %s-fix1"
            % (tdir, shlex.quote(tdir), shlex.quote(tdir + ".prev-" + stamp), a.task))
    if not getattr(a, "host", None) and (getattr(a, "verify_file", None) or getattr(a, "seed_patch", None)):
        die("--verify-file and --seed-patch need --host; next: pick a build node")
    if getattr(a, "host", None):
        local = node_unreadable_paths(cfg, a.task, text) if a.repo == "webapp" else []
        if local:
            die("%s names local path(s) build node %s cannot read: %s; next: copy what the run reads into %s, name outputs under %s, "
                "or run without --host" % (rid, a.host, ", ".join(local[:5]), os.path.join(os.path.realpath(cfg["home"]), a.task + "-inputs"),
                                           os.path.join(os.path.realpath(cfg["home"]), a.task)))
        return cmd_run_host(a, cfg, tdir, rec_mod, rec, con, text, disk, tfile, rid, warns, kind, triage)
    lock = contextlib.nullcontext() if a.dry_run else slot_lock()
    with lock:
        runs = active_runs()
        mine = runs_for(a.repo, a.task, runs)
        if mine:
            die("task %s is already running: %s; next: wait for its exit line" % (a.task, run_label(mine[0])))
        if len(runs) >= SLOTS and not a.force:
            die("%d local Codex runs active (limit %d): %s; next: wait for one to finish, or pass --force"
                % (len(runs), SLOTS, "; ".join(run_label(r) for r in runs)))
        wt = "" if triage else worktree_checks(a, cfg, runs, warns)
        port = "" if triage else port_check(a, cfg, tdir, wt)
        require_stall_watch(os.path.join(cfg["home"], cfg["launcher"]))
        run_dir = os.path.realpath(tdir)
        base, preamble = assemble_run_prompt(cfg, a.base, tdir, run_dir, dry_run=a.dry_run) or (a.base or "", None)
        cmd = [os.path.join(cfg["home"], cfg["launcher"]), a.task, base, a.branch or "", a.model, a.effort] + ([mode] if mode else [])
        env_add = {}
        if cfg.get("_generic"):
            env_add.update(REPO_PATH=cfg["repo"], WT_PARENT=cfg["wt_parent"], RUN_KIND=kind)
        if a.stall_sec:
            env_add["STALLSEC"] = str(a.stall_sec)
        if a.wt:
            env_add["WT_OVERRIDE"] = wt
        if preamble is not None:
            env_add["PREAMBLE"] = os.path.join(run_dir, "tmp", "preamble.txt")
        snap = os.path.join(tdir, "refs-before.txt")
        log = os.path.join(tdir, "launch.log")
        shown = " ".join(["%s=%s" % (k, shlex.quote(v)) for k, v in env_add.items()] + [shlex.quote(c) for c in cmd])
        for w in warns:
            print("warn: " + w)
        if a.dry_run:
            print("dry-run: task %s -> %s (%s)" % (rid, tfile, "matches the store" if disk == text else "would be rendered"))
            print("dry-run: would run: " + shown)
            if not triage:
                print("dry-run: refs snapshot %s (%d local heads; not written)" % (snap, len(heads(cfg["repo"]))))
            print("dry-run: meta %s/run-meta.json, log %s; slots %d/%d%s" % (tdir, log, len(runs), SLOTS,
                                                                           "; " + port if port else ""))
            return
        rec_mod.render_task(rec)
        con.close()
        os.makedirs(tdir, exist_ok=True)
        if preamble is not None:
            os.makedirs(os.path.dirname(env_add["PREAMBLE"]), exist_ok=True)
            with open(env_add["PREAMBLE"], "w", encoding="utf-8") as f:
                f.write(preamble)
        if not triage:
            hs = heads(cfg["repo"])
            with open(snap, "w", encoding="utf-8") as f:
                f.write("".join("%s %s\n" % (k, v) for k, v in sorted(hs.items())))
        meta = {"task": a.task, "repo": a.repo, "base": a.base or "", "branch": a.branch or "", "wt": wt, "model": a.model,
                "engine": getattr(a, "engine", "codex"), "effort": a.effort, "mode": mode, "stall_sec": a.stall_sec or 1800, "cmd": shown,
                "claude_session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "owner": run_owner(a),
                "started": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        meta.update(dispatch_meta(a))
        if cfg.get("_generic"):
            meta.update(repo_path=cfg["repo"], kind=kind)
        with open(os.path.join(tdir, "run-meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        print("start %s: %s %s on %s, slot %d/%d, log %s" % (a.task, a.model, a.effort, a.branch, len(runs) + 1, SLOTS, log))
        sys.stdout.flush()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=launch_env(env_add, meta))
        except OSError as e:
            die("cannot start %s (%s); next: check that the launcher exists and is executable" % (cmd[0], e))
        report_run("start", meta, state="running", pid=proc.pid)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda s, _f: proc.send_signal(s))
        wave_join(a, tdir, meta)
    saw_exit = False
    with open(log, "a", encoding="utf-8") as lf:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace")
            saw_exit = saw_exit or ("local codex %s exit=" % a.task) in line
            lf.write(line)
            lf.flush()
            sys.stdout.write(line)
            sys.stdout.flush()
        rc = proc.wait()
        if not saw_exit:
            msg = "local codex %s launcher-failed rc=%d before the exit line\n" % (a.task, rc)
            lf.write(msg)
            sys.stdout.write(msg)
    report_run("end", meta, state="done" if rc == 0 else "failed", pid=proc.pid)
    print("next: local-agents-run.py report %s --repo %s" % (a.task, a.repo))
    sys.exit(rc)


def load_models() -> Dict[str, List[str]]:
    try:
        with open(MODELS_CACHE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        die("cannot read %s (%s); next: start `codex` once to refresh the model cache" % (MODELS_CACHE, e))
    return {m.get("slug"): [lv.get("effort") for lv in m.get("supported_reasoning_levels") or []]
            for m in d.get("models", [])}


# ---------------------------------------------------------------- report

def stderr_scan(tdir: str) -> Optional[Tuple[str, str, int, int]]:
    """(blocked line, first ERROR line, ERROR count, other count) of stderr.log; None without the file."""
    p = os.path.join(tdir, "stderr.log")
    if not os.path.exists(p):
        return None
    blocked, first_err, errs, other = "", "", 0, 0
    with open(p, encoding="utf-8", errors="replace") as f:
        for raw in f:
            s = raw.strip()
            if not s or s == BENIGN_STDERR:
                continue
            if not blocked and BLOCKED_RE.search(s):
                blocked = s
            if " ERROR " in s or s.startswith("ERROR"):
                errs += 1
                first_err = first_err or s
            else:
                other += 1
    lm = os.path.join(tdir, "last-message.md")
    if not blocked and os.path.exists(lm):
        with open(lm, encoding="utf-8", errors="replace") as f:
            head = f.read(600).lstrip()
        if head.startswith("Blocked before"):
            blocked = head.splitlines()[0]
    return blocked, first_err, errs, other


def blocked_reason(tdir: str) -> str:
    scan = stderr_scan(tdir)
    return scan[0] if scan else ""


def filtered_run(tdir: str) -> bool:
    """True when stderr or an error event carries the content-filter notice; prompt and tool output are ignored."""
    needle = "flagged for possible cybersecurity"
    try:
        with open(os.path.join(tdir, "stderr.log"), encoding="utf-8", errors="replace") as f:
            if any(needle in line.lower() for line in f):
                return True
    except OSError:
        pass
    try:
        with open(os.path.join(tdir, "events.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if needle not in line.lower():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and (ev.get("type") in ("error", "turn.failed")
                                             or (ev.get("item") or {}).get("type") == "error"):
                    return True
    except OSError:
        pass
    return False


def stderr_lines(tdir: str) -> List[str]:
    scan = stderr_scan(tdir)
    if scan is None:
        return ["stderr: none"]
    blocked, first_err, errs, other = scan
    out = []
    if blocked:
        m = re.search(r"writable root (.+?) contains symlink", blocked)
        out.append("!!! BLOCKED: " + ("symlinked writable root " + m.group(1) if m else trunc(blocked, 220)))
        out.append("    next: exit=0 does not mean success here; fix the cause, move the task dir aside, rerun")
    if errs and (errs > 1 or first_err != blocked):
        out.append("stderr: %d ERROR lines, %d other; first: %s" % (errs, other, trunc(first_err, 150)))
    elif other:
        out.append("stderr: %d non-error lines" % other)
    elif not blocked:
        out.append("stderr: benign")
    return out


def events_line(tdir: str) -> List[str]:
    p = os.path.join(tdir, "events.jsonl")
    if not os.path.exists(p):
        return ["events: none"]
    usage: Dict[str, int] = {}
    turns = cmds = nonzero = 0
    errors: List[str] = []
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"turn.completed"' in line:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                turns += 1
                for k, v in (e.get("usage") or {}).items():
                    if isinstance(v, int):
                        usage[k] = usage.get(k, 0) + v
            elif '"item.completed"' in line and '"command_execution"' in line:
                try:
                    it = json.loads(line).get("item") or {}
                except ValueError:
                    continue
                if it.get("type") == "command_execution":
                    cmds += 1
                    nonzero += it.get("exit_code") not in (0, None)
            elif line.startswith('{"type":"turn.failed"') or line.startswith('{"type":"error"'):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                err = e.get("error")
                errors.append(str(err.get("message") if isinstance(err, dict) else e.get("message") or err))
    if turns:
        tok = "tokens: in {:,} (cached {:,}) out {:,} (reasoning {:,})".format(
            usage.get("input_tokens", 0), usage.get("cached_input_tokens", 0),
            usage.get("output_tokens", 0), usage.get("reasoning_output_tokens", 0))
    else:
        tok = "tokens: none yet (no turn.completed)"
    out = ["%s | turns %d | commands %d (nonzero exit %d)" % (tok, turns, cmds, nonzero)]
    if errors:
        out.append("!!! codex errors: %d; last: %s" % (len(errors), trunc(errors[-1], 150)))
    return out


def fence_mask(lines: List[str]) -> List[bool]:
    """True for fence lines and lines inside ``` fences."""
    mask, inside = [], False
    for ln in lines:
        fence = ln.strip().startswith("```")
        mask.append(inside or fence)
        inside = inside != fence
    return mask


def is_heading(t: str) -> bool:
    return bool(re.match(r"#+\s|\d+[.)]\s+\*\*", t)) or (t.startswith("**") and len(t) < 120) or (
        len(t) < 100 and t.endswith((":", ":**")) and not t.startswith(("-", "* ", "|", "`")))


def commit_subjects(lines: List[str]) -> List[str]:
    """Subjects of the proposed commits: first line of each fence (or line) after a 'proposed commit' heading."""
    subs: List[str] = []
    state = ""
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        i += 1
        if not s:
            continue
        if s.startswith("```"):
            j = i
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            body = [x.strip() for x in lines[i:j] if x.strip()]
            if state and body:
                subs.append(body[0])
                state = "fence"
            else:
                state = ""
            i = j + 1
            continue
        if not s.startswith("|") and COMMIT_HEAD_RE.search(s):
            m = re.search(r"(?i)commit\b[^:]{0,40}:\**\s*(\S.*)$", s)
            if m:
                subs.append(m.group(1).strip("`* "))
            state = "inline" if m else "head"
            continue
        if state == "head" and not is_heading(s):
            subs.append(s.strip("`* "))
        state = ""
    return subs


def notdone_lines(lines: List[str], mask: List[bool]) -> List[str]:
    """Item 5 of the final message (what Codex could not do), from its heading or, failing that, matching late lines."""
    heads = [i for i, ln in enumerate(lines) if not mask[i] and is_heading(ln.strip())
             and NOTDONE_HEAD_RE.search(ln) and not COMMIT_HEAD_RE.search(ln)]
    got: List[str] = []
    if heads:
        h = heads[-1]
        m = re.search(r":\**\s*(\S.*)$", lines[h].strip())
        if m:
            got.append(m.group(1))
        for j in range(h + 1, len(lines)):
            t = lines[j].strip()
            if mask[j] or not t:
                continue
            if is_heading(t):
                break
            got.append(t)
    else:
        start = len(lines) * 3 // 5
        got = [ln.strip() for i, ln in enumerate(lines) if i >= start and not mask[i]
               and not ln.lstrip().startswith("|") and NOTDONE_RE.search(ln)]
    return got


def path_tokens(s: str) -> List[str]:
    """Backticked or linked paths; spaces only in absolute paths (the volume name has one)."""
    toks = re.findall(r"`([^`]+)`", s) + re.findall(r"\]\(<([^>]+)>\)|\]\(([^)\s]+)\)", s)
    flat = [t if isinstance(t, str) else (t[0] or t[1]) for t in toks]
    return [t for t in flat if ("/" in t or "." in t) and (t.startswith("/") or not re.search(r"\s", t))]


def message_lines(tdir: str, changed: Optional[List[str]], wt: str) -> List[str]:
    p = os.path.join(tdir, "last-message.md")
    if not os.path.exists(p):
        return ["last-message: none yet"]
    with open(p, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    mask = fence_mask(lines)
    out = ["last-message: %d lines -> %s" % (len(lines), p)]
    claimed: List[str] = []
    in_files = False
    for ln, fenced in zip(lines, mask):
        s = ln.strip()
        if not fenced and FILES_HEAD_RE.search(s) and not s.startswith("|"):
            in_files = True
            claimed += path_tokens(s)
            continue
        if not in_files:
            continue
        if fenced:
            first = s.split()[0] if s and not s.startswith("```") else ""
            claimed += [first] if "/" in first or "." in first else []
        elif re.match(r"^([-*+]|\d+[.)]|\|)\s", s) or not s:
            claimed += path_tokens(s)
        else:
            in_files = False
    prefixes = tuple({wt.rstrip("/") + "/", os.path.realpath(wt) + "/"}) if wt else ()
    norm = []
    for c in claimed:
        c = c.split(":")[0]
        for pre in prefixes:
            if c.startswith(pre):
                c = c[len(pre):]
        norm.append(c[2:] if c.startswith("./") else c)
    claimed = list(dict.fromkeys(norm))
    if claimed:
        line = "  files claimed: %d" % len(claimed)
        if changed is not None:
            cs = set(changed)
            missing = [c for c in claimed if c not in cs and not any(x.startswith(c.rstrip("/") + "/") for x in cs)]
            extra = [c for c in changed if c not in set(claimed)]
            line += "; not in git status: %d%s; changed but unclaimed: %d%s" % (
                len(missing), " (%s)" % trunc(", ".join(missing[:4]), 70) if missing else "",
                len(extra), " (%s)" % trunc(", ".join(extra[:4]), 70) if extra else "")
        out.append(line)
    else:
        out.append("  files claimed: no files list found")
    checks = [ln for ln in lines if CHECK_RE.search(ln)]
    for ln in checks[:6]:
        out.append("  check: " + trunc(ln.replace("**", "").strip("| "), 150))
    if len(checks) > 6:
        out.append("  (+%d more check lines in last-message.md)" % (len(checks) - 6))
    subs = commit_subjects(lines)
    out.append("  commits proposed: %d%s" % (len(subs), "" if subs else " (none found; Codex may have stopped early)"))
    for s in subs[:3]:
        out.append("    " + trunc(s, 120))
    if len(subs) > 3:
        out.append("    (+%d more)" % (len(subs) - 3))
    nd = notdone_lines(lines, mask)
    if nd:
        out.append("  not done (%d lines): %s" % (len(nd), trunc(nd[0], 150)))
        out += ["    " + trunc(x, 150) for x in nd[1:4]]
    else:
        out.append("  not done: no section found; item 5 of last-message.md is the source")
    owner = [ln.strip() for ln, fenced in zip(lines, mask) if not fenced and OWNER_RE.search(ln)]
    if owner:
        out.append("!!! User decision mentioned (%d lines): %s" % (len(owner), trunc(owner[0], 150)))
    return out


def refs_lines(cfg: Cfg, tdir: str, meta: Dict[str, str]) -> List[str]:
    p = os.path.join(tdir, "refs-before.txt")
    if not os.path.exists(p):
        return ["refs: no refs-before.txt (not started by this tool); compare local branch heads by hand"]
    with open(p, encoding="utf-8") as f:
        before = dict(x.split(" ", 1) for x in f.read().splitlines() if " " in x)
    now = heads(cfg["repo"])
    task_ref = "refs/heads/" + meta.get("branch", "")
    changes = []
    for ref in sorted(set(before) | set(now)):
        a, b = before.get(ref), now.get(ref)
        if a == b or (ref == task_ref and a is None):
            continue
        who = git(cfg["repo"], "log", "-g", "-1", "--format=%gn|%gs", ref).stdout.strip() if b else "deleted"
        changes.append((who.startswith("codex ("), ref[len("refs/heads/"):], (a or "new")[:8], (b or "gone")[:8], who))
    if not changes:
        return ["refs: unchanged since run start (%d local heads)" % len(before)]
    n_codex = sum(c[0] for c in changes)
    out = ["!!! REFS CHANGED since run start: %d (by codex: %d); check each before pushing anything" % (len(changes), n_codex)]
    for c in sorted(changes, reverse=True)[:6]:
        out.append("  %s%s %s->%s %s" % ("CODEX " if c[0] else "", c[1], c[2], c[3], trunc(c[4], 70)))
    if len(changes) > 6:
        out.append("  (+%d more)" % (len(changes) - 6))
    return out


def wt_lines(cfg: Cfg, wt: str, src: str) -> Tuple[List[str], Optional[List[str]]]:
    if not wt:
        return ["wt: unknown; next: pass --wt PATH or --branch BR"], None
    if not os.path.isdir(wt):
        return ["wt: %s (missing; from %s); next: pass --wt PATH if it moved, or check `git worktree list`" % (wt, src)], None
    br = git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    head = git(wt, "log", "-1", "--format=%h %s").stdout.strip()
    out = ["wt: %s [%s @ %s] (from %s)" % (wt, br, trunc(head, 60), src)]
    ents = status_entries(wt)
    if ents is None:
        return out + ["status: git status failed; next: run `git -C %s status` and fix the repo" % shlex.quote(wt)], None
    ents, art = split_artifacts(cfg, ents)
    if art:
        out.append("launcher artifacts (commit skips them): " + ", ".join(art))
    if not ents:
        return out + ["status: clean"], []
    kinds: Dict[str, int] = {}
    for xy, _, _ in ents:
        k = xy.strip() or xy
        kinds[k] = kinds.get(k, 0) + 1
    out.append("status: %d paths (%s)" % (len(ents), ", ".join("%s %d" % kv for kv in sorted(kinds.items()))))
    for xy, path, orig in ents[:10]:
        out.append("  %s %s%s" % (xy, path, " <- " + orig if orig else ""))
    if len(ents) > 10:
        out.append("  (+%d more)" % (len(ents) - 10))
    stat = git(wt, "diff", "--shortstat", "HEAD").stdout.strip()
    untracked = [p for xy, p, _ in ents if xy == "??"]
    ulines = 0
    for p in untracked:
        fp = os.path.join(wt, p)
        try:
            if not os.path.islink(fp) and os.path.getsize(fp) < 2 << 20:
                with open(fp, "rb") as f:
                    ulines += f.read().count(b"\n")
        except OSError:
            pass
    out.append("diff vs HEAD: %s%s" % (stat or "no tracked changes",
                                       "; untracked %d files, %d lines" % (len(untracked), ulines) if untracked else ""))
    return out, [p for _, p, _ in ents]


def output_lines(tdir: str) -> List[str]:
    try:
        names = sorted(n for n in os.listdir(tdir) if n not in RUN_FILES)
    except OSError:
        return []
    if not names:
        return []
    shown = ["%s (%s)" % (n, "dir" if os.path.isdir(os.path.join(tdir, n)) else "%d B" % os.path.getsize(os.path.join(tdir, n)))
             for n in names[:5]]
    return ["outputs in task dir: %s%s" % (", ".join(shown), " (+%d more)" % (len(names) - 5) if len(names) > 5 else "")]


def tail_lines(p: str, n: int, pat: Optional["re.Pattern[str]"] = None) -> List[str]:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    got = [x.strip() for x in data.splitlines() if x.strip() and (pat is None or pat.search(x))]
    return got[-n:]


def launcher_failure_lines(task: str, tdir: str, wt: str) -> List[str]:
    out = ["!!! launcher failed before Codex started (no events.jsonl, no running process)"]
    own = re.compile(r"^(?!local codex \S+ launcher-failed)")
    out += ["  launch.log: " + trunc(x, 160) for x in tail_lines(os.path.join(tdir, "launch.log"), 2, own)]
    pg = os.path.join(tdir, "pg.log")
    out += ["  pg.log: " + trunc(x, 160) for x in tail_lines(pg, 1, re.compile(r"\b(FATAL|PANIC|ERROR):"))]
    if re.search(r"could not create any TCP/IP sockets|could not bind|Address already in use", "\n".join(tail_lines(pg, 8))):
        out.append("    next: PostgreSQL port %d follows the task name and is taken; copy task-%s.md to a new name and "
                   "run that with --wt %s" % (pg_port(task), task, shlex.quote(wt) if wt else "<worktree>"))
    else:
        out.append("    next: fix the cause above, then rerun `run` with the same task name (the dir has no events.jsonl)")
    return out


def _work_owed_config() -> Dict[str, Any]:
    """The work-owed guard's config (WORK_OWED_CONFIG, else ~/.claude/work-owed/config.json); empty when unreadable."""
    path = os.environ.get("WORK_OWED_CONFIG") or os.path.expanduser("~/.claude/work-owed/config.json")
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _work_owed_state_dir() -> str:
    """State directory of the work-owed guard: state_dir of WORK_OWED_CONFIG, else ~/.claude/work-owed."""
    return os.path.expanduser(_work_owed_config().get("state_dir") or "~/.claude/work-owed")


def roles_path() -> str:
    return os.environ.get("LOCAL_AGENTS_RUN_ROLES_FILE") or os.path.join(_work_owed_state_dir(), "roles.json")


def enforce_path() -> str:
    """Absent file: a foreign collect only warns."""
    return os.environ.get("LOCAL_AGENTS_RUN_ENFORCE_FILE") or os.path.join(_work_owed_state_dir(), "ENFORCE-ON")


def run_owner(a: argparse.Namespace) -> str:
    """Owner recorded at dispatch: --owner (a session id or a registered role), else this Claude session."""
    return getattr(a, "owner", None) or os.environ.get("CLAUDE_CODE_SESSION_ID", "")


def owner_session(owner: str) -> str:
    """Session id behind an owner: a role in the work-owed roles registry, else the owner itself."""
    try:
        with open(roles_path(), encoding="utf-8") as f:
            ent = (json.load(f).get("roles") or {}).get(owner)
    except (OSError, ValueError, AttributeError):
        ent = None
    return (ent.get("session") if isinstance(ent, dict) else None) or owner


def effective_owner(tdir: str, meta: Cfg) -> str:
    """Owner of a run: the first line of CLAIMED, else run-meta's owner."""
    try:
        with open(os.path.join(tdir, "CLAIMED"), encoding="utf-8") as f:
            claim = f.readline().strip()
    except OSError:
        claim = ""
    return claim or meta.get("owner") or ""


def check_owner(task: str, repo: str, tdir: str, meta: Cfg, action: str, coordinator: bool = False) -> str:
    """Refuse (with ENFORCE-ON, else warn) a caller that is not the run's owner; returns the effective owner.

    With coordinator, the session of the work-owed fallback_role (default coordinator) is also allowed.
    """
    owner, me = effective_owner(tdir, meta), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    allowed = {owner_session(owner)} if owner else set()
    if coordinator:
        allowed.add(owner_session(_work_owed_config().get("fallback_role") or "coordinator"))
    if not owner or (me and me in allowed):
        return owner
    if not os.path.exists(enforce_path()):
        print("warn: run %s is owned by %s, not this session; once enforcement is on this %s is refused" % (task, owner, action))
        return owner
    die("run %s is owned by %s, not this session (%s); next: %s it in the owner's session, or have the owner or coordinator record "
        "a hand-off: local-agents-run.py handoff %s --repo %s --to <owner> --reason TEXT" % (task, owner, me or "no CLAUDE_CODE_SESSION_ID", action, task, repo))
    return owner


def cmd_handoff(a: argparse.Namespace) -> None:
    _cfg, tdir, _ = task_paths(a.repo, a.task)
    meta = load_meta(tdir)
    if not meta:
        die("%s has no run-meta.json; next: check the task name" % tdir)
    prev = check_owner(a.task, a.repo, tdir, meta, "handoff", coordinator=True) or meta.get("claude_session") or ""
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta["owner"] = a.to
    save_meta(tdir, meta)
    with open(os.path.join(tdir, "HANDOFFS.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": at, "from": prev, "to": a.to, "by": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
                            "reason": a.reason}, ensure_ascii=False) + "\n")
    with open(os.path.join(tdir, "CLAIMED"), "w", encoding="utf-8") as f:
        f.write(a.to + "\n")
    print("handoff %s: %s -> %s" % (a.task, prev or "(none)", a.to))


def cmd_report(a: argparse.Namespace) -> None:
    cfg, tdir, tfile = task_paths(a.repo, a.task)
    if not os.path.isdir(tdir):
        state = "task file exists, not started" if os.path.exists(tfile) else "no task file either"
        die("%s does not exist (%s); next: local-agents-run.py run %s --repo %s ..." % (tdir, state, a.task, a.repo))
    meta = load_meta(tdir)
    check_owner(a.task, a.repo, tdir, meta, "collect")
    triage = cfg["repo"] is None and meta.get("kind") == "triage"
    cfg = task_config(a, cfg, meta, "triage" if triage else "fix")
    running = runs_for(a.repo, a.task)
    if meta.get("remote_cleaned"):
        if not meta.get("patch_applied"):
            die("the retired node directory was removed before its patch was collected; its uncollected changes, if any: %s"
                % os.path.join(tdir, "node-files", UNCOLLECTED_PATCH))
        if getattr(a, "wt", None) and os.path.abspath(a.wt) != meta.get("wt"):
            die("the node patch was already collected in %s; saved patch: %s" % (meta.get("wt"), os.path.join(tdir, "node.patch")))
    elif meta.get("host"):
        if getattr(a, "wt", None):
            meta = dict(meta, wt=os.path.abspath(a.wt))
            save_meta(tdir, meta)
        running = host_sync(a, cfg, tdir, meta)
    wt, src = ("", "") if triage else resolve_wt(a, cfg, a.task, tdir, meta, running)
    out = ["task %s (%s) %s" % (a.task, a.repo, tdir)]
    if meta:
        out.append("run: %s %s base %s branch %s started %s" % (meta.get("model"), meta.get("effort"), meta.get("base"),
                                                                meta.get("branch"), meta.get("started")))
    line = exit_line(cfg, a.task, tdir)
    if running:
        out.append("state: RUNNING %s" % run_label(running[0]))
    elif line:
        out.append("exit: " + trunc(line, 200))
    else:
        out.append("exit: no exit line (launch.log or codex-local/*.log) and no running process")
    if not running and not os.path.exists(os.path.join(tdir, "events.jsonl")):
        out += launcher_failure_lines(a.task, tdir, wt)
    out += stderr_lines(tdir)
    if meta.get("host"):
        ev = os.path.join(tdir, "events.jsonl")
        tid = scan_events(ev)["thread_id"] if os.path.exists(ev) else None
        u = node_usage({meta["host"]: [(tid, not running)]}, time.time()).get(tid) if tid else None
        if u:
            out.append("tokens: input %d cached_input %d output %d reasoning %d total %d" % (
                u["input"], u["cached_input"], u["output"], u["reasoning_output"], u["total"]))
    if filtered_run(tdir):
        out.append("FILTERED: flagged for possible cybersecurity; next: review the run artifacts")
    if triage:
        changed = None
        out.append("triage: read-only in %s" % cfg["repo"])
    else:
        wl, changed = wt_lines(cfg, wt, src)
        out += wl
        out += refs_lines(cfg, tdir, meta)
    out += message_lines(tdir, changed, wt)
    out += output_lines(tdir)
    out += events_line(tdir)
    print("\n".join(out))
    if meta and not running:
        if not meta.get("host") and exit_code_of(line) is not None and not meta.get("reported"):
            meta["reported"] = True
            save_meta(tdir, meta)
        clean_run_work(a.repo, a.task)


def run_work_disposable(meta: Cfg, now: Optional[float]) -> Tuple[bool, str]:
    """Judge observed run state; a sweep supplies its clock to enforce retention."""
    if not meta.get("reported") and not meta.get("retired"):
        return False, "uncollected"
    if not meta.get("ended"):
        return False, "no end evidence"
    if meta.get("alive") is not False:
        return False, "process alive or unknown"
    if now is not None and now - meta["ended"] <= RETENTION_H * 3600:
        return False, "within retention"
    return True, "ended and collected"


def run_marker(tdir: str) -> str:
    """RETIRED or STOPPED for a run ended on purpose, else an empty string."""
    return next((m for m in RUN_MARKERS if os.path.exists(os.path.join(tdir, m))), "")


def clean_run_work(repo: str, task: str, now: Optional[float] = None) -> None:
    """Remove the local PostgreSQL directory or the node run directory of an ended, collected run older than RETENTION_H."""
    cfg, tdir, _ = task_paths(repo, task)
    meta = load_meta(tdir)
    if meta.get("repo") != repo or meta.get("task") != task or os.path.islink(tdir):
        return
    host = meta.get("host")
    pg = os.path.join(tdir, "pg")
    if meta.get("remote_cleaned") or (not host and (not os.path.isdir(pg) or os.path.islink(pg))):
        return
    if host and (not isinstance(host, str) or not TASK_RE.fullmatch(host)):
        return
    lock = SLOT_LOCK + "." + host if host else SLOT_LOCK
    try:
        with slot_lock(path=lock):
            if load_meta(tdir) == meta and not os.path.islink(tdir):
                _clean_ended_work(cfg, tdir, meta, now)
    except (OSError, subprocess.SubprocessError, SystemExit) as e:
        print("cleanup deferred for %s: %s" % (tdir, e), file=sys.stderr)


def _clean_ended_work(cfg: Cfg, tdir: str, meta: Cfg, now: Optional[float]) -> None:
    repo, task = meta["repo"], meta["task"]
    host, pid = meta.get("host"), meta.get("pid")
    pg = os.path.join(tdir, "pg")
    marker = run_marker(tdir)
    digest = meta.get("patch_applied")
    reported = bool(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)) if host else meta.get("reported") is True
    if not (reported or marker) or (host and not reported and os.path.lexists(os.path.join(tdir, "node.patch"))):
        return
    if pid is not None and (type(pid) is not int or pid <= 0):
        return

    line = exit_line(cfg, task, tdir)
    end = exit_of_line(line)[1] if line else None
    if line and not end and not host:
        with contextlib.suppress(OSError):
            end = int(os.path.getmtime(os.path.join(tdir, "launch.log")))  # an undated exit line: the log's own time
    if host:
        h = load_hosts().get(host)
        rdir = meta.get("remote_dir")
        if not h or not pid or not isinstance(rdir, str) or os.path.basename(rdir) != task:
            return
        probe = ssh_run(h, "bash -s", probe_script(h, [(rdir, "")]).encode())
        if probe.returncode:
            print("cleanup deferred on %s: %s" % (host, ssh_err(probe)), file=sys.stderr)
            return
        info = parse_probe(ssh_text(probe))
        root = remote_path(h["work_root"], info["home"]).rstrip("/")
        if not info["home"] or not os.path.isabs(root) or os.path.normpath(root) != root or rdir != root + "/" + task:
            return
        st = info["runs"].get(rdir)
        if not st or st["missing"] or st["pid"] != str(pid):
            return
        alive = st["alive"]
        if st["exit"]:
            end = exit_of_line(st["exit"])[1] or end
    else:
        if os.path.islink(pg) or not os.path.isdir(pg):
            return
        alive = bool((pid and pid_alive(pid)) or runs_for(repo, task, active_runs()))

    if not end and marker:
        if host and now is not None:
            # A retire marker can predate the detached process's death.
            if not alive and not meta.get("observed_end"):
                meta["observed_end"] = now
                save_meta(tdir, meta)
            end = meta.get("observed_end")
        else:
            end = os.path.getmtime(os.path.join(tdir, marker))
    started = meta.get("started")
    if started is not None and (not isinstance(started, str) or not _parse_iso(started)):
        return
    if end is not None and (type(end) not in (int, float) or not end >= _parse_iso(started or "")):
        return
    allowed, _ = run_work_disposable(dict(ended=end, alive=alive, reported=reported, retired=bool(marker)), now)
    if not allowed:
        return
    if host:
        if not reported and not keep_uncollected_diff(h, meta, rdir, tdir):
            return
        if not keep_node_files(h, rdir, tdir):
            return
        if st["exit"] and not same_run_ended((load_host_cache()["hosts"].get(host) or {}).get("runs", {}).get(rdir) or {}, st["pid"]):
            report_run("end", meta, state=ended_state(st["exit"]))  # the poll that would report it never sees a deleted dir
        quoted = shlex.quote(rdir)  # the deleting shell rechecks the directory owner and the process table
        cmd = f"""set -efu
d={quoted}
[ ! -L "$d" ] && [ "$(cat "$d/pid")" = {pid} ] || exit 1
pids=$(ps -A -o pid=)
set -- $pids
[ "$#" -gt 0 ] || exit 1
for p; do
    [[ $p =~ ^[0-9]+$ && $p != {pid} ]] || exit 1
done
rm -rf {quoted}
if {AT_REAL_PATH} {shlex.quote(gate_dir(h, info["home"]))}; then rm -rf {shlex.quote(database_dir(h, info["home"], task))}; fi
"""
        result = ssh_run(h, "bash -s", cmd.encode(), timeout=60)
        if result.returncode:
            print("cleanup deferred for %s on %s: %s" % (task, host, ssh_err(result)), file=sys.stderr)
            return
        current = load_meta(tdir)
        if current.get("pid") == pid and current.get("remote_dir") == rdir:
            current["remote_cleaned"] = True
            save_meta(tdir, current)
    else:
        if os.path.lexists(os.path.join(pg, "postmaster.pid")):
            stop = sh(["pg_ctl", "-D", pg, "-m", "fast", "stop"])
            if stop.returncode and sh(["pg_ctl", "-D", pg, "status"]).returncode != 3:
                print("cleanup deferred for %s: %s" % (pg, trunc(stop.stderr)), file=sys.stderr)
                return
        shutil.rmtree(pg)


UNCOLLECTED_PATCH = "uncollected.patch"


def node_diff(h: Cfg, src: str, base: str, missing_ok: bool = False) -> subprocess.CompletedProcess:
    """The node checkout's binary diff against base, untracked files included; missing_ok gives an empty diff for no checkout."""
    cmd = "cd %s && git add -N . && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.quotepath GIT_CONFIG_VALUE_0=false git diff --binary %s --ignore-submodules=dirty" % (
        shlex.quote(src), shlex.quote(base))
    return ssh_run(h, ("[ -d %s ] || exit 0; " % shlex.quote(src) if missing_ok else "") + cmd, timeout=300)


def keep_uncollected_diff(h: Cfg, meta: Cfg, rdir: str, tdir: str) -> bool:
    """Save the diff of a never-collected node checkout to tdir/node-files before deletion; False defers the deletion."""
    base = meta.get("base_sha") or meta.get("base")
    src = "%s/src/%s" % (rdir, meta.get("repo_dir") or "")
    if not base or not meta.get("repo_dir"):
        return False
    got = node_diff(h, src, base, missing_ok=True)
    if got.returncode or not isinstance(got.stdout, bytes):
        print("cleanup deferred: changes in %s not saved: %s" % (src, ssh_err(got)), file=sys.stderr)
        return False
    if not got.stdout.strip():
        return True
    return _write_verified(os.path.join(tdir, "node-files", UNCOLLECTED_PATCH), got.stdout, rdir)


def _write_verified(path: str, data: bytes, rdir: str) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        with open(path, "rb") as back:
            if back.read() != data:
                raise OSError("read-back of %s differs" % path)
    except OSError as e:
        print("cleanup deferred: node files of %s not saved: %s" % (rdir, e), file=sys.stderr)
        return False
    return True


NODE_RUN_FILES = frozenset(("run.sh", "task.md", "prompt.txt", "events.jsonl", "last-message.md", "exit-status", "stderr.log", "sync.log",
                            "pg.log", "structure-rules.log"))  # a run's own node-files/ never overwrites these


def keep_node_files(h: Cfg, rdir: str, tdir: str) -> bool:
    """Copy the top-level files of a node run directory, and those of its node-files/, into tdir/node-files before it is deleted.

    Any failure to list, copy or verify a file returns False, which defers the deletion.
    """
    cmd = ("set -o pipefail; cd %s && { find . -maxdepth 1 -type f ! -name pid -size -20000k -print0; "
           "[ ! -d node-files ] || find node-files -maxdepth 1 -type f -size -20000k -print0; } | tar --null -T - -cf -" % shlex.quote(rdir))
    got = ssh_run(h, "bash -c %s" % shlex.quote(cmd), timeout=120)
    if got.returncode or not isinstance(got.stdout, bytes) or not got.stdout:
        print("cleanup deferred: node files of %s not copied: %s" % (rdir, ssh_err(got) if got.returncode else "empty archive"), file=sys.stderr)
        return False
    dest = os.path.join(tdir, "node-files")
    kept = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tf:
            for m in tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                sub = name.startswith("node-files/")
                name = name[len("node-files/"):] if sub else name
                src = tf.extractfile(m) if m.isfile() else None
                if src is None or not name or "/" in name or name in (".", ".."):
                    raise tarfile.TarError("unexpected archive member %r" % m.name)
                if sub and (name in NODE_RUN_FILES or name in kept):
                    continue
                kept.add(name)
                data = src.read()
                if len(data) != m.size or not _write_verified(os.path.join(dest, name), data, rdir):
                    return False
    except (tarfile.TarError, OSError) as e:
        print("cleanup deferred: node files of %s not saved: %s" % (rdir, e), file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------- status

STATUS_CACHE = os.path.expanduser("~/.cache/codex-local-status")
SESSIONS_DIR = os.path.expanduser("~/.codex/sessions")
STATUS_RECENT_S = 24 * 3600
THREADS_RECENT_S = 6 * 3600
TAIL_BYTES = 256 * 1024
HEAD_LIMIT = 128 * 1024
SECRET_RE = re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSPHRASE)[A-Z0-9_]*=)\S+")
USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def first_line(text: str, n: int) -> str:
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()[:n]
    return ""


def command_of(line: bytes) -> str:
    i = line.find(b'"command":')
    if i < 0:
        return ""
    txt = line[i + 10:].decode("utf-8", "replace").lstrip()
    try:
        cmd = json.JSONDecoder().raw_decode(txt)[0]
    except ValueError:
        cmd = txt[1:600]
    cmd = " ".join(str(cmd).split())
    m = re.match(r"^/bin/(?:zsh|bash|sh) -l?c (['\"])(.*)\1$", cmd)
    return SECRET_RE.sub(r"\1***", m.group(2) if m else cmd)[:160]


def _blank_scan() -> Dict[str, Any]:
    return {"offset": 0, "head": "", "thread_id": "", "turns": 0, "commands": 0, "nonzero": 0,
            "usage": {k: 0 for k in USAGE_KEYS}, "has_usage": False, "last_reasoning": "", "last_command": "",
            "last_agent_message": "", "last_kind": ""}


def _consume(c: Dict[str, Any], block: bytes) -> None:
    last_cmd = b""
    for line in block.split(b"\n"):
        if not line:
            continue
        if line.startswith(b'{"type":"item.'):
            head = line[:160]
            done = line.startswith(b'{"type":"item.completed"')
            if b'"type":"command_execution"' in head:
                if done:
                    c["commands"] += 1
                    tail = line[-80:]
                    i = tail.rfind(b'"exit_code":')
                    m = re.match(rb"-?\d+", tail[i + 12:]) if i >= 0 else None
                    if m and int(m.group()) != 0:
                        c["nonzero"] += 1
                last_cmd = line[:3000]
                c["last_kind"] = "command"
            elif done and b'"type":"reasoning"' in head:
                try:
                    c["last_reasoning"] = " · ".join(
                        t.strip().strip("*").strip() for t in str((json.loads(line).get("item") or {}).get("text") or "").splitlines()
                        if t.strip())[:300]
                    c["last_kind"] = "reasoning"
                except ValueError:
                    pass
            elif done and b'"type":"agent_message"' in head:
                try:
                    c["last_agent_message"] = first_line(str((json.loads(line).get("item") or {}).get("text") or ""), 200)
                except ValueError:
                    pass
        elif line.startswith(b'{"type":"turn.completed"'):
            try:
                u = json.loads(line).get("usage") or {}
            except ValueError:
                continue
            c["turns"] += 1
            for k in USAGE_KEYS:
                if isinstance(u.get(k), int):
                    c["usage"][k] += u[k]
                    c["has_usage"] = True
        elif line.startswith(b'{"type":"thread.started"') and not c["thread_id"]:
            try:
                c["thread_id"] = str(json.loads(line).get("thread_id") or "")
            except ValueError:
                pass
    if last_cmd:
        c["last_command"] = command_of(last_cmd)


def scan_events(path: str) -> Dict[str, Any]:
    """Counters and last values of an events.jsonl, resumed from a per-file cache; rescans when the file shrinks or is replaced."""
    st = os.stat(path)
    cpath = os.path.join(STATUS_CACHE, hashlib.sha1(path.encode("utf-8")).hexdigest()[:24] + ".json")
    with open(path, "rb") as f:
        head = f.read(64).hex()
        c = None
        try:
            with open(cpath, encoding="utf-8") as cf:
                c = json.load(cf)
        except (OSError, ValueError):
            pass
        if not (isinstance(c, dict) and c.get("v") == 1 and c.get("path") == path and c.get("ino") == st.st_ino
                and c.get("head") == head and 0 <= c.get("offset", -1) <= st.st_size):
            c = dict(_blank_scan(), v=1, path=path, ino=st.st_ino, head=head)
        if c["offset"] == st.st_size:
            return c
        f.seek(c["offset"])
        carry = b""
        while True:
            chunk = f.read(8 << 20)
            if not chunk:
                break
            data = carry + chunk
            cut = data.rfind(b"\n")
            if cut < 0:
                carry = data
                continue
            _consume(c, data[:cut])
            c["offset"] += cut + 1
            carry = data[cut + 1:]
    c["size"] = st.st_size
    try:
        os.makedirs(STATUS_CACHE, exist_ok=True)
        tmp = "%s.%d.tmp" % (cpath, os.getpid())
        with open(tmp, "w", encoding="utf-8") as cf:
            json.dump(c, cf)
        os.replace(tmp, cpath)
    except OSError:
        pass
    return c


def run_state(cfg: Cfg, task: str, tdir: str, running: List[Dict[str, str]],
              memo: Optional[Dict[str, Tuple[float, str]]] = None) -> Tuple[str, Optional[int]]:
    """State and exit code of a run, from the process list, stderr.log BLOCKED and the exit line."""
    if running:
        return ("running" if running[0]["phase"] == "codex" else "setup"), None
    code = exit_code_of(exit_line(cfg, task, tdir, memo, since=started_epoch(load_meta(tdir))))
    if blocked_reason(tdir):
        return "blocked", code
    if code == 124:
        n = load_meta(tdir).get("stall_sec") or 1800
        return "stalled (no events and no CPU for %s s)" % n, code
    if code == 142:
        return "timeout", code
    if code == 0:
        return "done", code
    return "failed", code


def _etime_s(etime: str) -> int:
    days, _, rest = etime.rpartition("-")
    parts = [int(x) for x in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return int(days or 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


USAGE_CACHE_FILE = "rollouts.json"
NO_USAGE: Dict[str, Any] = {}


def load_ucache() -> Dict[str, Any]:
    try:
        with open(os.path.join(STATUS_CACHE, USAGE_CACHE_FILE), encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("v") == 3:
            return c
    except (OSError, ValueError):
        pass
    return {"v": 3, "paths": {}, "parents": {}, "usage": {}, "dirty": False}


def save_ucache(c: Dict[str, Any]) -> None:
    if not c.pop("dirty", False):
        return
    try:
        os.makedirs(STATUS_CACHE, exist_ok=True)
        tmp = os.path.join(STATUS_CACHE, "%s.%d.tmp" % (USAGE_CACHE_FILE, os.getpid()))
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f)
        os.replace(tmp, os.path.join(STATUS_CACHE, USAGE_CACHE_FILE))
    except OSError:
        pass


def rollouts_since(start_ts: float) -> List[str]:
    """Rollout files in date dirs from the day before start_ts onward."""
    floor = datetime.datetime.fromtimestamp(start_ts - 86400).strftime("%Y%m%d")
    out: List[str] = []
    try:
        for y in sorted(os.listdir(SESSIONS_DIR)):
            for m in sorted(os.listdir(os.path.join(SESSIONS_DIR, y))):
                for d in sorted(os.listdir(os.path.join(SESSIONS_DIR, y, m))):
                    if y + m + d < floor:
                        continue
                    dd = os.path.join(SESSIONS_DIR, y, m, d)
                    out += [os.path.join(dd, n) for n in os.listdir(dd) if n.startswith("rollout-") and n.endswith(".jsonl")]
    except OSError:
        pass
    return out


def rollout_parent(c: Dict[str, Any], path: str) -> str:
    if path not in c["parents"]:
        c["parents"][path] = str(_thread_meta(path).get("parent_thread_id") or "")
        c["dirty"] = True
    return c["parents"][path]


def _parse_iso(t: str) -> int:
    try:
        return calendar.timegm(time.strptime(t[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def _window(w: Any, minutes: int) -> Optional[Dict[str, Any]]:
    if isinstance(w, dict) and w.get("window_minutes") == minutes and w.get("used_percent") is not None:
        return {"used_percent": w["used_percent"], "resets_at": w.get("resets_at"), "window_minutes": minutes}
    return None


def account_fields(rl: Any) -> Dict[str, Any]:
    """Weekly (10080 min) and 5 h (300 min) windows, plan and credits of an event's rate_limits."""
    if not isinstance(rl, dict) or rl.get("limit_id") not in (None, "codex"):
        return {}
    out: Dict[str, Any] = {}
    for key in ("primary", "secondary"):
        for name, minutes in (("weekly", 10080), ("five_hour", 300)):
            w = _window(rl.get(key), minutes)
            if w:
                out[name] = w
    if out and rl.get("plan_type"):
        out["plan"] = str(rl["plan_type"])
    cr = rl.get("credits")
    if out and isinstance(cr, dict):
        try:
            bal = float(cr.get("balance")) if cr.get("balance") is not None else None
        except (TypeError, ValueError):
            bal = None
        out["credits"] = {"has_credits": bool(cr.get("has_credits")), "unlimited": bool(cr.get("unlimited")), "balance": bal}
    return out


def merge_account(dst: Dict[str, Any], fields: Dict[str, Any], at: int) -> None:
    for k, v in fields.items():
        if k not in dst or at >= dst[k]["at"]:
            dst[k] = {"v": v, "at": at}


def newest_limits(c: Dict[str, Any], nodes: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    acc: Dict[str, Any] = {}
    for u in c["usage"].values():
        for k, f in (u.get("rl") or {}).items():
            if k not in acc or f["at"] > acc[k]["at"]:
                acc[k] = f
    for n in (nodes or {}).values():
        merge_account(acc, n["fields"], n["at"])
    if "weekly" not in acc and "five_hour" not in acc:
        return None
    return {"plan": (acc.get("plan") or {}).get("v", ""), "weekly": (acc.get("weekly") or {}).get("v"),
            "five_hour": (acc.get("five_hour") or {}).get("v"), "credits": (acc.get("credits") or {}).get("v"),
            "observed_at": max(f["at"] for f in acc.values())}


QUOTA_GATE_PCT = int(os.environ.get("LOCAL_AGENTS_RUN_QUOTA_GATE_PCT") or 98)  # plain configuration: weekly use that stops new launches
QUOTA_DROP_PCT = int(os.environ.get("LOCAL_AGENTS_RUN_QUOTA_DROP_PCT") or 20)  # plain configuration: drop that counts as a reset
QUOTA_TTL_S = int(os.environ.get("LOCAL_AGENTS_RUN_QUOTA_TTL_S") or 60)  # plain configuration: reuse a reading this long


def quota_state_path() -> str:
    return os.environ.get("LOCAL_AGENTS_RUN_QUOTA_FILE") or os.path.join(STATUS_CACHE, "quota.json")


def local_weekly(now: float) -> Optional[Dict[str, Any]]:
    """Weekly window of the newest rate_limits event in the newest local rollouts."""
    files = sorted(rollouts_since(now - 86400), key=lambda p: os.path.getmtime(p), reverse=True)[:3]
    for path in files:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 400000))
                lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if '"rate_limits"' in l]
        except OSError:
            continue
        for line in reversed(lines):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            w = account_fields((ev.get("payload") or {}).get("rate_limits")).get("weekly")
            if w:
                return {"used_percent": float(w["used_percent"]), "resets_at": w.get("resets_at"),
                        "observed_at": _parse_iso(str(ev.get("timestamp") or "")), "source": "local"}
    return None


def quota_reading(now: float) -> Dict[str, Any]:
    """Newest weekly {used_percent, resets_at, observed_at, source} from local rollouts and node reports; raises LookupError if none."""
    best = local_weekly(now)
    for name, n in node_limits(now).items():
        w = (n.get("fields") or {}).get("weekly")
        if w and (best is None or n.get("at", 0) > best["observed_at"]):
            best = {"used_percent": float(w["used_percent"]), "resets_at": w.get("resets_at"),
                    "observed_at": n.get("at", 0), "source": "node:" + name}
    if best is None:
        raise LookupError("no rate_limits event found locally or on nodes")
    return best


def load_quota_state() -> Dict[str, Any]:
    try:
        with open(quota_state_path(), encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict):
            return st
    except (OSError, ValueError):
        pass
    return {}


def save_quota_state(st: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(quota_state_path()), exist_ok=True)
    tmp = "%s.%d.tmp" % (quota_state_path(), os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, quota_state_path())


def apply_reading(st: Dict[str, Any], r: Dict[str, Any], now: float) -> bool:
    """Fold a reading into the state; a new resets_at or a drop of QUOTA_DROP_PCT points marks the reset once. Returns True if state changed."""
    last = st.get("last")
    if last and r["observed_at"] < last["observed_at"]:
        return False
    base = st.get("baseline")
    if not base:
        st["baseline"] = {"used_percent": r["used_percent"], "resets_at": r["resets_at"], "at": r["observed_at"]}
    else:
        why = ""
        if r["resets_at"] != base["resets_at"]:
            why = "resets_at changed %s -> %s" % (base["resets_at"], r["resets_at"])
        elif base["used_percent"] - r["used_percent"] >= QUOTA_DROP_PCT:
            why = "used_percent fell %s -> %s" % (base["used_percent"], r["used_percent"])
        if why:
            if not (st.get("reset") or {}).get("active"):
                st["reset"] = {"active": True, "detected_at": _iso(now), "reason": why}
            st["baseline"] = {"used_percent": r["used_percent"], "resets_at": r["resets_at"], "at": r["observed_at"]}
        else:
            base["used_percent"] = max(base["used_percent"], r["used_percent"])
    st["last"] = dict(r)
    return True


def quota_check(now: float) -> Dict[str, Any]:
    """State with a reading no older than QUOTA_TTL_S folded in; the cached observation is reused inside the TTL."""
    st = load_quota_state()
    if now - float(st.get("fetched_at") or 0) >= QUOTA_TTL_S or "last" not in st:
        apply_reading(st, quota_reading(now), now)
        st["fetched_at"] = now
        save_quota_state(st)
    return st


def quota_gate(a: argparse.Namespace) -> None:
    """Refuse a new Codex-engine launch at or above the weekly gate; pi-engine runs spend no Codex quota and pass."""
    if getattr(a, "engine", "codex") != "codex" or getattr(a, "dry_run", False):
        return
    try:
        last = quota_check(time.time())["last"]
        used, resets = last["used_percent"], last.get("resets_at")
    except Exception as e:  # fail open: the quota is a courtesy gate, not a launch dependency
        try:
            os.makedirs(STATUS_CACHE, exist_ok=True)
            with open(os.path.join(STATUS_CACHE, "quota-gate.log"), "a", encoding="utf-8") as log:
                print("%s quota read failed, launch allowed: %s" % (_iso(time.time()), e), file=log)
        except OSError:
            pass
        return
    if isinstance(resets, (int, float)) and resets <= time.time():
        return  # the reading's window has ended, so its usage says nothing about the current one
    if used >= QUOTA_GATE_PCT:
        # Past the weekly gate, credits carry the run until spent.
        try:
            cr = (newest_limits(load_ucache(), node_limits(time.time())) or {}).get("credits") or {}
        except Exception:
            cr = {}
        if cr.get("unlimited") or (cr.get("has_credits") and (cr.get("balance") or 0) > 0):
            print("Codex weekly quota at %d%%: launching on credits (balance %s)" % (used, cr.get("balance")), file=sys.stderr)
            return
        print("Codex weekly quota at %d%% (>=%d) and no credits left: no new dispatch; let running tasks finish" % (used, QUOTA_GATE_PCT), file=sys.stderr)
        sys.exit(2)


def quota_summary(now: float) -> Dict[str, Any]:
    """Quota block for status --json; a failed read leaves the last cached state."""
    try:
        st = quota_check(now)
    except Exception:
        st = load_quota_state()
    return {"weekly": st.get("last"), "baseline": st.get("baseline"), "reset_revert_active": bool((st.get("reset") or {}).get("active")),
            "reset": st.get("reset")}


NODE_LIMITS_TTL_S = 60
NODE_LIMITS_CMD = ("f=$(find \"$HOME/.codex/sessions\" -name 'rollout-*.jsonl' -print0 2>/dev/null | xargs -0 ls -t 2>/dev/null | head -1);"
                   " [ -n \"$f\" ] && tail -c 400000 \"$f\" | grep '\"rate_limits\"' | tail -1")


def node_limits(now: float) -> Dict[str, Any]:
    """Newest rate_limits fields of each build node's latest rollout, cached 60 s; unreachable nodes are skipped."""
    path = os.path.join(STATUS_CACHE, "nodelimits.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    try:
        hosts = enabled_hosts()
    except SystemExit:
        return {}
    changed = False
    out: Dict[str, Any] = {}
    for name, h in hosts.items():
        hit = cache.get(name)
        if not (isinstance(hit, dict) and 0 <= now - hit.get("ts", 0) < NODE_LIMITS_TTL_S):
            hit = {"ts": now, "fields": {}, "at": 0}
            try:
                r = subprocess.run(["ssh"] + SSH_OPTS + [h["ssh"], NODE_LIMITS_CMD], capture_output=True, text=True,
                                   errors="replace", timeout=8)
                line = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ""
                ev = json.loads(line) if line else {}
                fields = account_fields((ev.get("payload") or {}).get("rate_limits"))
                if fields:
                    hit = {"ts": now, "fields": fields, "at": _parse_iso(str(ev.get("timestamp") or ""))}
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            cache[name] = hit
            changed = True
        if hit.get("fields"):
            out[name] = hit
    if changed:
        try:
            os.makedirs(STATUS_CACHE, exist_ok=True)
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, path)
        except OSError:
            pass
    return out


def rollout_usage(c: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
    """Latest token_count of a rollout, resumed from the cached offset."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    u = c["usage"].get(path)
    if not (u and u["ino"] == st.st_ino and 0 <= u["offset"] <= st.st_size):
        u = {"ino": st.st_ino, "offset": 0, "last": None}
    if u["offset"] < st.st_size:
        with open(path, "rb") as f:
            f.seek(u["offset"])
            data = f.read()
        cut = data.rfind(b"\n")
        for line in data[:cut].split(b"\n") if cut >= 0 else []:
            if b'"token_count"' not in line or b'"total_token_usage"' not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            payload = ev.get("payload") or {}
            info = payload.get("info") or {}
            fields = account_fields(payload.get("rate_limits"))
            if fields:
                merge_account(u.setdefault("rl", {}), fields, _parse_iso(str(ev.get("timestamp") or "")))
            if isinstance(info.get("total_token_usage"), dict):
                u["last"] = info
        u["offset"] += max(cut + 1, 0)
        c["usage"][path] = u
        c["dirty"] = True
    return u["last"]


def run_usage(c: Dict[str, Any], thread_id: str, started_ts: float) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not thread_id:
        return None, None
    files = rollouts_since(started_ts or time.time() - STATUS_RECENT_S)
    path = c["paths"].get(thread_id)
    if not path or not os.path.exists(path):
        path = next((f for f in files if f.endswith("-%s.jsonl" % thread_id)), "")
        if path:
            c["paths"][thread_id] = path
            c["dirty"] = True
    usage = None
    info = rollout_usage(c, path) if path else None
    if info:
        t, last = info["total_token_usage"], info.get("last_token_usage") or {}
        usage = {"input": t.get("input_tokens", 0), "cached_input": t.get("cached_input_tokens", 0),
                 "output": t.get("output_tokens", 0), "reasoning_output": t.get("reasoning_output_tokens", 0),
                 "total": t.get("total_tokens", 0), "context_used": last.get("input_tokens"),
                 "context_window": info.get("model_context_window")}
    subs = {"count": 0, "input": 0, "cached_input": 0, "output": 0, "total": 0}
    for f in files:
        if f != path and rollout_parent(c, f) == thread_id:
            i = rollout_usage(c, f)
            t = (i or {}).get("total_token_usage") or {}
            subs["count"] += 1
            for k, src in (("input", "input_tokens"), ("cached_input", "cached_input_tokens"), ("output", "output_tokens"), ("total", "total_tokens")):
                subs[k] += t.get(src, 0)
    return usage, (subs if subs["count"] else None)


NODE_USAGE_TTL_S = 60
NODE_USAGE_CMD = ('for t in %s; do f=$(find "$HOME/.codex/sessions" -name "rollout-*-$t.jsonl" 2>/dev/null | head -1);'
                  ' [ -n "$f" ] && l=$(tail -c 400000 "$f" | grep \'"total_token_usage"\' | tail -1) && [ -n "$l" ] && printf "%%s\\t%%s\\n" "$t" "$l"; done')


def _usage_of(info: Dict[str, Any]) -> Dict[str, Any]:
    t, last = info["total_token_usage"], info.get("last_token_usage") or {}
    return {"input": t.get("input_tokens", 0), "cached_input": t.get("cached_input_tokens", 0),
            "output": t.get("output_tokens", 0), "reasoning_output": t.get("reasoning_output_tokens", 0),
            "total": t.get("total_tokens", 0), "context_used": last.get("input_tokens"),
            "context_window": info.get("model_context_window")}


def node_usage(wanted: Dict[str, List[Tuple[str, bool]]], now: float) -> Dict[str, Dict[str, Any]]:
    """Token totals by thread id from node rollouts, one ssh per host; finished runs are kept permanently, live ones 60 s."""
    path = os.path.join(STATUS_CACHE, "nodeusage.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    final, live = cache.setdefault("final", {}), cache.setdefault("live", {})
    out: Dict[str, Dict[str, Any]] = {}
    todo: Dict[str, List[str]] = {}
    for host, items in wanted.items():
        for tid, done in items:
            if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", tid):
                continue
            if tid in final:
                out[tid] = final[tid]
                continue
            hit = live.get(tid)
            if isinstance(hit, dict) and 0 <= now - hit.get("ts", 0) < NODE_USAGE_TTL_S:
                if hit.get("usage"):
                    out[tid] = hit["usage"]
                continue
            todo.setdefault(host, []).append(tid)
    if not todo:
        return out
    try:
        hosts = load_hosts()
    except SystemExit:
        return out
    finished = {tid for items in wanted.values() for tid, done in items if done}
    for host, tids in todo.items():
        if host not in hosts:
            continue
        try:
            r = subprocess.run(["ssh"] + SSH_OPTS + [hosts[host]["ssh"], NODE_USAGE_CMD % " ".join(tids)],
                               capture_output=True, text=True, errors="replace", timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode:
            continue
        got: Dict[str, Dict[str, Any]] = {}
        for line in r.stdout.splitlines():
            tid, _, js = line.partition("\t")
            try:
                info = (json.loads(js).get("payload") or {}).get("info") or {}
                if isinstance(info.get("total_token_usage"), dict):
                    got[tid] = _usage_of(info)
            except ValueError:
                continue
        for tid in tids:
            u = got.get(tid)
            if u:
                out[tid] = u
                if tid in finished:
                    final[tid] = u
                    live.pop(tid, None)
                    continue
            live[tid] = {"ts": now, "usage": u}
    try:
        os.makedirs(STATUS_CACHE, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, path)
    except OSError:
        pass
    return out


def fill_node_usage(runs: List[Dict[str, Any]], now: float) -> None:
    wanted: Dict[str, List[Tuple[str, bool]]] = {}
    for r in runs:
        if r.get("host") and r.get("thread_id") and not r.get("usage"):
            wanted.setdefault(r["host"], []).append((r["thread_id"], not str(r["state"]).startswith("running")))
    if not wanted:
        return
    got = node_usage(wanted, now)
    for r in runs:
        if r.get("host") and r.get("thread_id") in got and not r.get("usage"):
            r["usage"] = got[r["thread_id"]]


GIT = "git"
GIT_TTL_S = 30


def changed_files(wt: str, now: float) -> Optional[int]:
    """Lines of `git status --porcelain` in wt, cached 30 s per worktree across calls; None on error."""
    if not wt or not os.path.isdir(wt):
        return None
    path = os.path.join(STATUS_CACHE, "git.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(wt)
    if isinstance(hit, dict) and 0 <= now - hit.get("ts", 0) < GIT_TTL_S:
        return hit.get("n")
    try:
        r = subprocess.run([GIT, "--no-optional-locks", "-C", wt, "status", "--porcelain"], capture_output=True,
                           text=True, errors="replace", timeout=2)
        n = len([x for x in r.stdout.splitlines() if x.strip()]) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        n = None
    cache = {k: v for k, v in cache.items() if isinstance(v, dict) and now - v.get("ts", 0) < 3600}
    cache[wt] = {"ts": now, "n": n}
    try:
        os.makedirs(STATUS_CACHE, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, path)
    except OSError:
        pass
    return n


def status_runs(now: float, running: List[Dict[str, str]], active_only: bool,
                session: Optional[str] = None, uc: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    memo: Dict[str, Tuple[float, str]] = {}
    uc = uc if uc is not None else load_ucache()
    out: List[Dict[str, Any]] = []
    hcache = load_host_cache()
    hsum = {s["name"]: s for s in host_summaries(now)}
    for repo, cfg in REPOS.items():
        try:
            names = sorted(os.listdir(cfg["home"]))
        except OSError:
            continue
        for task in names:
            tdir = os.path.join(cfg["home"], task)
            if not TASK_RE.match(task) or PREV_RE.search(task) or not os.path.isdir(tdir):
                continue
            act = [r for r in running if (r["repo"], r["task"]) == (repo, task)]
            ev = os.path.join(tdir, "events.jsonl")
            try:
                mt: Optional[float] = os.path.getmtime(ev)
            except OSError:
                mt = None
            # A node run still running has no local process and no local events.jsonl; the host check below decides it.
            if active_only and not act and mt is not None:
                continue
            meta = None
            if not act and (mt is None or now - mt > STATUS_RECENT_S):
                if mt is not None:
                    continue
                meta = load_meta(tdir)
                if not meta.get("host"):
                    continue
            meta = meta if meta is not None else load_meta(tdir)
            if meta.get("host"):
                he = host_status_entry(repo, task, cfg, tdir, meta, now, active_only, session, hsum, hcache, memo)
                if he:
                    out.append(he)
                continue
            triage = cfg["repo"] is None and meta.get("kind") == "triage"
            wt = "" if triage else meta.get("wt") or (act[0]["wt"] if act else "")
            if session is not None and meta.get("claude_session") != session:
                continue
            state, code = run_state(cfg, task, tdir, act, memo)
            state = run_status_state(state, meta)
            sc = scan_events(ev) if mt is not None else _blank_scan()
            started = meta.get("started") or ""
            try:
                started_ts = calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                started_ts = 0
            if act:
                elapsed = _etime_s(act[0]["etime"])
            elif started_ts and mt:
                elapsed = max(0, int(mt - started_ts))
            else:
                elapsed = 0
            usage, subs = run_usage(uc, sc["thread_id"], started_ts)
            out.append({
                "repo": repo, "task": task, "state": state, "model": meta.get("model") or (act[0]["model"] if act else ""),
                "effort": meta.get("effort") or "", "branch": meta.get("branch") or "", "base": meta.get("base") or "",
                "wt": wt, "started": started, "elapsed_s": elapsed,
                "pid": int(act[0]["pid"]) if act else None, "stall_sec": meta.get("stall_sec"), "maxsec": meta.get("maxsec"),
                "changed_files": changed_files(wt, now) if act and not triage else None, "thread_id": sc["thread_id"], "turns": sc["turns"],
                "commands": sc["commands"], "commands_nonzero": sc["nonzero"], "last_reasoning": sc["last_reasoning"],
                "last_command": sc["last_command"], "last_kind": sc["last_kind"],
                "last_agent_message": sc["last_agent_message"], "tokens": dict(sc["usage"]) if sc["has_usage"] and usage is None else None,
                "usage": usage, "usage_subagents": subs,
                "exit": code, "updated": _iso(mt) if mt else "", "filtered": filtered_run(tdir)})
    fill_node_usage(out, now)
    save_ucache(uc)
    return out


def _thread_meta(path: str) -> Dict[str, Any]:
    try:
        with open(path, "rb") as f:
            first = f.readline(HEAD_LIMIT)
        return (json.loads(first).get("payload") or {}) if first.endswith(b"\n") else {}
    except (OSError, ValueError):
        return {}


def _thread_last_message(path: str, size: int) -> Tuple[str, str]:
    with open(path, "rb") as f:
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read()
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]
    cwd = ""
    msg = ""
    for line in reversed(lines):
        if not msg and (b'"task_complete"' in line or (b'"role":"assistant"' in line and b'"output_text"' in line)):
            try:
                p = json.loads(line).get("payload") or {}
            except ValueError:
                continue
            if p.get("type") == "task_complete":
                msg = first_line(str(p.get("last_agent_message") or ""), 200)
            elif p.get("role") == "assistant":
                msg = first_line(" ".join(str(x.get("text") or "") for x in p.get("content") or []
                                          if isinstance(x, dict) and x.get("type") == "output_text"), 200)
        elif not cwd and b'"type":"turn_context"' in line:
            try:
                cwd = str((json.loads(line).get("payload") or {}).get("cwd") or "")
            except ValueError:
                pass
        if msg and cwd:
            break
    return msg, cwd


def status_threads(now: float, run_ids: set) -> List[Dict[str, Any]]:
    cutoff = now - THREADS_RECENT_S
    floor = datetime.datetime.fromtimestamp(cutoff - 86400).strftime("%Y%m%d")
    found: List[Tuple[float, str, int]] = []
    try:
        years = sorted(os.listdir(SESSIONS_DIR))
        for y in years:
            for m in sorted(os.listdir(os.path.join(SESSIONS_DIR, y))):
                for d in sorted(os.listdir(os.path.join(SESSIONS_DIR, y, m))):
                    if y + m + d < floor:
                        continue
                    dd = os.path.join(SESSIONS_DIR, y, m, d)
                    for n in os.listdir(dd):
                        if n.startswith("rollout-") and n.endswith(".jsonl"):
                            s = os.stat(os.path.join(dd, n))
                            if s.st_mtime >= cutoff:
                                found.append((s.st_mtime, os.path.join(dd, n), s.st_size))
    except OSError:
        pass
    out: List[Dict[str, Any]] = []
    for mt, path, size in sorted(found, reverse=True):
        tid = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path)
        tid = tid.group(1) if tid else ""
        meta = _thread_meta(path)
        if tid in run_ids or meta.get("parent_thread_id") in run_ids or meta.get("session_id") in run_ids \
                or meta.get("thread_source") in ("subagent", "guardian_review"):
            continue
        try:
            msg, tcwd = _thread_last_message(path, size)
        except OSError:
            continue
        src = meta.get("source")
        kind = src if isinstance(src, str) else ""
        origin = str(meta.get("originator") or "")
        t: Dict[str, Any] = {"id": tid, "cwd": str(meta.get("cwd") or tcwd), "mtime": _iso(mt), "age_s": max(0, int(now - mt)),
                             "last_agent_message": msg}
        if origin or kind:
            t["source"] = "/".join(x for x in (origin, kind) if x)
        out.append(t)
    return out


NODE_RUNS_DIR = os.path.expanduser("~/.cache/node-check-runs")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def node_checks(now: float, session: Optional[str]) -> List[Dict[str, Any]]:
    """Live node-check records (waiting or running) written by node-check.py, for this session when given."""
    out: List[Dict[str, Any]] = []
    try:
        names = sorted(os.listdir(NODE_RUNS_DIR))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(NODE_RUNS_DIR, n), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        pid, started, deadline = d.get("pid"), d.get("started_at"), d.get("deadline")
        num = (int, float)
        if (d.get("state") not in ("waiting", "running") or not isinstance(pid, int) or isinstance(pid, bool)
                or not isinstance(started, num) or not isinstance(deadline, num)
                or not isinstance(d.get("cmd"), str) or not isinstance(d.get("head"), str)
                or not isinstance(d.get("worktree"), str) or not isinstance(d.get("claude_session"), str)):
            continue
        if now > deadline or not pid_alive(pid) or (session is not None and d["claude_session"] != session):
            continue
        d["elapsed_s"] = max(0, int(now - started))
        out.append(d)
    return out


def status_snapshot(active_only: bool = False, session: Optional[str] = None) -> Dict[str, Any]:
    now = time.time()
    uc = load_ucache()
    runs = status_runs(now, active_runs(), active_only, session, uc)
    limits = newest_limits(uc, node_limits(now))
    for w in ((limits or {}).get("weekly"), (limits or {}).get("five_hour")):
        if w and w.get("resets_at"):
            at = datetime.datetime.fromtimestamp(w["resets_at"])
            w["resets_label"] = at.strftime("%a %H:%M" if 0 <= w["resets_at"] - now < 7 * 86400 else "%d %b %H:%M")
    ids = {r["thread_id"] for r in runs if r["thread_id"]}
    return {"generated_at": _iso(now), "limits": limits, "quota": quota_summary(now), "runs": runs, "hosts": host_summaries(now),
            "node_checks": node_checks(now, session),
            "threads": [] if active_only or session is not None else status_threads(now, ids)}


def cmd_status(a: argparse.Namespace) -> None:
    trigger_host_refresh(time.time())
    snap = status_snapshot(a.active_only, a.session)
    if a.session is not None:
        del snap["threads"]
    if os.path.isfile(WAVE_TOOL):
        try:
            snap["waves"] = [{"id": w["id"], "repo": w.get("repo"), "state": w.get("state"), "base": w["base"], "opened_at": w["opened_at"],
                              "members": [m["branch"] for m in w["members"]], "pending": [p.get("item") for p in w.get("pending", [])]}
                             for w in wave_module().all_waves() if w.get("state") in ("open", "closed", "verified")]
        except Exception as e:  # noqa: BLE001 - status stays readable without wave state
            snap["waves_error"] = str(e)[:200]
    if a.json:
        print(json.dumps(snap, ensure_ascii=False))
        return
    for w in snap.get("waves", []):
        print("wave %s %s/%s base %s members %d pending %d" % (w["id"], w["repo"], w["state"], w["base"][:10], len(w["members"]), len(w["pending"])))
    for r in snap["runs"]:
        print("%-8s %s/%s %s %s %ds%s" % (r["state"], r["repo"], r["task"], r["model"], r["effort"], r["elapsed_s"],
                                         " FILTERED" if r["filtered"] else ""))
    for hs in snap.get("hosts", []):
        print("host %s %s%s%s" % (hs["name"], hs["state"], " %ds" % hs["age_s"] if hs["age_s"] is not None else "",
                                  "".join(" codex pid %d %s (not dispatched here)" % (o["pid"], o["etime"]) for o in hs["other_codex"])))
    for t in snap.get("threads", []):
        print("thread %s %ds %s %s" % (t["id"][:8], t["age_s"], os.path.basename(t["cwd"]), t["last_agent_message"][:80]))


# ---------------------------------------------------------------- commit

# Signs with the key the user named on 2026-11-15; the repository-configured key is in no reachable agent.
GIT_SIGNED = os.path.expanduser("~/.claude/tools/git-signed")


def check_signing(wt: str) -> str:
    fmt = git(wt, "config", "gpg.format").stdout.strip() or "openpgp"
    key = git(wt, "config", "user.signingkey").stdout.strip()
    if fmt != "ssh":
        return "%s key %s" % (fmt, key or "(default)")
    agent = sh(["ssh-add", "-l"])
    if agent.returncode or "SHA256:" not in agent.stdout:
        die("ssh-agent holds no keys, so signing would hang; next: ssh-add --apple-load-keychain "
            "(if that fails, the user runs: ssh-add --apple-use-keychain ~/.ssh/id_ed25519), then rerun")
    if not key:
        die("gpg.format=ssh but user.signingkey is unset in %s; next: set user.signingkey" % wt)
    if key.startswith("key::"):
        fp = sh(["ssh-keygen", "-lf", "-"], stdin=key[5:] + "\n")
    else:
        fp = sh(["ssh-keygen", "-lf", os.path.expanduser(key)])
    m = re.search(r"SHA256:\S+", fp.stdout)
    if not m:
        die("cannot fingerprint signing key %s (%s); next: check user.signingkey" % (key, trunc(fp.stderr)))
    if m.group(0) not in agent.stdout:
        die("signing key %s (%s) is not in ssh-agent; next: ssh-add --apple-load-keychain, then rerun" % (key, m.group(0)))
    return "ssh key %s" % m.group(0)


def commit_paths(wt: str, rev: str) -> List[str]:
    """Paths a commit changes against its first parent (all paths for a root commit)."""
    if git(wt, "rev-parse", "-q", "--verify", rev + "^1").returncode == 0:
        r = git(wt, "diff", "--name-only", "-z", "--no-renames", rev + "^1", rev)
    else:
        r = git(wt, "diff-tree", "-r", "--root", "--no-commit-id", "--name-only", "-z", rev)
    return [p for p in r.stdout.split("\0") if p]


def cmd_commit(a: argparse.Namespace) -> None:
    cfg, tdir, _ = task_paths(a.repo, a.task)
    meta = load_meta(tdir)
    if cfg["repo"] is None and meta.get("kind") == "triage":
        die("triage has no worktree to commit; next: read the report")
    cfg = task_config(a, cfg, meta)
    runs = active_runs()
    wt, src = resolve_wt(a, cfg, a.task, tdir, meta, runs_for(a.repo, a.task, runs))
    if src == "guessed from worktree name":
        die("no run-meta.json, so the worktree is only guessed from its name (%s); next: pass --wt %s or --branch BR"
            % (wt, shlex.quote(wt)))
    busy = runs_in_wt(runs, wt) if wt else []
    if busy:
        die("a run is still active in %s: %s; next: wait for the exit line, then report" % (wt, run_label(busy[0])))
    if not wt or not os.path.isdir(wt):
        die("worktree unknown or missing (%r); next: pass --wt PATH or --branch BR" % wt)
    rw = os.path.realpath(wt)
    br = git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if br == "HEAD":
        die("%s is on a detached HEAD; next: git -C %s switch -c <branch>" % (wt, shlex.quote(wt)))
    if meta.get("branch") and br != meta["branch"]:
        die("%s is on %s but the run used %s; next: git -C %s switch %s" % (wt, br, meta["branch"], shlex.quote(wt), meta["branch"]))
    ents = status_entries(wt)
    if ents is None:
        die("git status failed in %s; next: run git status there and fix the repo" % wt)
    unmerged = [p for xy, p, _ in ents if xy in UNMERGED]
    if unmerged:
        die("%d unmerged paths (%s); next: resolve them in %s, then rerun" % (len(unmerged), trunc(", ".join(unmerged[:4]), 80), wt))
    if (a.only or a.exclude) and git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        die("a merge is in progress, so the commit must take the whole index; next: drop --only/--exclude")
    signer = "git-signed (id_ed25519)" if os.access(GIT_SIGNED, os.X_OK) else check_signing(wt)
    ents, art = split_artifacts(cfg, ents)
    picked = []
    for xy, path, orig in ents:
        if a.only and not any(path == o or path.startswith(o.rstrip("/") + "/") for o in a.only):
            continue
        if a.exclude and any(path == x or path.startswith(x.rstrip("/") + "/") for x in a.exclude):
            continue
        fp = os.path.join(wt, path)
        if os.path.islink(fp) and not os.path.realpath(fp).startswith(rw + os.sep):
            die("%s is a symlink to %s outside the worktree; next: rerun with --exclude %s"
                % (path, os.path.realpath(fp), shlex.quote(path)))
        picked.append((xy, path, orig))
    if not picked:
        die("nothing to commit in %s (after --only/--exclude); next: report shows the status" % wt)
    env = dict(os.environ, GIT_LITERAL_PATHSPECS="1", GIT_TERMINAL_PROMPT="0")
    # A rename's old path is already gone from the index, so only the new path is added.
    paths = [path for _, path, _ in picked]
    r = sh(["git", "-C", wt, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"], env=env, stdin="\0".join(paths))
    if r.returncode:
        die("git add failed: %s; next: fix the path and rerun" % trunc(r.stderr))
    expected = set(paths) | {o for _, _, o in picked if o}
    r = sh(["git", "-C", wt, "diff", "--cached", "--name-only", "-z", "--no-renames"], env=env)
    extra = [p for p in r.stdout.split("\0") if p and p not in expected]
    if r.returncode or extra:
        die("the index also holds %d staged paths outside this commit (%s); next: git -C %s restore --staged -- %s, then rerun"
            % (len(extra), trunc(", ".join(extra[:4]), 80), shlex.quote(wt), " ".join(shlex.quote(p) for p in extra[:20])))
    args = [GIT_SIGNED if os.access(GIT_SIGNED, os.X_OK) else "git", "-C", wt, "commit", "-S"]
    for m in a.message:
        args += ["-m", m]
    for t in a.trailer or []:
        args += ["--trailer", t]
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=a.timeout)
    except subprocess.TimeoutExpired:
        die("git commit did not finish in %d s (signing prompt or slow hook); files stay staged; next: check ssh-add -l and rerun" % a.timeout)
    if r.returncode:
        tail = (r.stdout + r.stderr).strip().splitlines()[-12:]
        print("\n".join("  " + trunc(t, 180) for t in tail), file=sys.stderr)
        die("git commit failed (hook or signing); files stay staged; next: fix the cause above and rerun")
    sha = git(wt, "rev-parse", "--short", "HEAD").stdout.strip()
    gs = git(wt, "log", "-1", "--format=%G?").stdout.strip()
    raw = git(wt, "cat-file", "commit", "HEAD").stdout
    hdr = raw.split("\n\n", 1)[0]
    if "\ngpgsig " not in hdr and not hdr.startswith("gpgsig "):
        die("commit %s has NO signature; next: git -C %s commit --amend -S --no-edit" % (sha, shlex.quote(wt)))
    actual = commit_paths(wt, "HEAD")
    if art:
        print("skipped launcher artifacts: " + ", ".join(art))
    print("committed %s on %s: %d paths, signed (%s, %%G?=%s), worktree from %s" % (sha, br, len(actual), signer, gs, src))
    for xy, path, orig in picked[:8]:
        print("  %s %s%s" % (xy, path, " <- " + orig if orig else ""))
    if len(picked) > 8:
        print("  (+%d more)" % (len(picked) - 8))
    unexpected = [p for p in actual if p not in expected]
    if unexpected:
        print("!!! commit %s also holds %d paths that were not picked (%s); next: git -C %s show --stat HEAD"
              % (sha, len(unexpected), trunc(", ".join(unexpected[:4]), 80), shlex.quote(wt)))
    print("not pushed; push and the PR stay with the main session")


# ---------------------------------------------------------------- node hosts

HOSTS_PATH = os.environ.get("LOCAL_AGENTS_RUN_HOSTS_FILE") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "local-agents-run.hosts.json")
SIBLING_ROOT = "/Volumes/WORK/GitHub"
HOST_TTL_S = 60
HOST_STALE_S = 180
HOST_STAMP_S = 15
SSH_CONNECT_TIMEOUT_S = int(os.environ.get("LOCAL_AGENTS_RUN_SSH_CONNECT_TIMEOUT_S") or 12)  # plain configuration
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % SSH_CONNECT_TIMEOUT_S, "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
EXEC_CMD_RE = re.compile(r"^(?:\S*node\s+)?\S*codex\s+exec\s")
HOST_KEYS = ("ssh", "codex", "stall_watch", "path_prefix", "env", "work_root", "writable_roots", "max_runs", "os", "enabled", "note", "pi")


def load_hosts() -> Dict[str, Cfg]:
    """Host registry; an absent file means no hosts."""
    try:
        with open(HOSTS_PATH, encoding="utf-8") as f:
            entries = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        die("cannot load hosts %s: %s; next: restore a valid hosts file" % (HOSTS_PATH, e))
    try:
        if not isinstance(entries, dict):
            raise ValueError("expected an object of hosts")
        out: Dict[str, Cfg] = {}
        for name, h in entries.items():
            if not TASK_RE.fullmatch(name) or not isinstance(h, dict):
                raise ValueError("invalid host entry %r" % name)
            for k in h:
                if k not in HOST_KEYS:
                    raise ValueError("%s has unknown field %s" % (name, k))
            for k in ("ssh", "codex", "work_root"):
                if not isinstance(h.get(k), str) or not h[k]:
                    raise ValueError("%s.%s must be a non-empty string" % (name, k))
            if "pi" in h and (not isinstance(h["pi"], str) or not h["pi"]):
                raise ValueError("%s.pi must be a non-empty string" % name)
            h = dict(h)
            h.setdefault("stall_watch", "~/codex-work/codex-stall-watch.py")
            for k in ("path_prefix", "writable_roots"):
                h.setdefault(k, [])
                if not isinstance(h[k], list) or not all(isinstance(v, str) for v in h[k]):
                    raise ValueError("%s.%s must be an array of strings" % (name, k))
            h.setdefault("env", {})
            if not isinstance(h["env"], dict) or not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                                                         and isinstance(v, str) for k, v in h["env"].items()):
                raise ValueError("%s.env must map names to strings" % name)
            h.setdefault("os", "darwin")
            if h["os"] not in ("darwin", "linux"):
                raise ValueError("%s.os must be darwin or linux" % name)
            if not isinstance(h.setdefault("enabled", True), bool):
                raise ValueError("%s.enabled must be true or false" % name)
            if not isinstance(h.setdefault("note", ""), str):
                raise ValueError("%s.note must be a string" % name)
            h.setdefault("max_runs", 2)
            if not isinstance(h["max_runs"], int) or isinstance(h["max_runs"], bool) or h["max_runs"] < 1:
                raise ValueError("%s.max_runs must be a positive integer" % name)
            out[name] = h
        return out
    except ValueError as e:
        die("invalid hosts file %s: %s; next: fix it" % (HOSTS_PATH, e))


def enabled_hosts() -> Dict[str, Cfg]:
    """Hosts that status, refresh and limit polling include; a disabled host is refused for `run --host`."""
    return {n: h for n, h in load_hosts().items() if h.get("enabled", True)}


def host_cfg(name: str) -> Cfg:
    hosts = load_hosts()
    if name not in hosts:
        die("unknown host %r in %s; next: use one of %s" % (name, HOSTS_PATH, ", ".join(sorted(hosts)) or "(none configured)"))
    return hosts[name]


def ssh_run(h: Cfg, remote_cmd: str, stdin: Optional[bytes] = None, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run one command on a host; failures come back as a CompletedProcess, never an exception."""
    args = ["ssh"] + SSH_OPTS + [h["ssh"], remote_cmd]
    try:
        return subprocess.run(args, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 255, b"", b"ssh timed out after %d s" % timeout)
    except OSError as e:
        return subprocess.CompletedProcess(args, 127, b"", str(e).encode())


# A run writes its own folder: a link it leaves there would hand over another file of the node user, so no reader follows one.
PLAIN_PY = ("import errno,os,stat\n"
            "REFUSED=(errno.ELOOP,errno.ENOTDIR,errno.ENXIO,errno.EOPNOTSUPP)\n"
            "def plain(d,n):\n"
            " f=os.open(d,os.O_RDONLY)\n"
            " try:\n"
            "  for x in n.split('/'): g=os.open(x,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=f); os.close(f); f=g\n"
            "  if not stat.S_ISREG(os.fstat(f).st_mode): raise OSError(errno.ELOOP,'not a plain file')\n"
            " except OSError: os.close(f); raise\n"
            " return os.fdopen(f,'rb')\n")
READ_REFUSED = 3  # exit code of READ_PY for a link or anything else that is no plain file
READ_PY = PLAIN_PY + ("import sys\n"
                      "try: f=plain(sys.argv[1],sys.argv[2])\n"
                      "except OSError as e: print(e.strerror,file=sys.stderr); sys.exit(3 if e.errno in REFUSED else 1)\n"
                      "at,n=int(sys.argv[3]),int(sys.argv[4])\n"
                      "f.seek(max(0,os.fstat(f.fileno()).st_size+at) if at<0 else at)\n"
                      "while n:\n"
                      " b=f.read(min(n,1<<20)); n-=len(b); sys.stdout.buffer.write(b)\n"
                      " if not b: break\n")


def read_cmd(path: str, at: int = 0, n: int = 1 << 40) -> str:
    """Node command that prints up to n bytes of a file directly in a run folder, from byte `at` (negative: from the end)."""
    d, name = os.path.split(path)
    return "python3 -I -c %s %s %s %d %d" % (shlex.quote(READ_PY), shlex.quote(d), shlex.quote(name), at, n)


# Adds each run's exit line behind its RUN line. It starts reading when all RUN lines are there, so after every check for a live process:
# read before that check, a run that ends in between would look like one that died without a result.
EXIT_LINES = "python3 -I -c " + shlex.quote(PLAIN_PY + (
    "import re,sys\n"
    "for x in sys.stdin.buffer.read().splitlines():\n"
    " sys.stdout.buffer.write(x+b'\\n')\n"
    " if x[:4]!=b'RUN ': continue\n"
    " try: b=plain(x[4:],'exit-status').read(4096)\n"
    " except OSError: b=b''\n"
    " m=re.match(rb'local codex [^ \\n]* exit=[^\\n]*',b); sys.stdout.buffer.write(b'EXIT '+(m[0] if m else b'')+b'\\n')\n"))


def ssh_text(r: subprocess.CompletedProcess) -> str:
    return r.stdout.decode("utf-8", "replace") if isinstance(r.stdout, bytes) else str(r.stdout or "")


def ssh_err(r: subprocess.CompletedProcess) -> str:
    return trunc((r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else str(r.stderr or "")) or "rc=%s" % r.returncode, 200)


def remote_path(p: str, home: str) -> str:
    if p == "~" or p.startswith("~/"):
        p = home + p[1:]
    return p.replace("$HOME", home).replace("${HOME}", home)


def dq(v: str) -> str:
    """Double-quote for bash, leaving $ expansion on."""
    return '"' + re.sub(r'(["\\`])', r"\\\1", v) + '"'


def probe_script(h: Cfg, specs: List[Tuple[str, str]], scan: str = "", recorded_pids: Optional[Dict[str, Any]] = None) -> str:
    """Bash for a host: HOME, process list, and per-run state lines for (remote dir, repo dir) specs."""
    lines = ["export LC_ALL=C", 'echo "HOME $HOME"', 'echo "NOW $(date +%s)"',
             'probe() { d=$1; repo=$2; echo "RUN $d"',
             '  if [ ! -d "$d" ]; then',
             '    echo MISSING',
             '    if [ -n "$3" ] && pids=$(ps -A -o pid= 2>/dev/null) && [ -n "$pids" ]; then',
             '      alive=0; printf "%s\\n" "$pids" | grep -qE "^[[:space:]]*$3[[:space:]]*$" && alive=1',
             '      echo "PID $3"; echo "ALIVE $alive"',
             '    fi',
             '    return',
             '  fi',
             "  pid=$(head -n 1 \"$d/pid\" 2>/dev/null); case $pid in *[!0-9]*) pid=;; esac; alive=0",
             "  if [ -n \"$pid\" ] && ps -p \"$pid\" -o command= 2>/dev/null | grep -qF \"$d/run.sh\"; then alive=1; fi",
             "  echo \"ALIVE $alive\"; echo \"PID $pid\"",
             "  echo \"SIZE $(wc -c < \"$d/events.jsonl\" 2>/dev/null | tr -d ' ')\"",
             "  if [ $alive = 1 ] && [ -n \"$repo\" ]; then echo \"CHANGED $(git -C \"$d/src/$repo\" status --porcelain --ignore-submodules=dirty 2>/dev/null | wc -l | tr -d ' ')\"; fi",
             "}", "{ :"]
    for d, repo in specs:
        pid = (recorded_pids or {}).get(d)
        lines.append("probe %s %s %s" % (shlex.quote(d), shlex.quote(repo), str(pid) if type(pid) is int and pid > 0 else "''"))
    if scan:
        lines.append("for d in %s; do [ -f \"$d/pid\" ] || continue; probe \"${d%%/}\" '' | sed -n '1,3p'; done" % scan)
    lines.append("} | %s; [ \"${PIPESTATUS[1]}\" = 0 ] || exit 1" % EXIT_LINES)
    lines.append("echo PS")
    lines.append("ps -axww -o pid=,ppid=,etime=,command= 2>/dev/null | grep -E 'codex +exec ' | grep -v grep")
    lines.append("exit 0")
    return "\n".join(lines) + "\n"


def parse_probe(text: str) -> Dict[str, Any]:
    res: Dict[str, Any] = {"home": "", "now": 0, "runs": {}, "ps": []}
    cur: Optional[Dict[str, Any]] = None
    in_ps = False
    for ln in text.split("\n"):  # splitlines() would also split at a control character inside a value the run wrote
        if in_ps:
            m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$", ln)
            if m:
                res["ps"].append({"pid": m.group(1), "ppid": m.group(2), "etime": m.group(3), "command": m.group(4)})
            continue
        key, _, val = ln.partition(" ")
        if key == "HOME":
            res["home"] = val
        elif key == "NOW":
            res["now"] = int(val) if val.isdigit() else 0
        elif key == "PS":
            in_ps = True
        elif key == "RUN":
            cur = {"dir": val, "missing": False, "alive": False, "pid": "", "exit": "", "size": None, "changed": None}
            res["runs"][val] = cur
        elif cur is not None:
            if key == "MISSING":
                cur["missing"] = True
            elif key == "ALIVE":
                cur["alive"] = val.strip() == "1"
            elif key == "PID":
                cur["pid"] = val.strip()
            elif key == "EXIT":
                cur["exit"] = val.strip()
            elif key == "SIZE":
                cur["size"] = int(val) if val.strip().isdigit() else None
            elif key == "CHANGED":
                cur["changed"] = int(val) if val.strip().isdigit() else None
    return res


def foreign_codex(ps: List[Dict[str, str]], work_root: str) -> List[Dict[str, Any]]:
    """`codex exec` processes on a host that were not started by this tool (children of another exec are folded in)."""
    execs = [p for p in ps if EXEC_CMD_RE.match(p["command"])]
    pids = {p["pid"] for p in execs}
    out = []
    for p in execs:
        if p["ppid"] in pids or (work_root.rstrip("/") + "/") in p["command"]:
            continue
        cmd = p["command"]
        w = re.search(r" -C (\S+)", cmd)
        m = re.search(r" -m (\S+)", cmd)
        o = re.search(r" -o (\S+)", cmd)
        out.append({"pid": int(p["pid"]), "etime": p["etime"], "elapsed_s": _etime_s(p["etime"]), "cwd": w.group(1) if w else "",
                    "model": m.group(1) if m else "", "output": os.path.basename(o.group(1)) if o else ""})
    return out


def exit_of_line(line: str) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """(exit code, end epoch, dirty count) of a node exit line."""
    code = exit_code_of(line)
    e = re.search(r"(?<!\S)end=(\d+)", line)
    d = re.search(r"\bdirty=(\d+)", line)
    return code, int(e.group(1)) if e else None, int(d.group(1)) if d else None


HOST_PREAMBLE = (
    "Node override: this run is on build node {host}, not on the Mac. Your checkout is {src}; sibling repositories the task "
    "names are next to it in {parent} and are read-only reference. Paths under /Volumes in the rules above do not exist here, "
    "and the records store is not available: list new deferred findings in your final message. {checks}"
    "Still forbidden: booting a simulator, installing or launching an app, any hardware, and anything under ~/actions-runner "
    "or ~/demo-tests.\n")


WEB_HOST_PREAMBLE = (
    "Node override: this run is on build node {host}, not on the Mac. Your checkout is {src}. Paths under /Volumes and "
    "$HOME in the rules above do not exist here, and the records store is not available: the records-store rules "
    "are replaced by the files in {rdir}/inputs (the task text names them), and new deferred findings go in your final message. "
    "`origin/main` in your checkout is this run's base commit; use it for any prove-on-origin/main step. {checks}GitHub is not reachable. "
    "No browser runs here: leave Playwright and other browser checks to the check after collection. "
    "Still forbidden: anything under ~/actions-runner or ~/demo-tests.\n")
HOST_CHECKS = ("On this node `swift build`, `swift test`, `xcodebuild` for a simulator destination with CODE_SIGNING_ALLOWED=NO, `cargo` "
               "and `go` are allowed and expected for the changed package and its red proof; this replaces the rule that limits checks to light local runs. ")
HOST_CHECKS_REVIEW_FIRST = ("On this node `swift build`, `xcodebuild` builds for a simulator destination with CODE_SIGNING_ALLOWED=NO, `cargo build` "
                            "and `go build` are allowed for the changed package; run no test suite (`swift test`, `cargo test`, `go test` or any other): "
                            "tests run only after the pushed head's review passes. ")
WEB_HOST_CHECKS = ("The Python environment is ready (.venv/bin is first on PATH): run tests with `python -m pytest -q -o addopts= <paths>`. "
                   "A PostgreSQL server is running and TEST_PG_DSN points to it (TEST_PG_REQUIRED=1), so PostgreSQL tests are expected to run, not skip. ")
WEB_HOST_CHECKS_REVIEW_FIRST = ("The Python environment is ready (.venv/bin is first on PATH). Run no pytest or other test suite: tests run only "
                                "after the pushed head's review passes; check with `mypy --strict` on the changed files and the repository's static checks. ")
WEB_NC_ROOTS = ("~/node-check/cache",)
WEB_PY_SYNC = "uv sync --frozen --extra dev --extra structure --extra charts"
WEB_SYNC_FAIL_EXIT = 70


MERGE_CLAUSE = ("\nMerge dispatch: this run was launched with --merge-ref, the exception to the no-merge rule above. "
                "The harness already ran `git merge refs/codex/merge-target` in your checkout (output in {rdir}/merge.log): a clean merge is committed; "
                "conflicts are left in the working tree. Resolve conflicts by editing files, regenerate generated files and re-record hash pins once. "
                "Git metadata stays read-only, so run no git add or commit; never push.\n")


def host_prompt(cfg: Cfg, host: str, rdir: str, repo_dir: str, webapp: bool = False, merge: bool = False, review_first: bool = False) -> str:
    pre = os.path.join(cfg["home"], "preamble.txt")
    try:
        with open(pre, encoding="utf-8") as f:
            text = f.read().replace("TASKFILE", rdir + "/task.md")
    except OSError:
        die("host runs need %s (the preamble the launchers prepend); next: restore it" % pre)
    src = "%s/src/%s" % (rdir, repo_dir)
    tail = MERGE_CLAUSE.format(rdir=rdir) if merge else ""
    if webapp:
        checks = WEB_HOST_CHECKS_REVIEW_FIRST if review_first else WEB_HOST_CHECKS
        return text.rstrip("\n") + "\n\n" + WEB_HOST_PREAMBLE.format(host=host, src=src, rdir=rdir, checks=checks) + tail
    checks = HOST_CHECKS_REVIEW_FIRST if review_first else HOST_CHECKS
    return text.rstrip("\n") + "\n\n" + HOST_PREAMBLE.format(host=host, src=src, parent=rdir + "/src", checks=checks) + tail


def webapp_env_lines(task: str, src: str) -> List[str]:
    """run.sh lines giving an webapp node run the node-check Python and PostgreSQL environment, or ending the run."""
    status = ('echo "local codex %s exit=%d wt=%s dirty=0 end=$(date +%%s)" > "$D/exit-status.tmp" && mv "$D/exit-status.tmp" "$D/exit-status"'
              % (task, WEB_SYNC_FAIL_EXIT, src.replace("%", "%%")))
    return [
        'envfail() { echo "local-agents-run: environment setup failed ($1); Codex was not started; see $D/sync.log" >> "$D/stderr.log"; '
        'drop_database; : > "$D/events.jsonl"; ' + status + "; exit %d; }" % WEB_SYNC_FAIL_EXIT,
        'NC="$HOME/node-check"',
        'export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8  # postmaster refuses to start with LC_ALL unset on a zh_CN node',
        'MORE="$NC/tools/uvenv/bin:/opt/homebrew/bin:/opt/homebrew/opt/postgresql@16/bin"; export PATH="$MORE:$PATH"',
        'export UV_PYTHON=/opt/homebrew/bin/python3.13 UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR="$NC/cache/uv" '
        'TEST_PG_REQUIRED=1 PYTHONDONTWRITEBYTECODE=1',
        'mkdir -p "$NC/cache" || envfail "cannot create $NC/cache"',
        'if [ ! -x "$NC/tools/uvenv/bin/uv" ]; then /opt/homebrew/bin/python3.13 -m venv "$NC/tools/uvenv" && '
        '"$NC/tools/uvenv/bin/pip" install -q uv; fi >"$D/sync.log" 2>&1 || envfail "uv bootstrap"',
        '%s >>"$D/sync.log" 2>&1 || envfail "uv sync rc=$?"' % WEB_PY_SYNC,
        'TOOLS=%s:"$MORE:$TOOLS"' % shlex.quote(src + "/.venv/bin"),
        # The repository refuses to start PostgreSQL inside the Codex sandbox, so the server runs here and tests get its DSN.
        # The server runs outside the sandbox and obeys a superuser and its own folder, so the run gets a role without those rights and cannot write $PG.
        'rm -rf "$PG"; mkdir -p "${PG%/*}"; { initdb -D "$PG" -U codex --auth=trust -E UTF8 && postgres --single -D "$PG" postgres '
        '<<< "CREATE ROLE app_test LOGIN CREATEDB CREATEROLE" && echo "host all app_test 127.0.0.1/32 trust" > "$PG/pg_hba.conf"; } '
        '>>"$D/sync.log" 2>&1 || envfail "initdb"',
        # Hash start, then probe upward inside the range; a lost bind race retries the next port (3 starts at most).
        'off=$(( $(cksum <<< %s | cut -d" " -f1) %% %d )); n=0; starts=0; port=""' % (shlex.quote(task), PG_PORT_SPAN),
        'while [ -z "$port" ]; do\n'
        '  [ $n -ge %d ] && envfail "no free PostgreSQL port in %d-%d"\n'
        '  p=$(( %d + (off + n) %% %d )); n=$((n + 1))\n'
        '  nc -z 127.0.0.1 $p >/dev/null 2>&1 && continue\n'
        '  [ $starts -ge 3 ] && envfail "pg_ctl start failed 3 times (last port $p)"\n'
        '  starts=$((starts + 1))\n'
        '  if pg_ctl -D "$PG" -w -t 30 -l "$D/pg.log" -o "-p $p -h 127.0.0.1 -k \'\' -c fsync=off -c full_page_writes=off '
        '-c synchronous_commit=off -c max_connections=200" start >>"$D/sync.log" 2>&1; then port=$p; fi\n'
        'done' % (PG_PORT_SPAN, PG_PORT_BASE, PG_PORT_BASE + PG_PORT_SPAN - 1, PG_PORT_BASE, PG_PORT_SPAN),
        'createdb -h 127.0.0.1 -p $port -U app_test app_test >>"$D/sync.log" 2>&1 || envfail "createdb"',
        'export TEST_PG_DSN="postgresql+asyncpg://app_test@127.0.0.1:$port/app_test"',
    ]


def web_deps_lines(src: str) -> List[str]:
    """run.sh lines installing webui dependencies; no browser runs during a Codex run, so browser checks run after collection."""
    w = shlex.quote(src + "/webui")
    return [
        'export npm_config_cache="$NC/cache/npm"',
        '(cd %s && npm ci --ignore-scripts --no-audit --no-fund) >>"$D/sync.log" 2>&1 || envfail "npm ci rc=$?"' % w,
    ]


# Plain configuration: the programs run.sh itself uses, never the host's path_prefix. writable_roots must not cover one of these folders.
LAUNCHER_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
AT_REAL_PATH = "python3 -I -c 'import os,sys; sys.exit(os.path.realpath(sys.argv[1])!=sys.argv[1])'"  # shell command, takes a path
START_CHECK_PY = ("import json,os,sys\n"
                  "if os.path.realpath(sys.argv[2])!=sys.argv[2]: sys.exit('the control folder %s is not at its real path'%sys.argv[2])\n"
                  "for r in json.loads(sys.argv[1]):\n"
                  " a,b=[(p.rstrip('/')+'/').lower() for p in (r,sys.argv[2])]\n"
                  " if a.startswith(b) or b.startswith(a): sys.exit('the writable folder %s overlaps the control folder %s'%(r,sys.argv[2]))\n"
                  " if os.path.realpath(r)==r and not os.path.lexists(r): os.makedirs(r,exist_ok=True)\n"
                  " if os.path.realpath(r)!=r or not os.path.isdir(r): sys.exit('the writable folder %s is not a folder at its real path'%r)\n")
VERIFY_TIMEOUT_PY = ("import os,signal,subprocess,sys\n"
                     "p=subprocess.Popen(sys.argv[2:],start_new_session=True)\n"
                     "try:\n sys.exit(p.wait(timeout=int(sys.argv[1])))\n"
                     "except subprocess.TimeoutExpired:\n os.killpg(p.pid,signal.SIGKILL); sys.exit(124)\n")


def gate_dir(h: Cfg, home: str) -> str:
    """Control files of a gated verify; under work_root, which is not a sandbox writable root (only the run dir is)."""
    return remote_path(h["work_root"], home).rstrip("/") + "/.rdispatch"


def database_dir(h: Cfg, home: str, task: str) -> str:
    """Data folder of a run's PostgreSQL server, out of the run's reach like the control files beside it."""
    return "%s/%s.pg" % (gate_dir(h, home), task)


def verify_gate_lines(h: Cfg, a: argparse.Namespace, home: str, src: str) -> List[str]:
    """run.sh lines: after a clean Codex exit, wait for the dispatcher's go file, then run the verify script with the environment still up."""
    g = shlex.quote(gate_dir(h, home) + "/" + a.task)
    return [
        'if [ "$rc" = 0 ] && [ -f %s.verify.sh ] && [ ! -e %s.abort ]; then' % (g, g),
        '  : >| %s.wait; go=skip' % g,
        '  for _ in $(seq %d); do if [ -s %s.go ]; then go=$(head -c 16 %s.go); break; fi; [ -e %s.abort ] && break; sleep 1; done'
        % (a.verify_gate_sec, g, g, g),
        '  if [ "$go" = verify ]; then',
        '    rm -rf "$D/verify.log"; (cd %s && python3 -I -c %s %d /usr/bin/env PATH="$TOOLS" /bin/bash %s.verify.sh) > "$D/verify.log" 2>&1; '
        'echo $? >| %s.verify-rc.tmp && mv %s.verify-rc.tmp %s.verify-rc'
        % (shlex.quote(src), shlex.quote(VERIFY_TIMEOUT_PY), a.verify_timeout, g, g, g, g),
        '  else echo skip >| %s.verify-rc; fi' % g,
        'fi',
    ]


def run_script(h: Cfg, a: argparse.Namespace, home: str, rdir: str, repo_dir: str,
               child_env: Optional[Dict[str, str]] = None) -> str:
    """The detached launcher: exports, stall watchdog around codex, then the exit-status file."""
    src = "%s/src/%s" % (rdir, repo_dir)
    webapp = a.repo == "webapp"
    roots = [rdir] + [remote_path(r, home) for r in h["writable_roots"]]
    if webapp:
        roots += [remote_path(r, home) for r in WEB_NC_ROOTS]
    if h.get("os") == "linux":
        roots.append(rdir + "/src")  # a writable root is a mount there, and a mount cannot be moved away with the checkout in it
    watch = remote_path(h["stall_watch"], home)
    codex = remote_path(h["pi"] if getattr(a, "engine", "codex") == "pi" else h["codex"], home)
    L = ["#!/bin/bash", "set -uo pipefail", "D=%s" % shlex.quote(rdir)]
    L += ["export %s=%s" % (k, dq(remote_path(v, home))) for k, v in h["env"].items()]
    prefix = ":".join(remote_path(p, home) for p in h["path_prefix"])
    L += ["export PATH=%s" % dq((prefix + ":" if prefix else "") + "$PATH"), "TOOLS=$PATH; PATH=" + LAUNCHER_PATH]
    L += ['export TMPDIR="$D/tmp" GIT_TERMINAL_PROMPT=0 GH_TOKEN= GITHUB_TOKEN= RECORDS_ACTOR=%s' % shlex.quote("codex-" + a.task),
          "export GIT_CONFIG_COUNT=3 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false GIT_CONFIG_KEY_1=user.name "
          "GIT_CONFIG_VALUE_1=%s GIT_CONFIG_KEY_2=user.email GIT_CONFIG_VALUE_2=noreply@openai.com"
          % shlex.quote("codex (%s) via %s" % (a.model, a.host))]
    L.append("unset %s" % " ".join(CHILD_ENV_KEYS))  # never a node env's or an ssh-forwarded run id, parent or labels
    if child_env:  # parent = the dispatch run on this machine; the node's collector names the child run itself
        L.append("export " + " ".join("%s=%s" % (k, shlex.quote(v)) for k, v in sorted(child_env.items())))
    if webapp:  # PG is empty until the start check has passed: without a checked path nothing is stopped or deleted
        L += ["PG=", 'drop_database() { if [ -n "$PG" ]; then pg_ctl -D "$PG" -m fast stop >/dev/null 2>&1; rm -rf "$PG"; fi; }']
    # An earlier run may have left a link in place of a writable folder or on the way to it; this run would write where it leads.
    check = "%s %s %s" % (shlex.quote(START_CHECK_PY), shlex.quote(json.dumps([os.path.normpath(r) for r in roots])), shlex.quote(os.path.normpath(gate_dir(h, home))))
    L += ["mkdir -p \"$D/tmp\"", "cd %s" % shlex.quote(src),
          'if ! bad=$(python3 -I -c %s 2>&1); then' % check,
          '  echo "local-agents-run: $(tail -n 1 <<< "$bad"); nothing was started" > "$D/stderr.log"; : > "$D/events.jsonl"; rc=%d' % WEB_SYNC_FAIL_EXIT, "else"]
    web = webapp and bool(getattr(a, "web", False))
    if webapp:
        L += ["PG=" + shlex.quote(database_dir(h, home, a.task))] + webapp_env_lines(a.task, src)
    if web:
        L += web_deps_lines(src)
    L.append("python3 %s --events \"$D/events.jsonl\" --stall-sec %d -- %s exec --json -C %s -m %s -s workspace-write "
             "-c sandbox_workspace_write.network_access=true -c %s -c \"shell_environment_policy.set.PATH=$(python3 -I -c 'import json,sys; print(json.dumps(sys.argv[1]))' \"$TOOLS\")\" "
             "-c 'approval_policy=\"never\"' -c model_reasoning_effort=%s "
             "-o \"$D/last-message.md\" - < \"$D/prompt.txt\" > \"$D/events.jsonl\" 2> \"$D/stderr.log\""
             % (shlex.quote(watch), a.stall_sec or 1800, shlex.quote(codex), shlex.quote(src), shlex.quote(a.model),
                shlex.quote("sandbox_workspace_write.writable_roots=" + json.dumps(roots)), shlex.quote(a.effort)))
    # From here on the run folder holds what the run left: results are new files, never written through a link (noclobber).
    L += ["rc=$?", "fi", "set -C"]
    if getattr(a, "verify_file", None):
        L += verify_gate_lines(h, a, home, src)
    if webapp:
        L.append("drop_database")
    L += ["dirty=$(git -C %s status --short --ignore-submodules=dirty | wc -l | tr -d ' ')" % shlex.quote(src),
          "rm -rf \"$D/exit-status\"; echo \"local codex %s exit=$rc wt=%s dirty=$dirty end=$(date +%%s)\" > \"$D/exit-status\"" % (a.task, src)]
    # One group that ends the script: bash reads all of it before it runs any of it, so the run cannot add or change a line.
    return "\n".join([L[0], "{"] + L[1:] + ['exit "$rc"', "}"]) + "\n"


def make_bundle(repo_path: str, sha: str, out: str, tag: str, extra_sha: str = "") -> None:
    """Bundle the history of sha under a temporary ref refs/codex-local/<tag>, plus extra_sha under <tag>-merge; refs are deleted afterwards."""
    refs = ["refs/codex-local/" + tag] + (["refs/codex-local/%s-merge" % tag] if extra_sha else [])
    made: List[str] = []
    try:
        for ref, target in zip(refs, [sha, extra_sha]):
            if git(repo_path, "update-ref", ref, target).returncode:
                die("cannot create a temporary ref in %s; next: check the repository is writable" % repo_path)
            made.append(ref)
        r = git(repo_path, "bundle", "create", out, *refs, timeout=600)
        if r.returncode:
            die("git bundle failed for %s in %s: %s; next: fix the repository" % (sha, repo_path, trunc(r.stderr)))
    finally:
        for ref in made:
            git(repo_path, "update-ref", "-d", ref)


def parse_sibling(spec: str, repo_dir: str) -> Tuple[str, str, str]:
    name, sep, sha = spec.partition("@")
    if not sep or not TASK_RE.fullmatch(name) or not re.fullmatch(r"[0-9A-Za-z._/-]+", sha):
        die("--sibling %r must look like <dir-name>@<sha>; next: fix the flag" % spec)
    if name == repo_dir:
        die("--sibling %s is the task repository itself; next: drop it" % name)
    path = os.path.join(SIBLING_ROOT, name)
    if not os.path.isdir(path) or git(path, "rev-parse", "--git-dir").returncode:
        die("sibling %s is not a git repository; next: check the directory name" % path)
    r = git(path, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
    if r.returncode:
        die("sibling %s does not resolve %s; next: pass a commit of that repository" % (name, sha))
    return name, path, r.stdout.strip()


def tar_bytes(files: List[Tuple[str, bytes, int]]) -> bytes:
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, data, mode in files:
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def node_path_forms(cfg: Cfg, task: str, rdir: str) -> List[Tuple[str, str]]:
    """Local inputs and output directories of a host run mapped to their node paths, longest local form first."""
    forms = {os.path.join(home, task + suffix): rdir + node for home in {cfg["home"], os.path.realpath(cfg["home"])}
             for suffix, node in (("-inputs", "/inputs"), ("", "/node-files"))}
    return sorted(forms.items(), key=lambda kv: -len(kv[0]))


def ship_inputs(cfg: Cfg, task: str, text: str, rdir: str) -> Tuple[str, List[Tuple[str, bytes, int]]]:
    """The task text with its inputs and output directories rewritten to the node paths, and the inputs files to ship."""
    real = os.path.join(os.path.realpath(cfg["home"]), task + "-inputs")
    files: List[Tuple[str, bytes, int]] = []
    for root, _, names in os.walk(real):
        for n in sorted(names):
            p = os.path.join(root, n)
            with open(p, "rb") as f:
                files.append(("inputs/" + os.path.relpath(p, real).replace(os.sep, "/"), f.read(), 0o644))
    for form, node in node_path_forms(cfg, task, rdir):
        text = text.replace(form, node)
    return text, files


def node_unreadable_paths(cfg: Cfg, task: str, text: str) -> List[str]:
    """Paths under the local codex-local directory a host run's task text still names after the node rewrite; a node cannot read them."""
    shipped, _ = ship_inputs(cfg, task, text, "")
    homes = {cfg["home"].rstrip("/"), os.path.realpath(cfg["home"])}
    rx = re.compile(r"(?:%s)/[^\s`'\"<>)]*" % "|".join(re.escape(h) for h in sorted(homes, key=len, reverse=True)))
    return sorted(set(rx.findall(shipped)))


HOST_LOAD_WAIT_S = int(os.environ.get("CODEX_HOST_LOAD_WAIT_S") or 900)  # plain configuration: how long run --host waits for load or a slot
HOST_LOAD_POLL_S = int(os.environ.get("CODEX_HOST_LOAD_POLL_S") or 20)  # plain configuration
HOST_LOCK_EXTRA_S = 960  # plain configuration: a launch queued on the host lock outwaits the holder's wait, ship and start


def wait_for_host_load(name: str, h: Cfg, deadline: Optional[float] = None) -> None:
    """Block while the host's 1-minute load is at or above its core count; die naming the load after the deadline."""
    deadline = time.time() + HOST_LOAD_WAIT_S if deadline is None else deadline
    while True:
        r = ssh_run(h, "uptime; sysctl -n hw.ncpu 2>/dev/null || nproc", timeout=20)
        text = ssh_text(r) if r.returncode == 0 else ""
        m, c = re.search(r"load averages?: ([\d.]+)", text), re.search(r"^(\d+)\s*$", text, re.M)
        if not (m and c):
            return
        load, cores = float(m.group(1)), int(c.group(1))
        if load < cores:
            return
        if time.time() >= deadline:
            die("host %s load %.1f is at or above its %d cores after waiting %ds; next: retry later, pick another host, or raise CODEX_HOST_LOAD_WAIT_S"
                % (name, load, cores, HOST_LOAD_WAIT_S))
        print("host %s load %.1f >= %d cores; waiting (re-measure every %ds, up to %ds)" % (name, load, cores, HOST_LOAD_POLL_S, HOST_LOAD_WAIT_S), flush=True)
        time.sleep(HOST_LOAD_POLL_S)


def run_slot_class(meta: Dict[str, Any]) -> str:
    """'codex' for a Codex run, else the pi provider name (the model's '<provider>/' prefix)."""
    model = str(meta.get("model") or "")
    if (meta.get("engine") or ("pi" if "/" in model else "codex")) == "codex":
        return "codex"
    return model.split("/", 1)[0]


def live_slot_classes(host: str, live: List[str]) -> Dict[str, str]:
    """Slot class of each live remote run dir; a dir with no local run record counts as Codex."""
    metas = host_runs_local().get(host, [])
    by_dir = {m["remote_dir"].rstrip("/"): m for m in metas}
    by_task = {os.path.basename(m["remote_dir"].rstrip("/")): m for m in metas}
    out = {}
    for d in live:
        m = by_dir.get(d.rstrip("/")) or by_task.get(os.path.basename(d.rstrip("/")))
        out[d] = run_slot_class(m) if m else "codex"
    return out


def wait_for_free_slot(name: str, limit: int, count: Callable[[], Tuple[int, str]], deadline: float, label: str) -> None:
    """Block while the host runs `limit` runs of the launch's slot class; die naming them after the deadline."""
    while True:
        n, who = count()
        if n < limit:
            return
        if time.time() >= deadline:
            die("%d %s runs active on %s (limit %d) after waiting %ds: %s; next: retry later, pass --force, or raise CODEX_HOST_LOAD_WAIT_S"
                % (n, label, name, limit, HOST_LOAD_WAIT_S, who))
        print("host %s has %d of %d %s runs; waiting (re-check every %ds, up to %ds)" % (name, n, limit, label, HOST_LOAD_POLL_S, HOST_LOAD_WAIT_S),
              file=sys.stderr, flush=True)
        time.sleep(HOST_LOAD_POLL_S)


def cmd_run_host(a: argparse.Namespace, cfg: Cfg, tdir: str, rec_mod: Any, rec: Any, con: Any, text: str, disk: Optional[str],
                 tfile: str, rid: str, warns: List[str], kind: str, triage: bool) -> None:
    if triage or getattr(a, "android", False):
        die("--host runs fix tasks and webapp --web only; next: run triage and --android locally")
    h = host_cfg(a.host)
    if not h.get("enabled", True):
        die("host %s is disabled; next: set \"enabled\": true in %s, or pick another host" % (a.host, HOSTS_PATH))
    if getattr(a, "web", False) and h.get("os") == "linux":
        die("--web needs a darwin build node; next: pick a darwin host, or drop --web")
    wait_until = time.time() + HOST_LOAD_WAIT_S  # one budget for the load and the slot waits
    if not a.dry_run:
        wait_for_host_load(a.host, h, wait_until)
    repo_dir = os.path.basename(cfg["repo"])
    if os.path.exists(os.path.join(tdir, "events.jsonl")) or load_meta(tdir).get("host"):
        die("%s already holds a run; next: use a new task name such as %s-fix1" % (tdir, a.task))
    base_sha, requested_sha = resolve_start_sha(cfg["repo"], a.base, a.branch)
    merge_sha = resolve_run_base(cfg["repo"], a.merge_ref) if getattr(a, "merge_ref", None) else ""
    sibs = [parse_sibling(s, repo_dir) for s in getattr(a, "sibling", None) or []]
    wt = os.path.abspath(a.wt) if a.wt else wt_for(cfg, a.branch)
    if not os.path.isdir(wt):
        require_wt_parent(cfg, wt)
    wait = True if getattr(a, "wait", None) is None else a.wait
    poll = float(os.environ.get("LOCAL_AGENTS_RUN_POLL_S") or 20)
    gated: Dict[str, bytes] = {}
    for flag, name in (("verify_file", "verify.sh"), ("seed_patch", "seed.patch")):
        path = getattr(a, flag, None)
        if not path:
            continue
        if h.get("cloud") or h.get("local_shell"):
            die("--%s needs an ssh build node" % flag.replace("_", "-"))
        try:
            with open(path, "rb") as f:
                gated[name] = f.read()
        except OSError as e:
            die("cannot read --%s %s: %s" % (flag.replace("_", "-"), path, e))
    lock_path = SLOT_LOCK + "." + a.host
    with (contextlib.nullcontext() if a.dry_run else slot_lock(wait=HOST_LOAD_WAIT_S + HOST_LOCK_EXTRA_S, path=lock_path)):
        runs = active_runs()
        busy = runs_in_wt(runs, wt)
        if busy:
            die("a run is active in %s: %s; next: wait for its exit line" % (wt, run_label(busy[0])))
        if os.path.isdir(wt):
            ents = status_entries(wt)
            if ents and split_artifacts(cfg, ents)[0]:
                warns.append("worktree %s has uncommitted paths; report will refuse to apply the node patch there" % wt)
        for w in warns:
            print("warn: " + w)
        home = "/NODE_HOME"
        rdir_t = "%s/%s" % (remote_path(h["work_root"], home).rstrip("/"), a.task)
        if a.dry_run:
            print("dry-run: task %s -> %s on host %s, remote dir %s" % (rid, tfile, a.host, rdir_t))
            print("dry-run: bundles: %s@%s%s" % (repo_dir, base_sha[:12], "".join(", %s@%s" % (n, s[:12]) for n, _, s in sibs)))
            print("dry-run: branch %s at %s, local worktree %s; max %d runs; wait=%s" % (a.branch, base_sha[:12], wt, h["max_runs"], wait))
            print("dry-run: run.sh (NODE_HOME stands for the node user's home, read over ssh at run time):\n" + run_script(h, a, home, rdir_t, repo_dir))
            return
        scan = '"%s"/*/' % remote_path(h["work_root"], "$HOME").rstrip("/")
        probe = ssh_run(h, "bash -s", probe_script(h, [], scan=scan).encode(), timeout=30)
        if probe.returncode:
            die("cannot reach host %s (%s); next: ssh %s true" % (a.host, ssh_err(probe), h["ssh"]))
        info = parse_probe(ssh_text(probe))
        if not info["home"]:
            die("host %s returned no home directory; next: ssh %s 'echo $HOME'" % (a.host, h["ssh"]))
        home = info["home"]
        rdir = "%s/%s" % (remote_path(h["work_root"], home).rstrip("/"), a.task)
        pi = getattr(a, "engine", "codex") == "pi"
        slot_class = str(a.model).split("/", 1)[0] if pi else "codex"
        limit = getattr(a, "slot_limit", None) or h["max_runs"]

        def active() -> Tuple[int, str]:
            alive = [d for d, r in info["runs"].items() if r["alive"] and not r["exit"]]
            classes = live_slot_classes(a.host, alive)
            live = [d for d in alive if classes[d] == slot_class]
            other = [] if pi else foreign_codex(info["ps"], remote_path(h["work_root"], home))
            who = "; ".join([os.path.basename(d) for d in live] + ["pid %d (not dispatched here)" % o["pid"] for o in other])
            return len(live) + len(other), who

        if not a.force:
            first = [True]

            def count() -> Tuple[int, str]:
                nonlocal info
                if first[0]:
                    first[0] = False
                    return active()
                r = ssh_run(h, "bash -s", probe_script(h, [], scan=scan).encode(), timeout=30)
                if r.returncode == 0:
                    info = parse_probe(ssh_text(r))
                return active()
            wait_for_free_slot(a.host, limit, count, wait_until, slot_class if pi else "Codex")
        if rdir in info["runs"]:
            die("%s on %s already holds a run; next: use a new task name" % (rdir, a.host))
        rec_mod.render_task(rec)
        con.close()
        os.makedirs(tdir, exist_ok=True)
        hs = heads(cfg["repo"])
        with open(os.path.join(tdir, "refs-before.txt"), "w", encoding="utf-8") as f:
            f.write("".join("%s %s\n" % (k, v) for k, v in sorted(hs.items())))
        webapp = a.repo == "webapp"
        preamble = host_prompt(cfg, a.host, rdir, repo_dir, webapp, bool(merge_sha), repo_review_first(a.repo))
        gate = assemble_run_prompt(cfg, base_sha, tdir, rdir, preamble)
        prompt = gate[1] if gate else preamble
        dmeta = dispatch_meta(a)
        script = run_script(h, a, home, rdir, repo_dir, child_env=child_run_env(dmeta))
        require_stall_watch_text(script)
        import tempfile
        with tempfile.TemporaryDirectory(prefix="local-agents-run-bundles-") as tmp:
            shipped_text = text
            extra: List[Tuple[str, bytes, int]] = []
            if webapp:
                shipped_text, extra = ship_inputs(cfg, a.task, text, rdir)
            if gate:
                with open(os.path.join(tdir, STRUCTURE_RULES_LOG), "rb") as f:
                    extra.append((STRUCTURE_RULES_LOG, f.read(), 0o644))
            files = [("task.md", shipped_text.encode("utf-8"), 0o644), ("prompt.txt", prompt.encode("utf-8"), 0o644),
                     ("run.sh", script.encode("utf-8"), 0o755)] + extra + [(n, b, 0o644) for n, b in sorted(gated.items())]
            for name, path, sha in [(repo_dir, cfg["repo"], base_sha)] + [(n, p, s) for n, p, s in sibs]:
                out = os.path.join(tmp, name + ".bundle")
                make_bundle(path, sha, out, "%s-%s-%d" % (a.task, name, os.getpid()), merge_sha if name == repo_dir else "")
                with open(out, "rb") as bf:
                    files.append(("bundles/%s.bundle" % name, bf.read(), 0o644))
            r = ssh_run(h, 'if [ -e %s ]; then echo exists >&2; exit 3; fi; mkdir -p %s && tar -xf - -C %s'
                        % ((shlex.quote(rdir),) * 3), tar_bytes(files), timeout=600)
        if r.returncode:
            die("shipping to %s failed (%s); next: ssh %s and check %s" % (a.host, ssh_err(r), h["ssh"], rdir))
        started = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {"task": a.task, "repo": a.repo, "base": a.base, "base_sha": base_sha, "branch": a.branch, "wt": wt, "model": a.model,
                "engine": getattr(a, "engine", "codex"), "effort": a.effort, "mode": "web" if getattr(a, "web", False) else "", "stall_sec": a.stall_sec or 1800, "host": a.host, "remote_dir": rdir,
                "repo_dir": repo_dir, "pid": None, "siblings": ["%s@%s" % (n, s) for n, _, s in sibs],
                "cmd": "run --host %s" % a.host, "claude_session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
                "owner": run_owner(a), "started": started}
        meta.update(dmeta)
        if requested_sha != base_sha:
            meta["requested_base_sha"] = requested_sha
        if merge_sha:
            meta["merge_sha"] = merge_sha
        if gated:
            meta.update(gate_dir=gate_dir(h, home), run_sh_sha256=hashlib.sha256(script.encode("utf-8")).hexdigest(),
                        verify=bool(gated.get("verify.sh")), seeded=bool(gated.get("seed.patch")))
        if cfg.get("_generic"):
            meta.update(repo_path=cfg["repo"], kind=kind)
        save_meta(tdir, meta)
        for name, data in (("task.md", text), ("prompt.txt", prompt)):
            with open(os.path.join(tdir, name), "w", encoding="utf-8") as f:
                f.write(data)
        setup = ["set -eu", "cd %s" % shlex.quote(rdir), "mkdir -p src tmp"]
        for name, _, sha in [(repo_dir, None, base_sha)] + [(n, None, s) for n, _, s in sibs]:
            tag = "%s-%s-%d" % (a.task, name, os.getpid())
            d = "src/" + shlex.quote(name)
            setup += ["git init -q %s" % d,
                      "git -C %s fetch -q ../../bundles/%s.bundle refs/codex-local/%s:refs/codex-local/base"
                      % (d, shlex.quote(name), tag)]
            if name == repo_dir:
                setup.append("git -C %s checkout -q -b %s %s" % (d, shlex.quote(a.branch), sha))
                if "seed.patch" in gated:
                    setup.append("git -C %s apply --binary \"$PWD/seed.patch\"" % d)
                if webapp:
                    setup.append("git -C %s update-ref refs/remotes/origin/main %s" % (d, sha))
                if merge_sha:
                    setup.append("git -C %s fetch -q ../../bundles/%s.bundle refs/codex-local/%s-merge:refs/codex/merge-target"
                                 % (d, shlex.quote(name), tag))
                    setup.append("git -C %s -c user.name=codex -c user.email=codex@localhost -c commit.gpgsign=false merge --no-edit "
                                 "refs/codex/merge-target > merge.log 2>&1 || git -C %s rev-parse -q --verify MERGE_HEAD >/dev/null "
                                 "|| { cat merge.log >&2; exit 1; }" % (d, d))
            else:
                setup.append("git -c advice.detachedHead=false -C %s checkout -q --detach %s" % (d, sha))
        if "verify.sh" in gated:
            g = shlex.quote(gate_dir(h, home))
            t = shlex.quote(gate_dir(h, home) + "/" + a.task)
            setup += [AT_REAL_PATH + " %s || { echo 'the control folder is not at its real path' >&2; exit 1; }" % g,
                      "mkdir -p %s" % g, "rm -f %s.go %s.wait %s.abort %s.verify-rc" % (t, t, t, t),
                      "mv verify.sh %s.verify.sh" % t, "chmod 0444 %s.verify.sh" % t]
        setup += ["nohup python3 -c 'import os; os.setsid(); os.execvp(\"bash\", [\"bash\", \"%s/run.sh\"])' >/dev/null 2>&1 </dev/null &" % rdir,
                  "echo $! > pid", "echo PID $!"]
        r = ssh_run(h, "bash -s", ("\n".join(setup) + "\n").encode(), timeout=300)
        pid = re.search(r"^PID (\d+)$", ssh_text(r), re.M)
        if r.returncode or not pid:
            if rdir.startswith(remote_path(h["work_root"], home).rstrip("/") + "/") and a.task:
                ssh_run(h, "rm -rf %s" % shlex.quote(rdir), timeout=60)
            with contextlib.suppress(OSError):
                os.remove(os.path.join(tdir, "run-meta.json"))
            die("starting the run on %s failed (%s); next: fix the cause and rerun" % (a.host, ssh_err(r) if r.returncode else ssh_text(r)))
        meta["pid"] = int(pid.group(1))
        save_meta(tdir, meta)
        report_run("start", meta, state="running")
        wave_join(a, tdir, meta)
    log = os.path.join(tdir, "launch.log")
    print("start %s: %s %s on %s, host %s pid %s, remote dir %s, log %s" % (a.task, a.model, a.effort, a.branch, a.host, pid.group(1), rdir, log))
    sys.stdout.flush()
    if not wait:
        print("running on %s; next: local-agents-run.py status, then report %s --repo %s" % (a.host, a.task, a.repo))
        return
    lost = 0
    grace = 0
    line = ""
    while True:
        time.sleep(poll)
        r = ssh_run(h, "bash -s", probe_script(h, [(rdir, repo_dir)]).encode(), timeout=30)
        if r.returncode:
            lost += 1
            if lost >= 8:
                die("lost contact with %s (%s); the run continues there; next: local-agents-run.py report %s --repo %s when it is back"
                    % (a.host, ssh_err(r), a.task, a.repo))
            continue
        lost = 0
        st = parse_probe(ssh_text(r))["runs"].get(rdir, {})
        if st.get("exit"):
            line = st["exit"]
            break
        if not st.get("alive"):
            grace += 1
            if grace >= 2:
                line = "local codex %s exit=1 wt=%s dirty=? (the node process ended without an exit-status file)" % (a.task, wt)
                break
    line = re.sub(r" wt=\S+", lambda _m: " wt=" + wt, line, count=1)
    report_run("end", meta, state=ended_state(line))
    with open(log, "a", encoding="utf-8") as lf:
        lf.write(line + "\n")
    print(line)
    print("next: local-agents-run.py report %s --repo %s" % (a.task, a.repo))
    sys.exit(exit_code_of(line) or 0)


def require_stall_watch_text(body: str) -> None:
    if "codex-stall-watch.py" not in body:
        die("the generated node launcher does not contain codex-stall-watch.py; "
            "next: set stall_watch in %s" % HOSTS_PATH)


def fetch_remote(h: Cfg, path: str, dest: str, required: bool = True) -> bool:
    r = ssh_run(h, read_cmd(path), timeout=300)
    if r.returncode:
        if r.returncode == READ_REFUSED:  # another try would end the same way
            print("warn: %s on %s was not read: %s" % (path, h["ssh"], ssh_err(r)), file=sys.stderr)
        elif required:
            die("cannot fetch %s from %s (%s); next: retry report" % (path, h["ssh"], ssh_err(r)))
        return False
    tmp = dest + ".tmp"
    with open(tmp, "wb") as f:
        f.write(r.stdout)
    os.replace(tmp, dest)
    return True


def host_sync(a: argparse.Namespace, cfg: Cfg, tdir: str, meta: Dict[str, Any]) -> List[Dict[str, str]]:
    """Fetch a node run's files and, once it has exited, apply its patch to the local worktree; returns a synthetic running entry."""
    h = host_cfg(meta["host"])
    rdir, repo_dir = meta["remote_dir"], meta.get("repo_dir") or os.path.basename(cfg["repo"])
    r = ssh_run(h, "bash -s", probe_script(h, [(rdir, repo_dir)]).encode(), timeout=30)
    if r.returncode:
        die("cannot reach host %s (%s); next: retry report when it is back" % (meta["host"], ssh_err(r)))
    st = parse_probe(ssh_text(r))["runs"].get(rdir)
    if not st or st["missing"]:
        die("remote dir %s is gone on %s; next: the run cannot be reported" % (rdir, meta["host"]))
    for name, req in (("events.jsonl", True), ("last-message.md", False), ("stderr.log", False)):
        fetch_remote(h, "%s/%s" % (rdir, name), os.path.join(tdir, name), req)
    if not st["exit"]:
        if st["alive"]:
            started = meta.get("started") or ""
            try:
                age = max(0, int(time.time() - calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))))
            except ValueError:
                age = 0
            return [{"pid": str(st["pid"]), "etime": "%d:%02d:%02d" % (age // 3600, age % 3600 // 60, age % 60), "repo": a.repo,
                     "task": a.task, "wt": meta.get("wt", ""), "model": meta.get("model", "?"), "dir": tdir, "phase": "codex"}]
        st["exit"] = "local codex %s exit=1 wt=%s dirty=? (the node process ended without an exit-status file)" % (a.task, meta.get("wt", ""))
    wt = meta.get("wt") or ""
    line = re.sub(r" wt=\S+", lambda _m: " wt=" + wt, st["exit"], count=1)
    log = os.path.join(tdir, "launch.log")
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            have = ("local codex %s exit=" % a.task) in f.read()
    except OSError:
        have = False
    if not have:
        with open(log, "a", encoding="utf-8") as lf:
            lf.write(line + "\n")
    apply_node_patch(h, a, cfg, tdir, meta, rdir, repo_dir, wt)
    return []


def require_wt_parent(cfg: Cfg, wt: str) -> None:
    """Refuse a new worktree whose parent directory is missing, except the configured worktree root itself.

    A --wt that repeats the root (<root>/Volumes/.../<root>/x) otherwise leaves a stray directory chain under the root."""
    parent = os.path.dirname(os.path.abspath(wt))
    if os.path.isdir(parent):
        return
    if cfg.get("wt_parent") and parent == os.path.abspath(cfg["wt_parent"]):
        os.makedirs(parent, exist_ok=True)
        return
    die("the parent of worktree %s does not exist; next: pass --wt an existing worktree or a new path directly under %s"
        % (wt, cfg.get("wt_parent")))


def apply_node_patch(h: Cfg, a: argparse.Namespace, cfg: Cfg, tdir: str, meta: Dict[str, Any], rdir: str, repo_dir: str, wt: str) -> None:
    pfile = os.path.join(tdir, "node.patch")
    src = "%s/src/%s" % (rdir, repo_dir)
    base = meta.get("base_sha") or meta.get("base")
    r = node_diff(h, src, base)
    if r.returncode:
        die("cannot read the node checkout's changes (%s); next: retry report" % ssh_err(r))
    patch = r.stdout
    digest = hashlib.sha256(patch).hexdigest()
    with open(pfile, "wb") as f:
        f.write(patch)
    expect = getattr(a, "expect_sha256", None)
    if expect and digest != expect:
        die("the node patch (sha256 %s) differs from the verified one (%s); nothing applied; saved: %s" % (digest[:12], expect[:12], pfile))
    if meta.get("patch_applied") == digest:
        return
    if not patch.strip():
        meta["patch_applied"] = digest
        save_meta(tdir, meta)
        return
    if not wt:
        die("no local worktree known; next: pass --wt <path>, a clean checkout at %s" % base)
    if not os.path.isdir(wt):
        require_wt_parent(cfg, wt)
        if git(cfg["repo"], "show-ref", "--verify", "--quiet", "refs/heads/" + meta["branch"]).returncode == 0:
            r2 = git(cfg["repo"], "worktree", "add", "-q", wt, meta["branch"])
        else:
            r2 = git(cfg["repo"], "worktree", "add", "-q", "-b", meta["branch"], wt, base)
        if r2.returncode:
            die("cannot create worktree %s: %s; next: create it at %s and rerun report --wt" % (wt, trunc(r2.stderr), base))
    head = git(wt, "rev-parse", "HEAD").stdout.strip()
    if head != base and git(wt, "merge-base", "--is-ancestor", base, head).returncode:
        die("worktree %s is at %s, which does not descend from the run's base %s; the node patch was saved to %s; next: check out "
            "the base or a descendant there (or use a new worktree with --wt), then rerun report" % (wt, head[:12], base[:12], pfile))
    ents = status_entries(wt)
    dirty = split_artifacts(cfg, ents)[0] if ents else []
    if ents is None or dirty:
        die("worktree %s is not clean (%d changed paths, e.g. %s); the node patch was saved to %s and is not applied; next: "
            "commit or discard those changes, then rerun report" % (wt, len(dirty), trunc(", ".join(p for _, p, _ in dirty[:3]), 80), pfile))
    way = ["--binary"] if head == base else ["--binary", "--3way"]
    chk = git(wt, "apply", "--check", *way, pfile)
    if chk.returncode:
        die("the node patch does not apply to %s (HEAD %s): %s; the worktree is unchanged and the patch kept at %s"
            % (wt, head[:12], trunc(chk.stderr), pfile))
    ap = git(wt, "apply", *way, pfile)
    if ap.returncode:
        git(wt, "reset", "-q", "--hard", head)
        die("git apply failed in %s: %s; the worktree was reset and the patch kept at %s" % (wt, trunc(ap.stderr), pfile))
    if "--3way" in way:
        git(wt, "reset", "-q")
    target = meta.get("merge_sha")
    if target and git(wt, "merge-base", "--is-ancestor", target, head).returncode == 1:
        # The node merged target: leave the worktree mid-merge so the next commit records it as a parent.
        for name, text in (("MERGE_HEAD", target), ("MERGE_MSG", "Merge %s" % target)):
            gp = git(wt, "rev-parse", "--git-path", name)
            try:
                if gp.returncode or not gp.stdout.strip():
                    raise OSError(trunc(gp.stderr) or "no git path")
                with open(os.path.join(wt, gp.stdout.strip()), "w", encoding="utf-8") as f:
                    f.write(text + "\n")
            except OSError as e:
                print("warn: %s not written in %s (%s); the next commit will not record %s as a parent" % (name, wt, e, target[:12]), file=sys.stderr)
                break
    meta["patch_applied"] = digest
    save_meta(tdir, meta)
    print("applied node patch %s to %s" % (pfile, wt))


def save_meta(tdir: str, meta: Dict[str, Any]) -> None:
    tmp = os.path.join(tdir, "run-meta.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(tdir, "run-meta.json"))


INFLIGHT_EVENTS = os.environ.get("INFLIGHT_EVENTS_DIR") or os.path.expanduser("~/.cache/inflight/events")


COLLECTOR_URL = "http://127.0.0.1:4777"  # agent-collector daemon on this machine; AGENT_COLLECTOR_URL overrides
CHILD_ENV_KEYS = ("AGENT_RUN_ID", "AGENT_PARENT_RUN_ID", "AGENT_LABELS")  # the dispatching session's own; a child never inherits them
LABEL_BAD_RE = re.compile(r"[^A-Za-z0-9_.:/@+-]")
RUN_ID_RE = re.compile(r"^[!-~]{1,512}$")  # printable ASCII, no spaces


def run_id_part(s: str) -> str:
    return s.replace("%", "%25").replace(":", "%3A")


def collector_run_id(source: str, session_id: str, host: Optional[str] = None) -> str:
    """The run id agent-collector builds: escape(source):escape(host):escape(session_id); host defaults to the collector's default."""
    host = socket.gethostname().split(".")[0] if host is None else host
    return ":".join(run_id_part(p) for p in (source, host, session_id))


def dispatch_run_id(dispatch_id: str) -> str:
    """This dispatch's run id: asked from the local collector (0.5 s), else computed with the collector's rule."""
    try:
        import urllib.parse
        import urllib.request
        base = (os.environ.get("AGENT_COLLECTOR_URL") or COLLECTOR_URL).rstrip("/")
        url = base + "/v1/run-id?" + urllib.parse.urlencode({"source": "dispatch", "session_id": dispatch_id})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=0.5) as r:
            rid = json.loads(r.read(65536).decode("utf-8")).get("run_id")
        # a malformed answer (control characters, another dispatch's id) must not reach Popen or run.sh
        if isinstance(rid, str) and RUN_ID_RE.match(rid) and rid.startswith("dispatch:") and rid.endswith(":" + run_id_part(dispatch_id)):
            return rid
    except Exception:
        pass
    return collector_run_id("dispatch", dispatch_id)


def dispatch_labels(engine: Any, effort: Any, task: Any) -> str:
    """AGENT_LABELS for the child: engine, effort and task, each value cut to the collector's value pattern."""
    parts = []
    for k, v in (("engine", engine), ("effort", effort), ("task", task)):
        v = LABEL_BAD_RE.sub("-", "" if v is None else str(v))[:32]
        if v:
            parts.append("%s=%s" % (k, v))
    return ",".join(parts)


def dispatch_meta(a: argparse.Namespace) -> Dict[str, str]:
    """run-meta fields that link this dispatch on an agent-collector board; later report_run calls reuse them."""
    return {"dispatch_id": uuid.uuid4().hex, "parent_run_id": os.environ.get("AGENT_RUN_ID", ""),
            "labels": dispatch_labels(getattr(a, "engine", "codex"), getattr(a, "effort", ""), getattr(a, "task", ""))}


def child_run_env(meta: Dict[str, Any]) -> Dict[str, str]:
    """AGENT_PARENT_RUN_ID (the dispatch run) and AGENT_LABELS for the dispatched agent; empty on any failure."""
    out: Dict[str, str] = {}
    try:
        if meta.get("dispatch_id"):
            out["AGENT_PARENT_RUN_ID"] = dispatch_run_id(meta["dispatch_id"])
        if meta.get("labels"):
            out["AGENT_LABELS"] = meta["labels"]
    except Exception:
        pass
    return out


def launch_env(env_add: Dict[str, str], meta: Dict[str, Any]) -> Dict[str, str]:
    """Environment of a local launch: ours minus the dispatching session's run ids and labels, plus env_add and the child link."""
    env = {k: v for k, v in os.environ.items() if k not in CHILD_ENV_KEYS}
    env.update(env_add)
    env.update(child_run_env(meta))
    return env


def report_run(kind: str, meta: Dict[str, Any], **fields: Any) -> None:
    """Hand a run's start or end to the inflight board's uploader; never fails or delays the dispatch."""
    try:
        at = datetime.datetime.now(datetime.timezone.utc)
        run = {k: meta.get(k) for k in ("repo", "task", "branch", "wt", "model", "engine", "effort", "base", "host", "remote_dir", "pid", "started")}
        run.update({k: meta[k] for k in ("dispatch_id", "claude_session", "parent_run_id", "labels") if meta.get(k)})
        if kind == "end" and "elapsed_s" not in fields:
            with contextlib.suppress(ValueError):
                fields["elapsed_s"] = int(at.timestamp()) - calendar.timegm(time.strptime(meta.get("started") or "", "%Y-%m-%dT%H:%M:%SZ"))
        run.update(fields, updated=at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        os.makedirs(INFLIGHT_EVENTS, mode=0o700, exist_ok=True)
        name = "%s-%s-%s-%d" % (at.strftime("%Y%m%dT%H%M%S%f"), kind, meta.get("task") or "run", os.getpid())
        tmp = os.path.join(INFLIGHT_EVENTS, "." + name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"kind": kind, "at": at.isoformat(timespec="milliseconds"), "run": run}, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(INFLIGHT_EVENTS, name + ".json"))
    except Exception:
        pass


def ended_state(line: str) -> str:
    return "done" if exit_code_of(line) == 0 else "failed"


# ---- host status cache

def host_cache_path() -> str:
    return os.path.join(STATUS_CACHE, "hosts.json")


def load_host_cache() -> Dict[str, Any]:
    try:
        with open(host_cache_path(), encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("v") == 1 and isinstance(c.get("hosts"), dict):
            return c
    except (OSError, ValueError):
        pass
    return {"v": 1, "hosts": {}}


def save_host_cache(c: Dict[str, Any]) -> None:
    os.makedirs(STATUS_CACHE, exist_ok=True)
    tmp = "%s.%d.tmp" % (host_cache_path(), os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f)
    os.replace(tmp, host_cache_path())


def host_runs_local() -> Dict[str, List[Dict[str, Any]]]:
    """Node runs recorded under the registry homes, by host name, skipping runs whose exit line is already local."""
    now = time.time()
    by_host: Dict[str, List[Dict[str, Any]]] = {}
    for repo, cfg in REPOS.items():
        try:
            names = os.listdir(cfg["home"])
        except OSError:
            continue
        for task in names:
            tdir = os.path.join(cfg["home"], task)
            if not TASK_RE.match(task) or PREV_RE.search(task) or not os.path.isfile(os.path.join(tdir, "run-meta.json")):
                continue
            meta = load_meta(tdir)
            if not meta.get("host") or not meta.get("remote_dir") or meta.get("remote_cleaned"):
                continue
            try:
                age = now - calendar.timegm(time.strptime(meta.get("started", ""), "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                age = 0
            if age > 3 * 86400 or exit_line(cfg, task, tdir, since=started_epoch(meta)):
                continue
            by_host.setdefault(meta["host"], []).append(dict(meta, _tdir=tdir, _repo=repo))
    return by_host


def mirror_path(host: str, rdir: str) -> str:
    return os.path.join(STATUS_CACHE, "hostevents", hashlib.sha1(("%s:%s" % (host, rdir)).encode("utf-8")).hexdigest()[:24] + ".jsonl")


def same_run_ended(cached: Dict[str, Any], pid: Any) -> bool:
    """True when the cache already holds the exit of this pid's run (a reused task name reuses the remote dir)."""
    return bool(cached.get("exit")) and (not pid or not cached.get("pid") or str(cached["pid"]) == str(pid))


def refresh_hosts() -> None:
    """Poll every configured host once (one ssh each, plus an events tail per live run) and rewrite the host cache."""
    hosts = enabled_hosts()
    os.makedirs(STATUS_CACHE, exist_ok=True)
    lock = os.open(os.path.join(STATUS_CACHE, "hosts.lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    try:
        cache = load_host_cache()
        runs = host_runs_local()
        for name, h in hosts.items():
            now = time.time()
            ent = cache["hosts"].setdefault(name, {"runs": {}, "other": []})
            ent["attempt_at"] = now
            mine = runs.get(name, [])
            # Live beside an exit line: it ended after its live check, so its last events are still to be read.
            specs = [(m["remote_dir"], m.get("repo_dir") or "") for m in mine for seen in [ent["runs"].get(m["remote_dir"]) or {}]
                     if seen.get("alive") or not same_run_ended(seen, m.get("pid"))]
            pids = {m["remote_dir"]: m.get("pid") for m in mine}
            r = ssh_run(h, "bash -s", probe_script(h, specs, recorded_pids=pids).encode(), timeout=20)
            if r.returncode:
                ent.update(ok=False, error=ssh_err(r))
                save_host_cache(cache)
                continue
            info = parse_probe(ssh_text(r))
            work = remote_path(h["work_root"], info["home"] or "")
            ent.update(ok=True, error="", checked_at=now, other=foreign_codex(info["ps"], work))
            for d, st in info["runs"].items():
                previous = ent["runs"].get(d) or {}
                # A run dispatched without --wait has no process left to report its end; the first poll that sees it does.
                if st["exit"] and not same_run_ended(previous, st["pid"]):
                    for m in mine:
                        if m["remote_dir"] == d:
                            report_run("end", m, state=ended_state(st["exit"]))
                ent["runs"][d] = {"alive": st["alive"], "pid": st["pid"], "exit": st["exit"], "size": st["size"],
                                  "changed": st["changed"], "missing": st["missing"], "seen_at": now,
                                  "last_alive_at": now if st["alive"] else previous.get("last_alive_at") or
                                  (previous.get("seen_at") if previous.get("alive") else None)}
                if st["size"]:
                    mirror_events(h, name, d, st["size"])
            save_host_cache(cache)
    finally:
        os.close(lock)


def mirror_events(h: Cfg, host: str, rdir: str, size: int) -> None:
    path = mirror_path(host, rdir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    have = os.path.getsize(path) if os.path.exists(path) else 0
    if have > size:
        os.remove(path)
        have = 0
    if have == size:
        return
    r = ssh_run(h, read_cmd(rdir + "/events.jsonl", have, 8388608), timeout=30)
    if r.returncode == 0 and r.stdout:
        with open(path, "ab") as f:
            f.write(r.stdout)


def trigger_host_refresh(now: float) -> None:
    """Start a detached refresh when any host's cache is older than HOST_TTL_S; never waits for ssh."""
    hosts = enabled_hosts()
    if not hosts:
        return
    cache = load_host_cache()
    if all(now - float((cache["hosts"].get(n) or {}).get("attempt_at") or 0) < HOST_TTL_S for n in hosts):
        return
    stamp = os.path.join(STATUS_CACHE, "hosts-refresh.stamp")
    try:
        if now - os.path.getmtime(stamp) < HOST_STAMP_S:
            return
    except OSError:
        pass
    try:
        os.makedirs(STATUS_CACHE, exist_ok=True)
        with open(stamp, "w") as f:
            f.write(str(int(now)))
        subprocess.Popen([sys.executable, os.path.realpath(__file__), "hosts-refresh"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def host_summaries(now: float) -> List[Dict[str, Any]]:
    cache = load_host_cache()
    out = []
    for name in enabled_hosts():
        ent = cache["hosts"].get(name) or {}
        checked = float(ent.get("checked_at") or 0)
        if not checked:
            state = "unreachable" if ent.get("attempt_at") and ent.get("error") else "unknown"
        elif not ent.get("ok"):
            state = "unreachable"
        elif now - checked > HOST_STALE_S:
            state = "stale"
        else:
            state = "ok"
        out.append({"name": name, "state": state, "checked_at": _iso(checked) if checked else "",
                    "age_s": int(now - checked) if checked else None, "error": ent.get("error") or "",
                    "other_codex": ent.get("other") or []})
    return out


def run_status_state(state: str, meta: Cfg) -> str:
    """Status word of a run: cancelled wins, and a done run whose result was taken reads collected."""
    if meta.get("cancelled"):
        return "cancelled"
    if state == "done":
        digest = meta.get("patch_applied")
        taken = bool(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)) if meta.get("host") else meta.get("reported") is True
        return "collected" if taken else state
    return state


def host_status_entry(repo: str, task: str, cfg: Cfg, tdir: str, meta: Dict[str, Any], now: float, active_only: bool,
                      session: Optional[str], summaries: Dict[str, Dict[str, Any]], cache: Dict[str, Any],
                      memo: Dict[str, Tuple[float, str]]) -> Optional[Dict[str, Any]]:
    if session is not None and meta.get("claude_session") != session:
        return None
    host, rdir = meta.get("host"), meta.get("remote_dir") or ""
    started_ts = started_epoch(meta)
    ent = (cache["hosts"].get(host) or {})
    rs = (ent.get("runs") or {}).get(rdir) or {}
    if meta.get("pid") and rs.get("pid") and str(rs["pid"]) != str(meta["pid"]):
        rs = {}  # the cache entry belongs to an earlier run under this task name
    summ = summaries.get(host) or {"state": "unknown"}
    # A dated exit line from this run wins (the cache may lag); a live process wins over an undated line,
    # which may be an earlier run's under a reused task name.
    live = summ["state"] == "ok" and rs.get("alive") is True and (not meta.get("pid") or str(rs.get("pid")) == str(meta.get("pid")))
    missing_run = summ["state"] == "ok" and rs.get("missing") and rs.get("alive") is False and str(rs.get("pid")) == str(meta.get("pid"))
    line = exit_line(cfg, task, tdir, memo, since=started_ts)
    if live and not re.search(r"(?<!\S)end=\d+", line):
        line = ""
    code: Optional[int] = None
    end: Optional[int] = None
    dirty: Optional[int] = None
    if line:
        code, end, dirty = exit_of_line(line)
    elif rs.get("exit") and not live and not ended_before(rs["exit"], started_ts):
        code, end, dirty = exit_of_line(rs["exit"])
        line = rs["exit"]
    if line:
        if code == 0:
            state = "done"
        elif code == 124:
            state = "stalled (no events and no CPU for %s s)" % (meta.get("stall_sec") or 1800)
        elif code == 142:
            state = "timeout"
        else:
            state = "failed"
    elif missing_run:
        state = "lost"
    elif meta.get("remote_cleaned") or (rs and not rs.get("alive") and not rs.get("missing") and summ["state"] == "ok"):
        state, code = "failed", 1
    else:
        state = "running"
    state = run_status_state(state, meta)
    active = state == "running"
    if active_only and not active:
        return None
    ref = end or (rs.get("seen_at") if missing_run else started_ts)
    if not active and (not ref or now - ref > STATUS_RECENT_S):
        return None
    local_ev = os.path.join(tdir, "events.jsonl")
    ev = local_ev if line and os.path.exists(local_ev) else mirror_path(host or "", rdir)
    sc = scan_events(ev) if os.path.exists(ev) else _blank_scan()
    elapsed_at = end or (now if active else rs.get("seen_at") or now)
    if missing_run and not line and not active:
        elapsed_at = rs.get("last_alive_at") or started_ts
    elapsed = max(0, int(elapsed_at - started_ts)) if started_ts else 0
    stale = active and (summ["state"] != "ok" or not rs)
    checked = float(ent.get("checked_at") or 0)
    return {
        "repo": repo, "task": task, "state": state, "model": meta.get("model") or "", "effort": meta.get("effort") or "",
        "branch": meta.get("branch") or "", "base": meta.get("base") or "", "wt": meta.get("wt") or "", "started": meta.get("started") or "",
        "elapsed_s": elapsed, "pid": int(rs["pid"]) if active and str(rs.get("pid") or "").isdigit() else (meta.get("pid") if active else None),
        "stall_sec": meta.get("stall_sec"), "maxsec": meta.get("maxsec"),
        "changed_files": rs.get("changed") if active else dirty, "thread_id": sc["thread_id"], "turns": sc["turns"],
        "commands": sc["commands"], "commands_nonzero": sc["nonzero"], "last_reasoning": sc["last_reasoning"],
        "last_command": sc["last_command"], "last_kind": sc["last_kind"], "last_agent_message": sc["last_agent_message"],
        "tokens": dict(sc["usage"]) if sc["has_usage"] else None, "usage": None, "usage_subagents": None,
        "exit": code, "updated": _iso(end if end else (checked or started_ts)) if (end or checked or started_ts) else "",
        "filtered": False, "host": host, "remote_dir": rdir, "host_state": summ["state"], "host_fresh": not stale}


# ---------------------------------------------------------------- cli

RUN_MARKERS = ("RETIRED", "STOPPED")


def cmd_retire(a: argparse.Namespace) -> None:
    _cfg, tdir, tfile = task_paths(a.repo, a.task)
    if not os.path.isdir(tdir):
        rec_mod, con = records_store()
        written = os.path.isfile(tfile) or rec_mod.get_record(con, task_rid(a.repo, a.task)) is not None
        con.close()
        if not written:
            die("%s does not exist; next: check the task name" % tdir)
        os.makedirs(tdir)  # a written task that never ran: the marker in its own dir closes it for status and the watchers
    if runs_for(a.repo, a.task):
        die("task %s is still running; next: stop it first, then retire it" % a.task)
    name = "STOPPED" if getattr(a, "stopped", False) else "RETIRED"
    write_retired(tdir, a.reason, name)
    if load_meta(tdir):
        clean_run_work(a.repo, a.task)
    print("%s %s: %s" % (name.lower(), a.task, a.reason))


def cmd_cancel(a: argparse.Namespace) -> None:
    cfg, tdir, _ = task_paths(a.repo, a.task)
    meta = load_meta(tdir)
    pid, host = meta.get("pid"), meta.get("host")
    if not (type(pid) is int and pid > 0):
        die("task %s has no started run to cancel; next: check the task name" % a.task)
    if host:
        h = host_cfg(host)
        script = "\n".join(["set -u", "d=%s" % shlex.quote(meta.get("remote_dir") or ""),
                            '[ "$(cat "$d/pid" 2>/dev/null)" = %d ] && ps -p %d -o command= 2>/dev/null | grep -qF "$d/run.sh" || { echo NOT_RUNNING; exit 0; }' % (pid, pid),
                            "kill -TERM -- -%d" % pid,
                            "for i in 1 2 3 4 5 6 7 8 9 10; do ps -p %d >/dev/null 2>&1 || break; sleep 0.5; done" % pid,
                            "ps -p %d >/dev/null 2>&1 && kill -KILL -- -%d" % (pid, pid), "echo STOPPED", ""])
        r = ssh_run(h, "bash -s", script.encode(), timeout=60)
        if r.returncode:
            die("cannot stop %s on %s: %s; next: check the host with ssh %s true" % (a.task, host, ssh_err(r), h["ssh"]))
        if "STOPPED" not in ssh_text(r):
            die("task %s is not running on %s; next: report it" % (a.task, host))
    else:
        if not runs_for(a.repo, a.task):
            die("task %s is not running; next: report it" % a.task)
        os.kill(pid, signal.SIGTERM)
    meta["cancelled"] = True
    save_meta(tdir, meta)
    report_run("end", meta, state="cancelled")  # a killed run.sh writes no exit line, so no poll would report the end
    print("cancelled %s" % a.task)


def write_retired(tdir: str, reason: str, name: str = "RETIRED") -> None:
    """Mark a run as handled: write RETIRED (or STOPPED) through a temp file and a rename."""
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fd, tmp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=tdir)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("%s | by %s | %s\n" % (reason, os.environ.get("CLAUDE_CODE_SESSION_ID", "") or "cli", at))
    os.replace(tmp, os.path.join(tdir, name))


def _git_out(path: str, *args: str, stdin: Optional[str] = None) -> str:
    r = sh(["git", "--no-optional-locks", "-C", path] + list(args), stdin=stdin)
    if r.returncode:
        raise RuntimeError("git %s failed: %s" % (args[0], trunc(r.stderr)))
    return r.stdout


def pr_candidates(repo_dir: str, slug: str, since_h: float = 72, fetch: bool = True) -> List[Dict[str, Any]]:
    """Pushed heads that may hold local work: open or merged PRs updated in the window, then origin/main; raises on any gh or git failure."""
    r = sh(["gh", "pr", "list", "-R", slug, "--state", "all", "--limit", "200", "--json",
            "number,headRefOid,headRefName,state,updatedAt"])
    if r.returncode:
        raise RuntimeError("gh pr list failed: %s" % trunc(r.stderr))
    cutoff = time.time() - since_h * 3600
    prs = [x for x in json.loads(r.stdout) if x.get("state") in ("OPEN", "MERGED") and x.get("headRefOid")
           and calendar.timegm(time.strptime(x["updatedAt"], "%Y-%m-%dT%H:%M:%SZ")) >= cutoff]
    missing = [x for x in prs if git(repo_dir, "cat-file", "-e", x["headRefOid"] + "^{commit}").returncode]
    specs = (["main"] if fetch else []) + ["refs/pull/%d/head" % x["number"] for x in missing]
    if specs:
        _git_out(repo_dir, "fetch", "-q", "origin", *specs)
    out = [{"label": "#%d" % x["number"], "sha": x["headRefOid"], "pr": True} for x in sorted(prs, key=lambda x: -x["number"])]
    return out + [{"label": "main", "sha": _git_out(repo_dir, "rev-parse", "origin/main").strip(), "pr": False}]


def _cand_base(repo_dir: str, base: str, cand: Dict[str, Any]) -> str:
    return _git_out(repo_dir, "merge-base", "origin/main" if cand["pr"] else base, cand["sha"] if cand["pr"] else "origin/main").strip()


def _patch_ids(repo_dir: str, *rng: str) -> Dict[str, str]:
    """Commit -> stable patch id for the non-merge commits of a git log range."""
    ids = _git_out(repo_dir, "patch-id", "--stable", stdin=_git_out(repo_dir, "log", "--no-merges", "-p", *rng))
    return {c: p for p, c in (row.split() for row in ids.splitlines() if len(row.split()) == 2)}


def _file_sections(diff: str) -> List[str]:
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    return [p for p in parts if p.startswith("diff --git ")]


def _section_id(repo_dir: str, section: str) -> str:
    out = _git_out(repo_dir, "patch-id", "--stable", stdin=section).split()
    return out[0] if out else ""


def _cherry_plus(repo_dir: str, upstream: str, tip: str) -> set:
    """Commits of tip with no patch-equivalent commit in upstream since their merge base."""
    return {row[2:] for row in _git_out(repo_dir, "cherry", upstream, tip).splitlines() if row.startswith("+ ")}


def work_contained(repo_dir: str, base: str, tip: str, cands: List[Dict[str, Any]], cache: Dict[Any, Any]) -> Optional[Tuple[str, str]]:
    """(label, sha7) of the first candidate that holds every commit of base..tip by ancestry or patch-id; None when none does."""
    work = _git_out(repo_dir, "rev-list", "--no-merges", "%s..%s" % (base, tip)).split()
    if not work:
        return None
    pr_shas = [c["sha"] for c in cands if c["pr"]]
    main = next((c for c in cands if not c["pr"]), None)
    reach = "\n".join([tip] + ["^" + c["sha"] for c in cands]) + "\n"
    if not _git_out(repo_dir, "rev-list", "--stdin", stdin=reach).strip():
        for c in cands:
            rc = git(repo_dir, "merge-base", "--is-ancestor", tip, c["sha"]).returncode
            if rc == 0:
                return c["label"], c["sha"][:7]
            if rc != 1:
                raise RuntimeError("git merge-base --is-ancestor failed for %s" % c["sha"][:7])
    left = [x for x in work if main is None or x in _cherry_plus(repo_dir, main["sha"], tip)]
    if main is not None and not left:
        return main["label"], main["sha"][:7]
    if "union" not in cache:
        cache["union"] = set(_patch_ids(repo_dir, *pr_shas, "--not", "origin/main").values()) if pr_shas else set()
    mine = _patch_ids(repo_dir, "%s..%s" % (base, tip))
    if any(x not in mine or mine[x] not in cache["union"] for x in left):
        return None
    for c in cands:
        if c["pr"] and not set(left) & _cherry_plus(repo_dir, c["sha"], tip):
            return c["label"], c["sha"][:7]
    return None


def patch_contained(repo_dir: str, base: str, patch: str, cands: List[Dict[str, Any]], cache: Dict[Any, Any]) -> Optional[Tuple[str, str]]:
    """(label, sha7) of the first candidate whose range diff carries every file section of the patch; a partial match is None."""
    ids = [_section_id(repo_dir, s) for s in _file_sections(patch)]
    if not ids or not all(ids):
        return None
    for c in cands:
        key = ("diff", base if not c["pr"] else "", c["sha"])
        if key not in cache:
            diff = _git_out(repo_dir, "diff", "--binary", _cand_base(repo_dir, base, c), c["sha"])
            cache[key] = {_section_id(repo_dir, s) for s in _file_sections(diff)}
        if all(i in cache[key] for i in ids):
            return c["label"], c["sha"][:7]
    return None


def _ended_unclaimed_runs(cfg: Cfg, repo: str, since_h: float) -> List[Tuple[str, str, Dict[str, Any]]]:
    """(task, dir, meta) of runs started in the window with no marker and no report."""
    out = []
    cutoff = time.time() - since_h * 3600
    for task in sorted(os.listdir(cfg["home"])):
        tdir = os.path.join(cfg["home"], task)
        if PREV_RE.search(task) or any(os.path.exists(os.path.join(tdir, m)) for m in RUN_MARKERS):
            continue
        meta = load_meta(tdir)
        try:
            started = calendar.timegm(time.strptime(meta["started"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, TypeError, ValueError):
            continue
        digest = meta.get("patch_applied")
        reported = bool(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)) if meta.get("host") else meta.get("reported") is True
        if started >= cutoff and not reported and meta.get("repo", repo) == repo:
            out.append((task, tdir, meta))
    return out


def cmd_auto_collect(a: argparse.Namespace) -> None:
    cfg = REPOS[repo_key(a.repo)]
    repo_dir = cfg.get("repo")
    if not repo_dir:
        die("repo %s has no fixed clone; next: auto-collect needs a registry entry with a repo path" % a.repo)
    runs = _ended_unclaimed_runs(cfg, a.repo, a.since_hours)
    if not runs:
        return
    active = {(r["repo"], r["task"]) for r in active_runs()}
    try:
        cands = pr_candidates(repo_dir, cfg["gh"], a.since_hours)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
        for task, _, _ in runs:
            print("%s\tskip\t%s" % (task, trunc(str(e))))
        return
    cache: Dict[Any, Any] = {}
    for task, tdir, meta in runs:
        if (a.repo, task) in active:
            print("%s\tskip\trunning" % task)
            continue
        try:
            base, branch = meta.get("base_sha") or "", meta.get("branch") or ""
            if not base:
                print("%s\tskip\tno base_sha" % task)
                continue
            if meta.get("host") and not os.path.exists(os.path.join(tdir, "node.patch")):
                print("%s\tskip\tnode diff was never fetched; run report first" % task)
                continue
            tip = sh(["git", "-C", repo_dir, "rev-parse", "--verify", "-q", "refs/heads/%s^{commit}" % branch]).stdout.strip() if branch else ""
            if tip:
                if git(repo_dir, "merge-base", "--is-ancestor", base, tip).returncode:
                    print("%s\tskip\tbase_sha is not an ancestor of the branch tip" % task)
                    continue
                found = work_contained(repo_dir, base, tip, cands, cache)
            elif os.path.isfile(os.path.join(tdir, "node.patch")):
                with open(os.path.join(tdir, "node.patch"), encoding="utf-8", errors="replace") as f:
                    found = patch_contained(repo_dir, base, f.read(), cands, cache)
            else:
                print("%s\tskip\tbranch is gone and there is no node.patch" % task)
                continue
            if not found:
                print("%s\tkeep\twork is not fully in a pushed PR or main" % task)
                continue
            reason = "auto: collected into %s (%s)" % found
            if a.apply:
                write_retired(tdir, reason)
                print("retired %s: %s" % (task, reason))
            else:
                print("%s\tcollected\t%s (dry run)" % (task, reason))
        except (RuntimeError, OSError, subprocess.SubprocessError, SystemExit) as e:
            print("%s\tskip\t%s" % (task, trunc(str(e))))


def main() -> None:
    ap = argparse.ArgumentParser(prog="local-agents-run.py", description=__doc__,
                                 epilog="flow: inputs -> new -> edit task -> run (background) -> report -> review diff -> commit")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, hlp: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=hlp, description=hlp)
        p.add_argument("task", help="task name; files are codex-local/task-<task>.md and codex-local/<task>/")
        p.add_argument("--repo", required=True, type=repo_key, choices=sorted(REPOS), help="project key from %s" % REGISTRY_PATH)
        p.add_argument("--repo-path", help="repository or triage directory for repo=null; new/run save it for later commands")
        return p

    p = add("new", "Create record task-<repo>-<task> from a template with <<FILL…>> placeholders and render codex-local/task-<task>.md; never overwrites.")
    p.add_argument("--kind", choices=["fix", "triage"], default="fix", help="fix (edits + regression tests) or triage (read-only inventory)")
    p.set_defaults(fn=cmd_new)

    p = add("inputs", "Dump issues and in-flight PR file lists into codex-local/<task>-inputs/ (Codex cannot reach GitHub).")
    p.add_argument("--issue", nargs="+", type=int, help="issue numbers -> <N>.json (body and comments)")
    p.add_argument("--pr-files", nargs="+", type=int, help="PR numbers -> inflight-pr-files.txt as '#<pr> <path>'")
    p.set_defaults(fn=cmd_inputs)

    p = sub.add_parser("static-checks", help="List or run a repository's static structure checks.")
    p.add_argument("--repo", required=True, type=repo_key, choices=sorted(REPOS), help="project key from %s" % REGISTRY_PATH)
    p.add_argument("--wt", required=True, help="worktree directory")
    p.add_argument("--run", action="store_true", help="run each check and report its exit code and wall time")
    p.set_defaults(fn=cmd_static_checks)

    p = add("run", "Read the task from the records store, validate, snapshot local branch refs, then run the launcher; use a background shell.")
    p.add_argument("--base", help="base ref or sha for a new worktree")
    p.add_argument("--branch", help="branch; the worktree dir is the branch with / replaced by -")
    p.add_argument("--kind", choices=["fix", "triage"], help="task kind; defaults to the stored kind, or fix")
    p.add_argument("--model", default="gpt-6.2-sol", help="model slug from ~/.codex/models_cache.json")
    p.add_argument("--effort", default="high", help="reasoning effort supported by the model")
    p.add_argument("--engine", choices=["codex", "pi"], default="codex",
                   help="with --host: pi runs the node's pi wrapper (hosts field pi) with --model <provider>/<model>; no Codex model check")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--web", action="store_true", help="webapp: link webui/node_modules")
    g.add_argument("--android", action="store_true", help="mobile: JDK, Gradle and SDK env")
    p.add_argument("--stall-sec", type=int, help="stop the run after this many seconds with no events and no CPU (default 1800; no total time limit)")
    p.add_argument("--wt", help="use this worktree path (passed as WT_OVERRIDE)")
    p.add_argument("--force", action="store_true", help="start even when %d runs are active" % SLOTS)
    p.add_argument("--dry-run", action="store_true", help="validate and print the launcher command; write nothing")
    p.add_argument("--host", help="run on this build node from %s instead of this Mac" % HOSTS_PATH)
    p.add_argument("--slot-limit", type=int, help="runs of this launch's slot class (Codex, or the pi provider) allowed at once on the host (default the host's max_runs)")
    p.add_argument("--merge-ref", help="with --host: sha or ref (e.g. origin/main) also shipped and merged on the node from refs/codex/merge-target")
    p.add_argument("--sibling", action="append", help="with --host: <dir-name>@<sha> of a repo under %s shipped next to the checkout, repeatable" % SIBLING_ROOT)
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=None,
                   help="with --host: block until the node run exits (default); --no-wait returns once it has started")
    p.add_argument("--owner", help="session id or registered role that collects this run (default: this Claude session)")
    p.add_argument("--wave", help="record the run as a member of this open wave (wave.py); --base must resolve to the wave's base")
    p.add_argument("--verify-file", help="with --host: script run in the checkout after a clean Codex exit, once <work_root>/.rdispatch/<task>.go says verify (rdispatch.py)")
    p.add_argument("--verify-timeout", type=int, default=1200, help="seconds the verify script may run (default 1200)")
    p.add_argument("--verify-gate-sec", type=int, default=900, help="seconds run.sh waits for the go file before skipping verify (default 900)")
    p.add_argument("--seed-patch", help="with --host: patch applied to the checkout before Codex starts (repair rounds)")
    p.add_argument("--quotes-checked", action="store_true",
                   help="the dispatcher already checked the text it wrote for 「」; skip the whole-body check (repository context may quote UI text)")
    p.add_argument("--item", help="queue item id the run carries; recorded with --wave")
    p.set_defaults(fn=cmd_run)

    p = add("cancel", "Stop a running run and mark it cancelled in run-meta.")
    p.set_defaults(fn=cmd_cancel)

    p = add("report", "Print a compact (about 40 lines) summary of a run; reads only.")
    p.add_argument("--wt", help="worktree path when the run predates run-meta.json")
    p.add_argument("--branch", help="branch, to derive the worktree path")
    p.add_argument("--expect-sha256", help="apply the node patch only if its sha256 equals this (the bytes a caller verified)")
    p.set_defaults(fn=cmd_report)

    p = add("handoff", "Record that another session or role now owns a run; only the owner's session may report (collect) it.")
    p.add_argument("--to", required=True, help="new owner: a session id or a role in the work-owed roles registry")
    p.add_argument("--reason", required=True, help="why the run changes owner")
    p.set_defaults(fn=cmd_handoff)

    p = add("retire", "Mark an ended run RETIRED (handled; dropped from status) or, with --stopped, STOPPED on purpose.")
    p.add_argument("--reason", required=True, help="why the run is retired or stopped")
    p.add_argument("--stopped", action="store_true", help="write STOPPED instead of RETIRED")
    p.set_defaults(fn=cmd_retire)

    p = add("commit", "Stage the changed files and make one signed commit; never pushes.")
    p.add_argument("-m", "--message", action="append", required=True, help="subject, then optional body paragraphs")
    p.add_argument("--trailer", action="append", help="'Key: value' trailer, repeatable (the main session passes its own)")
    p.add_argument("--only", action="append", help="stage only these paths or directories, repeatable")
    p.add_argument("--exclude", action="append", help="skip these paths or directories, repeatable")
    p.add_argument("--wt", help="worktree path when there is no run-meta.json")
    p.add_argument("--branch", help="branch, to derive the worktree path")
    p.add_argument("--timeout", type=int, default=600, help="seconds for git commit including hooks (default 600)")
    p.set_defaults(fn=cmd_commit)

    p = sub.add_parser("status", help="Read-only JSON of recent local runs and other Codex threads.")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p.add_argument("--active-only", action="store_true", help="only runs in setup or running; skip threads")
    p.add_argument("--session", help="only runs whose run-meta.json claude_session equals this id; no threads")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("auto-collect", help="Retire ended runs whose work is already in a pushed PR or origin/main; dry run unless --apply.")
    p.add_argument("--repo", required=True, type=repo_key, choices=sorted(REPOS), help="project key from %s" % REGISTRY_PATH)
    p.add_argument("--apply", action="store_true", help="write the RETIRED marker (default: print only)")
    p.add_argument("--since-hours", type=float, default=72, help="only runs started within this many hours (default 72)")
    p.set_defaults(fn=cmd_auto_collect)

    p = sub.add_parser("hosts-refresh", help=argparse.SUPPRESS)
    p.set_defaults(fn=lambda _a: refresh_hosts())

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
