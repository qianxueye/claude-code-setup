#!/usr/bin/python3
"""Publish a collected local branch into a PR: tests, push, PR, retire runs, optional queue line; --wave publishes a closed wave as one PR.

--new opens a PR only where open PRs and git ancestry allow it (decide_new); --owner-ruling lifts the stacked-follow-up refusals
only with the Owner's signature by a security key with a touch (--owner-signature, check_owner_signature).

A new work PR is refused past the rolling opening budget or under the minimum size (check_pr_budget; config pr_budget); a wave PR only counts.

Exit codes: 2 usage or config, 3 precondition, 4 tests failed, 5 publish failed, 6 after-publish step failed.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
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
CHECK_DIR = os.environ.get("COLLECT_CHECK_DIR") or os.path.join(TOOLS, "collect-to-pr-check")  # one merge checkout per repo key and branch
BUDGET_KINDS = ("main-red", "p0", "migration-step")
# plain configuration: fallbacks for the pr_budget block of collect-to-pr.json; hold_tag marks a budget hold in a queue note,
# hold_ruling (when set) is cited as ruling:<id> so the work source honours the [later] line
BUDGET_DEFAULTS = {"window_h": 24, "per_window": 12, "min_lines": 40, "exclude_prefixes": ["batch/"], "count_from": None,
                   "hold_tag": "pr-budget-hold", "hold_ruling": ""}
WEB_RUNNER_DIR = "webadmin"  # the one directory node-check.py web builds and tests
LIST_LIMIT = 300  # plain configuration: most PRs one budget count reads; a full page refuses
WATCH_TIMEOUT_S = 120  # plain configuration: seconds the work-owed report refresh may run


class Stop(Exception):
    def __init__(self, msg, code=3):
        super().__init__(msg)
        self.code = code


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
    _check_test_config(cfg)
    return cfg


def _check_test_config(cfg):
    """Exit 2 on a present but malformed push_checks, src_roots, web_dir or scan_tests; an absent key takes its documented default.

    Presence and type are checked apart, so a falsy value of the wrong type (scan_tests: {}, web_dir: false) is an error, never "off"."""
    def argv(c):
        try:
            return isinstance(c, str) and bool(shlex.split(c))
        except ValueError:
            return False
    rules = {"push_checks": ([], lambda v: isinstance(v, list) and all(argv(c) for c in v), "a list of non-empty command strings"),
             "src_roots": ([], lambda v: isinstance(v, list) and all(isinstance(r, str) and r for r in v), "a list of directory names"),
             "web_dir": (None, lambda v: v is None or v == WEB_RUNNER_DIR,
                         "null or %s (node-check.py web tests only %s/)" % (WEB_RUNNER_DIR, WEB_RUNNER_DIR)),
             "scan_tests": (None, lambda v: v is None or (isinstance(v, dict) and set(v) == {"marker", "args"} and isinstance(v["marker"], str)
                                                          and bool(v["marker"]) and isinstance(v["args"], list) and all(isinstance(a, str) for a in v["args"])),
                            'null or {"marker": text, "args": [strings]}')}
    for key, (default, ok, want) in rules.items():
        if key not in cfg:
            cfg[key] = default
        elif not ok(cfg[key]):
            raise Stop("%s is %s; it must be %s" % (key, json.dumps(cfg[key]), want), 2)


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


def source_tests(base, branch, tests_dir, cap=40, src_roots=()):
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
        rel = next((f[len(r) + 1:] for r in src_roots if f.startswith(r + "/")), f)  # tests import app.x, not src.app.x
        mod = rel[:-3].replace("/", ".")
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


def changed_paths(base, head):
    """Paths changed in base...head, read NUL-delimited so quoted (non-ASCII) names stay exact."""
    return [f for f in git("diff", "-z", "--name-only", "%s...%s" % (base, head)).split("\0") if f]


@contextlib.contextmanager
def check_tree(cfg, head, key, branch):
    """Yield (dir, label) for the push checks and scan step: head merged with origin/<default_base> as the member precheck builds it.

    No such branch on origin, a conflict, or a merge that cannot be checked out yields this worktree's head with the reason printed.
    The checkout path is stable per repo key and branch (one build-node work dir each) and locked for the whole check."""
    top = git("rev-parse", "--show-toplevel")
    main = "origin/" + cfg["default_base"]
    alone = (top, "head %s" % head[:7])
    if not (cfg["push_checks"] or cfg["scan_tests"]):
        yield alone
        return
    if not git("ls-remote", "origin", "refs/heads/" + cfg["default_base"], net=True):
        print("collect-to-pr: check tree: head %s alone; origin has no branch %s" % (head[:7], cfg["default_base"]))
        yield (top, "head %s alone (origin has no branch %s)" % (head[:7], cfg["default_base"]))
        return
    git("fetch", "origin", cfg["default_base"], net=True)
    m = subprocess.run(["git", "merge-tree", "--write-tree", main, head], capture_output=True, text=True)
    tree = m.stdout.split("\n", 1)[0].strip()
    if m.returncode or not tree:
        why = "conflicts with %s" % main if m.returncode == 1 else "git merge-tree failed (exit %d)" % m.returncode
        print("collect-to-pr: check tree: head %s alone; the merge %s" % (head[:7], why))
        yield (top, "head %s alone (the merge %s)" % (head[:7], why))
        return
    main_sha = git("rev-parse", main)
    if tree == git("rev-parse", head + "^{tree}"):
        print("collect-to-pr: check tree: head %s; its merge with %s %s changes nothing" % (head[:7], main, main_sha[:9]))
        yield alone
        return
    label = "head %s merged with %s %s" % (head[:7], main, main_sha[:9])
    if DRY:
        print("collect-to-pr: check tree: %s (tree %s; dry run, not checked out)" % (label, tree[:9]))
        yield (top, label)
        return
    ident = {"GIT_AUTHOR_NAME": "collect-to-pr", "GIT_AUTHOR_EMAIL": "collect-to-pr@localhost",
             "GIT_COMMITTER_NAME": "collect-to-pr", "GIT_COMMITTER_EMAIL": "collect-to-pr@localhost"}
    c = subprocess.run(["git", "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", main_sha, "-p", head, "-m", "collect-to-pr check merge"],
                       capture_output=True, text=True, env=dict(os.environ, **ident))
    os.makedirs(CHECK_DIR, exist_ok=True)
    path = os.path.join(CHECK_DIR, "%s-%s" % (re.sub(r"[^\w.-]", "_", key), hashlib.sha1(branch.encode()).hexdigest()[:12]))
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a second publish of this branch waits here; another branch has another path
        subprocess.run(["git", "worktree", "remove", "--force", path], capture_output=True)  # reset: a killed run may have left it
        shutil.rmtree(path, ignore_errors=True)
        add = None if c.returncode else subprocess.run(["git", "worktree", "add", "-q", "--force", "--detach", path, c.stdout.strip()],
                                                       capture_output=True, text=True)
        if add is None or add.returncode:
            err = (c.stderr if add is None else add.stderr).strip().splitlines()
            why = "checking out the merge with %s failed: %s" % (main, err[-1] if err else "?")
            print("collect-to-pr: check tree: head %s alone; %s" % (head[:7], why))
            yield (top, "head %s alone (%s)" % (head[:7], why))
            return
        print("collect-to-pr: check tree: %s (%s)" % (label, path))
        try:
            yield (path, label)
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", path], capture_output=True)
            shutil.rmtree(path, ignore_errors=True)


def push_checks(cfg, checked):
    """Run the cheap checks the merge queue's member precheck refuses on (plain configuration: push_checks) in check_tree's dir; any failure refuses."""
    top, label = checked
    for c in cfg["push_checks"]:
        if DRY:
            print("[dry-run] %s  (on %s)" % (c, label))
            continue
        try:
            p = subprocess.run(shlex.split(c), capture_output=True, text=True, cwd=top)
        except OSError as e:
            raise Stop("push check could not run on %s: %s: %s" % (label, c, e), 4)
        if p.returncode:
            raise Stop("push check failed on %s: %s\n%s" % (label, c, (p.stdout + p.stderr)[-1200:]), 4)


def _test_cmd(cfg):
    """The pytest command prefix: test_cmd runs tests here with the repository's own command, otherwise node-check on a build node."""
    local = cfg.get("test_cmd")
    return (shlex.split(local) if isinstance(local, str) else list(local)) if local else tool("COLLECT_NODE_CHECK") + ["test", "--clean", "pytest"]


def ensure_tests(args, cfg, base, head, checked):
    """Targeted pytest (skipped by a pass marker), the web check on changed web files and the scan step on check_tree's dir; a marker skips pytest only."""
    top = git("rev-parse", "--show-toplevel")
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    marked = next((k for k in cfg["marker_dirs"] if os.path.exists(os.path.join(common, k, head))), None)  # read before any run writes one
    wd = cfg["web_dir"]
    web = [f for f in changed_paths(base, args.branch) if wd and f.startswith(wd + "/") and os.path.exists(os.path.join(top, f))]
    files = []
    if not marked:
        files = source_tests(base, args.branch, cfg["tests_dir"], cfg["max_test_files"], cfg["src_roots"]) if args.tests == ["auto"] else args.tests
        if not files and not web:
            raise Stop("no test file maps to the changed files; pass --tests <files...> explicitly")
    parts = ["skipped pytest, %s marker exists for %s" % (marked, head[:7])] if marked else []
    if web:
        wcmd = tool("COLLECT_NODE_CHECK") + ["web", "--files"] + web
        if DRY:
            print("[dry-run] " + " ".join(shlex.quote(c) for c in wcmd))
        else:
            w = subprocess.run(wcmd, capture_output=True, text=True)
            if w.returncode:
                raise Stop("web tests failed:\n" + (w.stdout + w.stderr)[-1500:], 4)
        parts.append("web %s, %d changed file(s)" % ("dry run" if DRY else "passed", len(web)))
    if files:
        cmd = _test_cmd(cfg) + files
        if DRY:
            print("[dry-run] " + " ".join(shlex.quote(c) for c in cmd))
        else:
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode:
                raise Stop("tests failed:\n" + (p.stdout + p.stderr)[-1500:], 4)
        parts.append("%s, %d file(s)" % ("dry run" if DRY else "passed", len(files)))
    return "; ".join(parts) + scan_tests(cfg, checked)


def scan_tests(cfg, checked):
    """Run the member precheck's whole-tree scan step (plain configuration: scan_tests), which targeted selection never picks, in check_tree's dir."""
    sc = cfg["scan_tests"]
    if sc is None:
        return ""
    top, label = checked
    files = sorted(os.path.relpath(os.path.join(d, f), top) for d, _, fs in os.walk(os.path.join(top, cfg["tests_dir"]))
                   for f in fs if TEST_FILE.match(f) and sc["marker"] in open(os.path.join(d, f), encoding="utf-8", errors="replace").read())
    if not files:  # pytest with no file would collect the whole suite, or exit 5 under -m
        return "; scan step: no test file carries %s" % sc["marker"]
    cmd = _test_cmd(cfg) + sc["args"] + files
    if DRY:
        print("[dry-run] scan step, %d file(s) (on %s)" % (len(files), label))
        return ""
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=top)  # node-check takes its worktree from the cwd
    if p.returncode:
        raise Stop("scan tests failed on %s:\n%s" % (label, (p.stdout + p.stderr)[-1500:]), 4)
    return "; scan step passed on %s, %d file(s)" % (label, len(files))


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


def check_pr_budget(args, cfg, gh, base, head, is_wave):
    """Decide whether a new PR may open (count, budget, size); return (exception kind, count) when one was used, raise Stop(3) to refuse."""
    b = cfg["pr_budget"]
    count = work_pr_count(cfg, gh) if b["per_window"] is not None else None  # null per_window: no rolling count cap
    size = diff_lines(base, head)
    kind = getattr(args, "budget_exception", None)
    over, small = count is not None and count >= b["per_window"], size < b["min_lines"]
    reasons = []
    if over and not is_wave:
        reasons.append("%d PRs opened in the last %dh, budget %d" % (count, b["window_h"], b["per_window"]))
    if small and not is_wave:
        reasons.append("diff is %d lines, minimum %d" % (size, b["min_lines"]))
    decision = "wave, counts only" if is_wave else "exception " + kind if kind and reasons else "refuse" if reasons else "allow"
    print("collect-to-pr: budget: count %s/%s in %dh, size %d (min %d), decision: %s" % (count, b["per_window"], b["window_h"], size, b["min_lines"], decision))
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
        git("fetch", "origin", pr_branch, base_name, net=True)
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
    top = git("rev-parse", "--show-toplevel")
    absent = [] if args.tests == ["auto"] else [f for f in args.tests if not os.path.exists(os.path.join(top, f.split("::")[0]))]
    if absent:
        raise Stop("--tests names path(s) absent in the worktree: %s" % " ".join(absent), 2)
    with check_tree(cfg, head, args.repo, args.branch) as checked:
        push_checks(cfg, checked)
        tests = ensure_tests(args, cfg, base, head, checked)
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
        count = work_pr_count(cfg, tool("COLLECT_GH")) if cfg["pr_budget"]["per_window"] is not None else None
        print("collect-to-pr: budget: count %s/%s in %dh, decision: wave, counts only" % (count, cfg["pr_budget"]["per_window"], cfg["pr_budget"]["window_h"]))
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
