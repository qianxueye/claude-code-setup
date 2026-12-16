#!/usr/bin/python3
"""Publish a collected local branch into a PR: tests, push, PR, retire runs, optional queue line; --wave publishes a closed wave as one PR.

--new opens a PR only where open PRs and git ancestry allow it (decide_new); --owner-ruling lifts the stacked-follow-up refusals
only with the Owner's signature by a security key with a touch (--owner-signature, check_owner_signature).

A new work PR is refused past the rolling opening budget or under the minimum size (check_pr_budget; config pr_budget); a wave PR only counts.

Exit codes: 2 usage or config, 3 precondition, 4 tests failed, 5 publish failed, 6 after-publish step failed, 79 test run withdrawn by node-check (deferred to the gate; nothing published, not retried).
"""
import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

TOOLS = os.path.expanduser("~/.claude/tools")
DEFAULTS = {
    "COLLECT_GH": "gh",
    "COLLECT_NODE_CHECK": "/usr/bin/python3 %s/node-check.py" % TOOLS,
    "COLLECT_LOCAL_AGENTS_RUN": "/usr/bin/python3 %s/local-agents-run.py" % TOOLS,
    "COLLECT_RECORDS": "/usr/bin/python3 %s/records.py" % TOOLS,
    "COLLECT_WATCH": "/usr/bin/python3 %s/work-owed-watch.py" % TOOLS,
}
WAVE_TOOL = os.environ.get("WAVE_TOOL") or os.path.join(TOOLS, "wave.py")
TEST_FILE = re.compile(r"(test_.*|.*_test)\.py$")
CJK = re.compile("[一-鿿]")
DRY = False
# Fixed root-owned paths: every session runs as the same user, so anything that user can write could vouch for itself.
OWNER_SIGNERS = "/etc/collect-to-pr/allowed_signers"
OWNER_NAMESPACE = "collect-to-pr-owner-ruling"
SSH_KEYGEN = "/usr/bin/ssh-keygen"
BUDGET_LOG = os.environ.get("COLLECT_BUDGET_LOG") or os.path.join(TOOLS, "collect-to-pr-budget.log.json")
BUDGET_KINDS = ("main-red", "p0", "migration-step")
# plain configuration: fallbacks for the pr_budget block of collect-to-pr.json; hold_tag marks a budget hold in a queue note,
# hold_ruling (when set) is cited as ruling:<id> so the work source honours the [later] line
BUDGET_DEFAULTS = {"window_h": 24, "per_window": 12, "min_lines": 40, "exclude_prefixes": ["batch/"], "count_from": None,
                   "hold_tag": "pr-budget-hold", "hold_ruling": ""}
LIST_LIMIT = 300  # plain configuration: most PRs one budget count reads; a full page refuses
STATIC_MARKER = "static-ok"  # the pre-push hook accepts static-ok/<sha> like targeted-ok/<sha>
SYNC_CMD = "uv sync --frozen --all-extras"  # plain configuration: collect-to-pr.json sync_cmd overrides
SYNC_STAMP = ".collect-sync-stamp"  # in .venv: hash of uv.lock, pyproject.toml and the sync command of the last good sync
SYNC_TIMEOUT_S = 600  # plain configuration: seconds one worktree sync may run
WATCH_TIMEOUT_S = 120  # plain configuration: seconds the work-owed report refresh may run


class Stop(Exception):
    def __init__(self, msg, code=3):
        super().__init__(msg)
        self.code = code


WITHDRAWN_RC = 79  # node-check.py: a test run withdrawn at max_test_seconds


def tests_stop(what, p, node_check=True):
    """The Stop for a failed test command; node-check's withdrawal is its own code, never a failure or a retry."""
    tail = (p.stdout + p.stderr)[-1500:]
    if node_check and p.returncode == WITHDRAWN_RC:
        return Stop("%s withdrawn by node-check at its time limit: not verified here, deferred to the gate, not retried; nothing published\n%s" % (what, tail), WITHDRAWN_RC)
    return Stop("%s failed:\n%s" % (what, tail), 4)


def tool(name):
    return shlex.split(os.environ.get(name) or DEFAULTS[name])


def delays():
    return [float(x) for x in os.environ.get("COLLECT_RETRY_DELAYS", "5,20,60").split(",")]


def run(cmd, check=True, write=False, stdin=None, net=False, code=3, timeout=None):
    """Run a command; a dry run prints writes instead, and net=True retries failures with bounded waits."""
    if write and DRY:
        print("[dry-run] " + " ".join(shlex.quote(c) for c in cmd))
        return ""
    waits = delays() if net else []
    for i in range(len(waits) + 1):
        p = subprocess.run(cmd, capture_output=True, text=True, input=stdin, timeout=timeout)
        if p.returncode == 0 or not check:
            return p.stdout
        if i < len(waits):
            time.sleep(waits[i])
    raise Stop("command failed (%d): %s\n%s" % (p.returncode, " ".join(cmd), (p.stderr or p.stdout).strip()), 5 if net else code)


def git(*args, check=True, net=False):
    return run(["git", *args], check=check, net=net).strip()


def load_config(key):
    path = os.environ.get("COLLECT_CONFIG") or os.path.join(TOOLS, "collect-to-pr.json")
    cfg = {"pr_text_chinese": False, "tests_dir": "tests", "default_base": "main",
           "marker_dirs": ["targeted-ok", "preflight-ok"], "max_test_files": 40, "queue_record": None, "followup_mode": "single_stack", "test_cmd": None,
           "pr_budget": dict(BUDGET_DEFAULTS)}
    if os.path.exists(path):
        data = json.load(open(path, encoding="utf-8"))
        cfg.update(data.get("*", {}))
        cfg.update(data.get(key, {}))
    cfg["pr_budget"] = {**BUDGET_DEFAULTS, **(cfg.get("pr_budget") or {})}
    return cfg


def is_ancestor(a, b):
    rc = subprocess.run(["git", "merge-base", "--is-ancestor", a, b], capture_output=True).returncode
    if rc not in (0, 1):
        raise Stop("cannot compare %s and %s (git exit %d)" % (a[:7], b[:7], rc))
    return rc == 0


def origin_slug():
    """Return the owner/name slug of the push remote origin, parsed from its URL."""
    url = git("remote", "get-url", "--push", "origin")
    parts = [x for x in re.split(r"[/:]", re.sub(r"\.git/?$", "", url.rstrip("/"))) if x]
    if len(parts) < 2:
        raise Stop("cannot read an owner/name slug from origin %s" % url)
    return "/".join(parts[-2:])


def check_ruling(rid, pr_num):
    """Raise Stop unless record rid is an affirmative Owner ruling that names this repository's PR as owner/name#N."""
    p = subprocess.run(tool("COLLECT_RECORDS") + ["get", rid], capture_output=True, text=True)
    try:
        rec = json.loads(p.stdout)
    except ValueError:
        raise Stop("owner ruling %s cannot be read" % rid)
    if p.returncode or (rec.get("data") or {}).get("decided_by") != "owner":
        raise Stop("owner ruling %s is not an Owner decision" % rid)
    if rec.get("kind") != "ruling" or not str(rec.get("decision") or "").startswith("批准"):
        raise Stop("owner ruling %s is not an affirmative ruling record" % rid)
    slug = origin_slug()
    if not re.search(r"(?<![\w./-])%s#%d(?!\d)" % (re.escape(slug), pr_num), json.dumps(rec, ensure_ascii=False), re.I):
        raise Stop("owner ruling %s does not mention %s#%d" % (rid, slug, pr_num))


def root_only(path):
    """True when path and every directory above it belong to root and nobody else can write them."""
    p = os.path.realpath(path)
    while True:
        try:
            st = os.lstat(p)
        except OSError:
            return False
        if st.st_uid != 0 or st.st_mode & 0o022:
            return False
        if p == "/":
            return True
        p = os.path.dirname(p)


def sk_flags(sig_text):
    """Authenticator flags byte of an armored SSHSIG made by a FIDO (sk-*) key, else None; bit 0x01 is user presence."""
    def take(buf, i):
        n = int.from_bytes(buf[i:i + 4], "big")
        if i + 4 + n > len(buf):
            raise ValueError("short field")
        return buf[i + 4:i + 4 + n], i + 4 + n
    try:
        blob = base64.b64decode("".join(x.strip() for x in sig_text.splitlines() if x.strip() and not x.strip().startswith("-----")))
        if blob[:6] != b"SSHSIG":
            return None
        i = 10
        for _ in range(4):  # public key, namespace, reserved, hash algorithm
            _, i = take(blob, i)
        sig, _ = take(blob, i)
        kind, j = take(sig, 0)
        _, j = take(sig, j)
        return sig[j] if kind.startswith(b"sk-") and j < len(sig) else None
    except (ValueError, TypeError, IndexError):
        return None


def check_owner_signature(path, slug, pr_num, rid, head):
    """Raise Stop unless path holds a signature over 批准叠加 slug#N rid head by the registered Owner key, made with a touch."""
    msg = "批准叠加 %s#%d %s %s" % (slug, pr_num, rid, head)
    how = "printf '%%s' %s | ssh-keygen -Y sign -f <Owner key> -n %s > <file>" % (shlex.quote(msg), OWNER_NAMESPACE)
    if not (root_only(OWNER_SIGNERS) and root_only(SSH_KEYGEN)):
        raise Stop("owner approval is refused: %s must exist, belong to root and hold the Owner's key (principal owner), "
                   "and %s must belong to root" % (OWNER_SIGNERS, SSH_KEYGEN))
    if not path:
        raise Stop("owner ruling %s needs --owner-signature FILE; the Owner signs it with: %s" % (rid, how))
    try:
        with open(path, encoding="utf-8") as f:
            sig = f.read()
    except (OSError, ValueError) as e:
        raise Stop("owner signature %s cannot be read (%s)" % (path, e))
    with tempfile.TemporaryDirectory() as tmp:  # verify the exact bytes the flags come from
        with open(os.path.join(tmp, "sig"), "w", encoding="utf-8") as f:
            f.write(sig)
        p = subprocess.run([SSH_KEYGEN, "-Y", "verify", "-f", OWNER_SIGNERS, "-I", "owner", "-n", OWNER_NAMESPACE,
                            "-s", os.path.join(tmp, "sig")], input=msg.encode("utf-8"), capture_output=True)
    if p.returncode:
        raise Stop("owner signature %s does not verify for %r (%s); the Owner signs it with: %s"
                   % (path, msg, (p.stderr or p.stdout).decode(errors="replace").strip()[:160], how))
    flags = sk_flags(sig)
    if flags is None or not flags & 0x01:
        raise Stop("owner signature %s carries no touch: sign with a security-key (sk-*) key that requires user presence" % path)


def fold_cmd(args, n):
    return shlex.join(["collect-to-pr.py", "--repo", args.repo, "--branch", args.branch, "--into-pr", str(n)])


def decide_new(args, cfg, gh, head):
    """Return (base branch, decision text, ruling id or None) for --new from open PRs and ancestry; raise Stop when it must fold or wait."""
    default = cfg["default_base"]
    mode = cfg["followup_mode"]
    if mode not in ("single_stack", "after_merge"):
        raise Stop("followup_mode %r is neither single_stack nor after_merge" % mode, 2)
    prs = [p for p in json.loads(run(gh + ["pr", "list", "--state", "open", "--limit", "300", "--json",
                                           "number,headRefName,headRefOid,baseRefName"], net=True) or "[]")
           if p["headRefName"] != args.branch]
    missing = [p["headRefName"] for p in prs if subprocess.run(["git", "cat-file", "-e", p["headRefOid"] + "^{commit}"], capture_output=True).returncode]
    if missing:
        run(["git", "fetch", "origin", *missing], check=False)
    have = [p for p in prs if subprocess.run(["git", "cat-file", "-e", p["headRefOid"] + "^{commit}"], capture_output=True).returncode == 0]
    anc = [p for p in have if is_ancestor(p["headRefOid"], head) and not is_ancestor(p["headRefOid"], "origin/" + default)]
    near = next((a for a in anc if all(b is a or is_ancestor(b["headRefOid"], a["headRefOid"]) for b in anc)), None)
    if anc and not near:
        a, b = next((a, b) for a in anc for b in anc if a["number"] < b["number"] and not is_ancestor(a["headRefOid"], b["headRefOid"]) and not is_ancestor(b["headRefOid"], a["headRefOid"]))
        raise Stop("branch contains the heads of #%d and #%d, which are not on one chain; rebuild it on one of them" % (a["number"], b["number"]))
    if not near:
        if args.base and args.base != default:
            raise Stop("no open PR is under this branch, so it opens against %s; drop --base %s" % (default, args.base))
        return default, "root package, opens against %s" % default, None
    n, ref = near["number"], near["headRefName"]
    fold = "fold it into #%d: %s" % (n, fold_cmd(args, n))
    if near["baseRefName"] != default:
        problem = "branch is built on stacked PR #%d; %s" % (n, fold)
    elif mode == "after_merge":
        problem = "branch is built on open PR #%d; open it from %s after #%d merges" % (n, default, n)
    else:
        other = next((p for p in prs if p["baseRefName"] == ref), None)
        if other:
            problem = ("#%d already has the follow-up #%d; rebuild the branch on its head and fold with: %s"
                       % (n, other["number"], fold_cmd(args, other["number"])))
        else:
            if args.base and args.base != ref:
                raise Stop("this branch opens as the follow-up of #%d against %s; drop --base %s" % (n, ref, args.base))
            return ref, "single follow-up of #%d, opens against %s" % (n, ref), None
    if args.owner_ruling:
        check_ruling(args.owner_ruling, n)
        check_owner_signature(args.owner_signature, origin_slug(), n, args.owner_ruling, head)
        return ref, "stacked on #%d under %s" % (n, args.owner_ruling), args.owner_ruling
    raise Stop(problem)


def source_tests(base, branch, tests_dir, cap=40):
    """Changed test files, direct importers of changed modules and neighbours of changed test helpers; over the cap, in that order."""
    changed = git("diff", "--name-only", "%s...%s" % (base, branch)).splitlines()
    edited, neighbours = set(), set()
    for f in changed:
        if not (f.startswith(tests_dir + "/") and f.endswith(".py") and os.path.exists(f)):
            continue
        if TEST_FILE.match(os.path.basename(f)):
            edited.add(f)
        else:
            d = os.path.dirname(f) + "/"
            neighbours.update(t for t in git("ls-files", d).splitlines() if TEST_FILE.match(os.path.basename(t)) and os.path.exists(t))
    importers = set()
    for f in changed:
        if not f.endswith(".py") or f.startswith(tests_dir + "/") or not os.path.exists(f):
            continue
        mod = f[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        pkg, _, name = mod.rpartition(".")
        pats = [re.escape(mod)]
        if pkg:
            pats.append(r"from\s+%s\s+import\s+[^\n]*\b%s\b" % (re.escape(pkg), re.escape(name)))
        rx = re.compile("|".join(pats))
        for t in git("ls-files", tests_dir).splitlines():
            if t.endswith(".py") and rx.search(open(t, encoding="utf-8", errors="replace").read()):
                importers.add(t)
    found = sorted(edited | importers | neighbours)
    if len(found) <= cap:
        return found
    chosen = (sorted(edited) + sorted(importers - edited) + sorted(neighbours - edited - importers))[:cap]
    print("collect-to-pr: selected %d test file(s), skipped %d; the batch gate covers the rest" % (len(chosen), len(found) - len(chosen)))
    return chosen


def ensure_tests(args, cfg, base, head):
    if args.tests != ["auto"]:
        top = git("rev-parse", "--show-toplevel")
        absent = [f for f in args.tests if not os.path.exists(os.path.join(top, f.split("::")[0]))]
        if absent:
            raise Stop("--tests names path(s) absent in the worktree: %s" % " ".join(absent), 2)
    if cfg.get("review_first"):
        return static_checks(cfg, base, head)
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    for kind in cfg["marker_dirs"]:
        if os.path.exists(os.path.join(common, kind, head)):
            return "skipped, %s marker exists for %s" % (kind, head[:7])
    if args.tests == ["auto"]:
        files = source_tests(base, args.branch, cfg["tests_dir"], cfg["max_test_files"])
        if not files:
            raise Stop("no test file maps to the changed files; pass --tests <files...> explicitly")
    else:
        files = args.tests
    # test_cmd: a repository whose tests run here with its own command instead of on a build node through node-check
    local = cfg.get("test_cmd")
    cmd = (shlex.split(local) if isinstance(local, str) else list(local)) + files if local else tool("COLLECT_NODE_CHECK") + ["test", "--clean", "pytest"] + files
    if DRY:
        print("[dry-run] " + " ".join(shlex.quote(c) for c in cmd))
        return "dry run, %d file(s)" % len(files)
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise tests_stop("tests", p, not local)
    return "passed, %d file(s)" % len(files)


def queue_line(cfg, qid):
    out = run(tool("COLLECT_RECORDS") + ["get", cfg["queue_record"]])
    body = ((json.loads(out).get("data") or {}).get("body")) or ""
    for line in body.splitlines():
        if re.match(r"%s\.\s" % re.escape(qid), line):
            return line
    raise Stop("queue line %s not found in %s" % (qid, cfg["queue_record"]))


def diff_lines(base, head):
    """Added plus deleted lines of base...head from git diff --shortstat."""
    out = git("diff", "--shortstat", "%s...%s" % (base, head))
    return sum(int(n) for n in re.findall(r"(\d+) (?:insertion|deletion)", out))


def work_pr_count(cfg, gh):
    """Count PRs created in the rolling window whose head branch has no excluded prefix; raise Stop(3) when unreadable."""
    b = cfg["pr_budget"]
    since = (datetime.now(timezone.utc) - timedelta(hours=b["window_h"])).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = max(since, b.get("count_from") or since)  # PRs opened before the budget took effect do not count
    try:
        prs = json.loads(run(gh + ["pr", "list", "--state", "all", "--limit", str(LIST_LIMIT), "--search", "created:>=" + since,
                                   "--json", "number,headRefName,createdAt"], net=True))
        if len(prs) >= LIST_LIMIT:
            raise Stop("the PR list may be truncated at %d entries" % LIST_LIMIT)
        return sum(1 for p in prs if p["createdAt"] >= since and not p["headRefName"].startswith(tuple(b["exclude_prefixes"])))
    except (Stop, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Stop("cannot read the PR count of the last %dh (%s); refusing to open a PR" % (b["window_h"], str(e).splitlines()[0]), 3)


def hold_queue_line(cfg, qid, branch, reason):
    """Set queue line qid to [later] with a dated coordinator note, then refresh the work-owed report."""
    now = datetime.now(timezone.utc).strftime("%m-%d %H:%MZ")
    b = cfg["pr_budget"]
    note = "%s (coordinator): held for a bundle: %s; branch %s; %s" % (now, reason, branch, b["hold_tag"])
    if b.get("hold_ruling"):
        note += " ruling:%s" % b["hold_ruling"]
    line = queue_line(cfg, qid)
    m = re.match(r"(\S+\.\s+)\[[^\]]*\]\s*(\{[^}]*\})?\s*(.*)$", line, re.S)
    if not m:
        raise Stop("queue line %s has no [mark]: %s" % (qid, line))
    new = "%s[later] %s%s | %s" % (m.group(1), m.group(2) + " " if m.group(2) else "", note, m.group(3))
    run(tool("COLLECT_RECORDS") + ["task-update", cfg["queue_record"], "--replace", line, new], write=True)
    if DRY:
        return
    try:
        run(tool("COLLECT_WATCH") + ["--report"], timeout=WATCH_TIMEOUT_S)
    except (Stop, OSError, subprocess.SubprocessError) as e:
        print("collect-to-pr: warning: work-owed report refresh failed: %s" % str(e).splitlines()[0], file=sys.stderr)


def static_checks(cfg, base, head):
    """Under review_first: mypy --strict on the changed src_roots Python files instead of any test, then static-ok/<head>.

    The marker records head, merge base and src_roots and is reused only for the same three; mypy runs against this
    worktree's .venv, synced with sync_cmd when uv.lock or pyproject.toml changed since its stamp."""
    note = "review first: tests wait for a clean verdict"
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    mark = os.path.join(common, STATIC_MARKER, head)
    raw = cfg.get("src_roots")
    if not (isinstance(raw, list) and raw and all(isinstance(r, str) and r == r.strip() and r.strip("/") and not r.startswith("/")
                                                  and not {".", ".."} & set(r.split("/")) for r in raw)):
        raise Stop("review_first needs src_roots as a non-empty list of repo-relative directories such as [\"src\"], got %r; no %s marker"
                   % (raw, STATIC_MARKER), 4)
    roots = tuple(sorted({r.strip("/") + "/" for r in raw}))
    key = "head=%s base=%s roots=%s" % (head, git("merge-base", base, head), ",".join(roots))
    if os.path.exists(mark):
        with open(mark, encoding="utf-8", errors="replace") as f:
            if f.readline().strip() == key:
                return "%s; %s marker exists for %s" % (note, STATIC_MARKER, head[:7])
        os.unlink(mark)  # made for another base or src_roots: the pre-push hook must not accept it while this check runs
    top = git("rev-parse", "--show-toplevel")
    label = top
    files = [f for f in git("diff", "-z", "--name-only", "%s...%s" % (base, head)).split("\0")
             if f.endswith(".py") and f.startswith(roots) and os.path.exists(os.path.join(top, f))]
    wt = git("rev-parse", "--show-toplevel")
    venvs = [os.path.join(d, ".venv", "bin", "python") for d in (wt, os.path.dirname(common))]
    if files and not DRY and os.path.exists(os.path.join(wt, "uv.lock")):
        sync_venv(cfg, wt)
    py = next((v for v in venvs if os.path.exists(v)
               and subprocess.run([v, "-c", "import mypy"], capture_output=True).returncode == 0), None)
    target = next((v for v in venvs if os.path.exists(v)), py)
    if files and not py:
        raise Stop("mypy not found: no .venv with mypy in %s; %d changed source file(s) unchecked, no %s marker"
                   % (" or ".join(venvs), len(files), STATIC_MARKER), 4)
    if files:
        cmd = [py, "-m", "mypy", "--strict"] + (["--python-executable", target] if target != py else []) + files
        if DRY:
            print("[dry-run] %s  (on %s)" % (" ".join(shlex.quote(c) for c in cmd), label))
            return "%s; dry run, mypy --strict on %d file(s)" % (note, len(files))
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=top)
        if p.returncode:
            raise Stop("mypy --strict failed on %s:\n%s" % (label, (p.stdout + p.stderr)[-1500:]), 4)
        done = "mypy --strict passed on %d file(s)" % len(files)
    else:
        done = "no changed source Python file for mypy"
    if DRY:
        return "%s; dry run, %s" % (note, done)
    os.makedirs(os.path.dirname(mark), exist_ok=True)
    with open(mark, "w") as f:
        f.write("%s\n%s on %s\n" % (key, done, label))
    return "%s; %s" % (note, done)


def sync_venv(cfg, wt):
    """Run sync_cmd into wt/.venv unless its stamp matches uv.lock, pyproject.toml and the command; raise Stop(4) on any failure."""
    cmd = cfg.get("sync_cmd") or SYNC_CMD
    argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
    venv = os.path.join(wt, ".venv")
    h = hashlib.sha256(" ".join(argv).encode())
    for name in ("uv.lock", "pyproject.toml"):
        with contextlib.suppress(OSError), open(os.path.join(wt, name), "rb") as f:
            h.update(f.read())
    stamp, want = os.path.join(venv, SYNC_STAMP), h.hexdigest()[:16]
    with contextlib.suppress(OSError), open(stamp, encoding="utf-8") as f:
        if f.read().strip() == want and os.path.exists(os.path.join(venv, "bin", "python")):
            return
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["UV_PROJECT_ENVIRONMENT"] = venv
    try:
        p = subprocess.run(argv, capture_output=True, text=True, cwd=wt, env=env, timeout=SYNC_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Stop("%s could not finish in %s: %s; next: install uv or sync the worktree by hand; no %s marker"
                   % (" ".join(argv), wt, e, STATIC_MARKER), 4)
    if p.returncode:
        raise Stop("%s failed in %s:\n%s" % (" ".join(argv), wt, (p.stdout + p.stderr)[-800:]), 4)
    if not os.path.exists(os.path.join(venv, "bin", "python")):
        raise Stop("%s left no %s/bin/python; no %s marker" % (" ".join(argv), venv, STATIC_MARKER), 4)
    with open(stamp, "w", encoding="utf-8") as f:
        f.write(want + "\n")


def check_pr_budget(args, cfg, gh, base, head, is_wave):
    """Decide whether a new PR may open (count, budget, size); return (exception kind, count) when one was used, raise Stop(3) to refuse."""
    b = cfg["pr_budget"]
    count = work_pr_count(cfg, gh)
    size = diff_lines(base, head)
    kind = getattr(args, "budget_exception", None)
    over, small = count >= b["per_window"], size < b["min_lines"]
    reasons = []
    if over and not is_wave:
        reasons.append("%d PRs opened in the last %dh, budget %d" % (count, b["window_h"], b["per_window"]))
    if small and not is_wave:
        reasons.append("diff is %d lines, minimum %d" % (size, b["min_lines"]))
    decision = "wave, counts only" if is_wave else "exception " + kind if kind and reasons else "refuse" if reasons else "allow"
    print("collect-to-pr: budget: count %d/%d in %dh, size %d (min %d), decision: %s" % (count, b["per_window"], b["window_h"], size, b["min_lines"], decision))
    if decision == "refuse":
        why = "; ".join(reasons)
        if args.queue:
            hold_queue_line(cfg, args.queue, args.branch, why)
        raise Stop("PR budget: %s. Join a wave, or merge this branch with other held branches of the same type into one bundle branch and rerun --new; "
                   "a main-red, p0 or migration-step case may pass with --budget-exception <kind>" % why)
    return (kind, count) if decision.startswith("exception") else None


def log_exception(branch, kind, count):
    """Append one JSON line for a PR opened under a budget exception."""
    with open(BUDGET_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "branch": branch, "kind": kind, "count": count}, ensure_ascii=False) + "\n")


def opened_line(cfg, line, num):
    """Queue line after its PR opens: {pr=new} becomes {pr=#N}, and a budget hold goes back to [run]."""
    new = line.replace("pr=new", "pr=#%s" % num, 1)
    if cfg["pr_budget"]["hold_tag"] in re.sub(r"^\S+\.\s+\[[^\]]*\]\s*(\{[^}]*\})?", "", new).split(" | ")[0]:
        new = re.sub(r"\[[^\]]*\]", "[run]", new, count=1)
    return new


def main():
    global DRY
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True, help="local-agents-run repo key")
    ap.add_argument("--branch")
    ap.add_argument("--wave", help="publish this closed wave (wave.py) as one PR from its integration branch")
    ap.add_argument("--spec", help="with --wave: JSON file or - with {branch: {title, body, draft}} for members without a PR")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--into-pr", type=int)
    g.add_argument("--new", action="store_true")
    ap.add_argument("--draft", action="store_true")
    ap.add_argument("--title")
    ap.add_argument("--body-file")
    ap.add_argument("--base")
    ap.add_argument("--owner-ruling", help="record id of an Owner decision naming the PR this branch may stack on")
    ap.add_argument("--owner-signature", help="file with the Owner's ssh-keygen -Y sign signature over "
                    "'批准叠加 owner/name#N <ruling id> <branch head>' (namespace %s)" % OWNER_NAMESPACE)
    ap.add_argument("--budget-exception", choices=BUDGET_KINDS, help="open past the PR budget and size rules for this case")
    ap.add_argument("--queue")
    ap.add_argument("--retire", action="append", default=[])
    ap.add_argument("--tests", nargs="+", default=["auto"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    DRY = args.dry_run
    if args.wave:
        if args.branch or args.into_pr or args.new or args.queue or args.retire:
            ap.error("--wave takes members from the wave; drop --branch, --into-pr, --new, --queue and --retire")
    elif not args.branch or not (args.into_pr or args.new):
        ap.error("--branch and one of --into-pr or --new are required (or --wave)")
    try:
        return publish_wave(args) if args.wave else publish(args)
    except Stop as e:
        print("collect-to-pr: refused: %s" % e, file=sys.stderr)
        return e.code


def identity_note(cfg, base, head, top=None):
    """One report line when head touches a configured identity path and no commit carries the configured trailer, else None."""
    ic = cfg.get("identity_note")
    if not ic:
        return None
    cwd = top or git("rev-parse", "--show-toplevel")
    names = [n for n in subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", "%s...%s" % (base, head)],
                                       capture_output=True, text=True, encoding="utf-8", cwd=cwd).stdout.split("\0") if n]
    hit = [n for n in names if n.startswith(tuple(ic.get("path_prefixes") or ()))]
    src = None
    if ic.get("module"):  # a relative module is read from base, never from the branch being published
        if os.path.isabs(ic["module"]):
            src = open(ic["module"], encoding="utf-8").read() if os.path.exists(ic["module"]) else None
        else:
            p = subprocess.run(["git", "show", "%s:%s" % (base, ic["module"])], capture_output=True, text=True, encoding="utf-8", cwd=cwd)
            src = p.stdout if p.returncode == 0 else None
    if src is not None:
        ns = {"__name__": "identity_paths"}
        exec(compile(src, ic["module"], "exec"), ns)
        hit += [n for n in names if n not in hit and ns[ic["function"]]([n])]
    trailers = subprocess.run(["git", "log", "--format=%%(trailers:key=%s,valueonly)" % ic["trailer"], "%s..%s" % (base, head)],
                              capture_output=True, text=True, cwd=cwd).stdout.strip()
    if not hit or trailers:
        return None
    return "%s: this change touches identity paths (%s); the batch gate needs a %s trailer if it alters them" % (ic["trailer"], ", ".join(hit[:3]), ic["trailer"])


def publish(args):
    cfg = load_config(args.repo)
    body_text = getattr(args, "body_text", None)
    if args.new and not (args.title and (args.body_file or body_text is not None)):
        raise Stop("--new needs --title and --body-file", 2)
    if args.queue and not cfg["queue_record"]:
        raise Stop("--queue given but repo %s has no queue_record in the config" % args.repo, 2)
    head = git("rev-parse", args.branch)
    if git("rev-parse", "HEAD") != head:
        raise Stop("branch %s is not checked out here; run in its clone or worktree" % args.branch)
    if git("status", "--porcelain"):
        raise Stop("working tree is not clean")
    gh = tool("COLLECT_GH")
    pr_branch = pr_head = ruling = None
    existing = None
    if args.into_pr:
        info = json.loads(run(gh + ["pr", "view", str(args.into_pr), "--json", "headRefName,headRefOid,baseRefName,isCrossRepository,headRepositoryOwner"], net=True))
        if info.get("isCrossRepository") is not False:
            owner = (info.get("headRepositoryOwner") or {}).get("login", "unknown")
            raise Stop("PR #%d head lives in another repository (%s); publish to it directly" % (args.into_pr, owner))
        pr_branch, base_name = info["headRefName"], info["baseRefName"]
        git("fetch", "origin", *dict.fromkeys([pr_branch, base_name, cfg["default_base"]]), net=True)
        pr_head = git("rev-parse", "origin/" + pr_branch)
    else:
        base_name = args.base or cfg["default_base"]
        git("fetch", "origin", cfg["default_base"], net=True)
        found = json.loads(run(gh + ["pr", "list", "--head", args.branch, "--state", "open", "--json", "number,url"], net=True) or "[]")
        existing = found[0] if found else None
        if args.new and not existing and not getattr(args, "skip_stack_rule", False):
            base_name, decision, ruling = decide_new(args, cfg, gh, head)
            print("collect-to-pr: decision: " + decision)
        git("fetch", "origin", base_name, net=True)
    base = "origin/" + base_name
    pushed = False
    if args.into_pr:
        if pr_head == head:
            pushed = True
        elif subprocess.run(["git", "merge-base", "--is-ancestor", pr_head, head]).returncode:
            raise Stop("branch does not contain PR #%d head %s; push would not be a fast-forward" % (args.into_pr, pr_head[:7]))
    if not int(git("rev-list", "--count", "%s..%s" % (base, head))):
        raise Stop("branch has no commits beyond %s" % base)
    body = None
    if args.new:
        body = body_text if body_text is not None else sys.stdin.read() if args.body_file == "-" else open(args.body_file, encoding="utf-8").read()
        if cfg["pr_text_chinese"] and not CJK.search(args.title + body):
            raise Stop("PR title and body contain no Chinese")
        if args.queue and not existing:
            line = queue_line(cfg, args.queue)
            if "pr=new" not in line:
                raise Stop("queue line %s does not carry {pr=new}: %s" % (args.queue, line))
            if not re.search(r"^Queue:\s*%s\b" % re.escape(args.queue), body, re.M):
                body = body.rstrip("\n") + "\n\nQueue: %s\n" % args.queue
    if body is not None and ruling:
        body = body.rstrip("\n") + "\n\nOpened under %s\n" % ruling
    used = None
    if args.new and not existing:
        used = check_pr_budget(args, cfg, gh, base, head, getattr(args, "is_wave", False))
        if used:
            body = body.rstrip("\n") + ("\n\n开 PR 例外：%s\n" if cfg["pr_text_chinese"] else "\n\nPR budget exception: %s\n") % used[0]
    tests = ensure_tests(args, cfg, base, head)
    if args.into_pr:
        num, url = args.into_pr, "(existing PR)"
        if not pushed:
            run(["git", "push", "origin", "%s:refs/heads/%s" % (head, pr_branch)], write=True, net=True)
    else:
        run(["git", "push", "origin", "%s:refs/heads/%s" % (head, args.branch)], write=True, net=True)
        run(["git", "branch", "--set-upstream-to=origin/" + args.branch, args.branch], check=False, write=True)
        if existing:
            num, url = existing["number"], existing["url"]
        else:
            cmd = gh + ["pr", "create", "--head", args.branch, "--base", base_name, "--title", args.title, "--body-file", "-"]
            if args.draft:
                cmd.append("--draft")
            out = run(cmd, write=True, stdin=body, net=True).strip()
            m = re.search(r"/pull/(\d+)", out)
            if DRY:
                num, url = "<new>", "(dry run)"
            elif m:
                num, url = int(m.group(1)), out.splitlines()[-1]
            else:
                raise Stop("could not read the PR number from gh output: %s" % out, 5)
    args.published = num
    if not DRY:
        try:
            line = identity_note(cfg, "origin/" + cfg["default_base"], head)
            if line:
                print("collect-to-pr: " + line)
        except Exception as e:
            print("collect-to-pr: identity check skipped: %s" % e, file=sys.stderr)
    if used and not DRY:
        log_exception(args.branch, used[0], used[1])
    failed = []
    for task in args.retire:
        try:
            run(tool("COLLECT_LOCAL_AGENTS_RUN") + ["retire", "--repo", args.repo, task, "--reason", "collected into #%s (%s)" % (num, head[:7])], write=True)
        except Stop as e:
            failed.append("retire %s: %s" % (task, e))
    note = ""
    if args.queue:
        try:
            line = queue_line(cfg, args.queue)
            if "pr=new" in line:
                run(tool("COLLECT_RECORDS") + ["task-update", cfg["queue_record"], "--replace", line, opened_line(cfg, line, num)], write=True)
            else:
                note = "; queue %s had no {pr=new}, left unchanged" % args.queue
                print("note: queue line %s has no {pr=new}; left unchanged" % args.queue)
        except Stop as e:
            failed.append("queue: %s" % e)
    print("PR #%s %s head %s; tests %s; retired %s%s" % (num, url, head[:7], tests, ",".join(args.retire) or "none", note))
    for f in failed:
        print("collect-to-pr: after-publish step failed (rerun to retry): %s" % f, file=sys.stderr)
    return 6 if failed else 0


def wave_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("wave_tool", WAVE_TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def publish_wave(args):
    """A closed wave as one PR from its integration branch; member branches are never pushed."""
    wv = wave_module()
    try:
        w, plan = wv.publish_plan(args.wave)
    except wv.Refuse as e:
        raise Stop(str(e))
    v = wv.current_pass(w)
    expect = v["integration"] if v else w["integration"]["head"]
    head = wv.git("rev-parse", "--verify", "-q", w["integration"]["ref"] + "^{commit}", check=False).stdout.strip()
    if not head:
        raise Stop("integration ref %s of wave %s is missing; rebuild it with wave.py close %s" % (w["integration"]["ref"], args.wave, args.wave))
    if head != expect:
        raise Stop("integration of wave %s is at %s, not the recorded %s; rebuild it with wave.py close %s" % (args.wave, head[:10], expect[:10], args.wave))
    spec = {}
    if args.spec:
        spec = json.load(sys.stdin if args.spec == "-" else open(args.spec, encoding="utf-8"))
    if not w.get("pr") and not (spec.get("title") and spec.get("body")):
        raise Stop("wave %s needs title and body in --spec for its one PR" % args.wave)
    cfg = load_config(args.repo)
    items = [i for m in plan for i in m["items"]]
    branch = "wave/" + args.wave
    if wv.git("rev-parse", "-q", "--verify", "refs/heads/" + branch, check=False).returncode == 0:
        if wv.head_of(branch) != head:
            raise Stop("branch %s exists at %s, not the integration %s" % (branch, wv.head_of(branch)[:10], head[:10]))
    elif not DRY:
        wv.git("branch", branch, head)
    marker = os.path.join(wv.markers_dir(), head) if wv.CFG["pass_marker_dir"] else ""
    if not DRY and marker and not os.path.exists(marker):
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w") as f:
            f.write(("wave %s pass on integration %s\n" if v else "wave %s integration %s\n") % (args.wave, head))
    body = spec.get("body")
    if body and items and not re.search(r"^Queue:", body, re.M):
        body = body.rstrip("\n") + "\n\nQueue: %s\n" % ", ".join(items)
    sub = argparse.Namespace(repo=args.repo, branch=branch, into_pr=w.get("pr"), new=not w.get("pr"), draft=bool(spec.get("draft")),
                             title=spec.get("title"), body_file=None, body_text=body, base=None, queue=None,
                             retire=[m["task"] for m in plan if m["task"]], tests=["auto"], dry_run=args.dry_run, owner_ruling=None, is_wave=True)
    print("wave %s: one PR from %s at %s (%d members; member branches are not pushed)" % (args.wave, branch, head[:10], len(plan)))
    if DRY:
        count = work_pr_count(cfg, tool("COLLECT_GH"))
        print("collect-to-pr: budget: count %d/%d in %dh, decision: wave, counts only" % (count, cfg["pr_budget"]["per_window"], cfg["pr_budget"]["window_h"]))
        return 0
    wt, temp = wv.worktree_of(branch), ""
    if not wt:
        wt = temp = os.path.join(wv.WAVE_DIR, "wt", args.wave + "-publish")
        wv.git("worktree", "add", "-q", temp, branch)
    home = os.getcwd()
    os.chdir(wt)
    try:
        rc = publish(sub)
    finally:
        os.chdir(home)
        if temp:
            wv.git("worktree", "remove", "--force", temp, check=False)
    num = getattr(sub, "published", None)
    if num is None:
        return rc
    with wv.locked():
        w = wv.load(args.wave)
        w.update(pr=int(num), published_at=wv.iso(time.time()), state="published")
        wv.save(w)
    failed = []
    for qid in items if cfg["queue_record"] else []:
        try:
            line = queue_line(cfg, qid)
            if "pr=new" in line:
                run(tool("COLLECT_RECORDS") + ["task-update", cfg["queue_record"], "--replace", line, opened_line(cfg, line, num)], write=True)
        except Stop as e:
            failed.append("queue %s: %s" % (qid, e))
    for f in failed:
        print("collect-to-pr: after-publish step failed (rerun to retry): %s" % f, file=sys.stderr)
    return rc or (6 if failed else 0)


if __name__ == "__main__":
    sys.exit(main())
