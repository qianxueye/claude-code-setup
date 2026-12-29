#!/usr/bin/env python3
"""Run a repository's preflight, web and test selectors on a free build node (NODE_CHECK_NODES; this machine only with an explicit --node, or with NODE_CHECK_LOCAL_AUTO=1)."""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time

TOOLS = os.path.dirname(os.path.realpath(__file__))
CONFIG_PATH = os.environ.get("NODE_CHECK_CONFIG") or os.path.join(TOOLS, "node-check.json")  # repos: per clone name, go and npm test kinds
LOG_DIR = os.path.join(TOOLS, "node-check-logs")
HOOKS = os.path.join(TOOLS, "git-hooks", os.environ.get("NODE_CHECK_REPO", "repo"))
LOCAL_NODE = os.environ.get("NODE_CHECK_LOCAL", "local")
NODES = (*filter(None, os.environ.get("NODE_CHECK_NODES", "node1,node2,node3").split(",")), LOCAL_NODE)
LOCAL_AUTO = os.environ.get("NODE_CHECK_LOCAL_AUTO") == "1"  # otherwise the local node takes work only through --node
GIT_HOOK_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
LOCAL_HOST = {"local": True, "nc": "node-check-local", "env": {}}
MAX_LOAD = {LOCAL_NODE: float(os.cpu_count() or 1)}
#: Checks one node runs at once; each slot has its own lock, work dir and refs. A pytest check uses about one core.
SLOTS = {LOCAL_NODE: 1}
REMOTE_SLOTS = 3
BUSY_RC = 75
WT_IDLE_HOURS = 12
WT_MIN_FREE_GB = 100
RUNNER_MARK_RE = re.compile(r"NC-RUNNER (exit|stalled|lost-stdin)(?: (\d+))?\s*$")
JUNIT_MARK_RE = re.compile(r"NC-PYTEST tests=(\d+) failures=(\d+) errors=(\d+) skipped=(\d+)\s*$")
JUNIT_SUM = r'''import sys, xml.etree.ElementTree as E
try:
    r = E.parse(sys.argv[1]).getroot()
    t = {k: sum(int(s.get(k) or 0) for s in r.iter("testsuite")) for k in ("tests", "failures", "errors", "skipped")}
    print("\nNC-PYTEST tests=%(tests)d failures=%(failures)d errors=%(errors)d skipped=%(skipped)d" % t)
except Exception:
    pass
'''
PYTEST_SUMMARY_RE = re.compile(r"^\W*(\d+ (passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b.*|no tests ran\b.*) in [\d.]+s")
PYTEST_EXIT = {1: ("FAIL", "tests failed"), 2: ("ERROR", "run interrupted"), 3: ("ERROR", "pytest internal error"),
               4: ("ERROR", "pytest usage error"), 5: ("ERROR", "no tests collected")}
SECRET_RE = re.compile(r"(^|/)(\.env[^/]*|[^/]*\.(pem|key|secrets?))$")
RUN_DIR = os.path.expanduser("~/.cache/node-check-runs")
RUN_KEEP_S = 7 * 86400
RUN = None
PY_SYNC = "uv sync --frozen --extra dev --extra structure --extra charts"

spec = importlib.util.spec_from_file_location("local_agents_run", os.path.join(TOOLS, "local-agents-run.py"))
cl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cl)
spec = importlib.util.spec_from_file_location("pytest_failures", os.path.join(TOOLS, "pytest_failures.py"))
pfail = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pfail)

RUNNER = r'''import os, select, signal, subprocess, sys, time
stall, cmd = int(sys.argv[1]), sys.argv[2:]
p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
def secs(t):
    d, _, t = t.rpartition("-")
    n = 0.0
    for x in t.split(":"):
        n = n * 60 + float(x)
    return n + (86400 * int(d) if d else 0)
def tree_cpu(root):
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,time="], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    kids, cpu = {}, {}
    for ln in out.splitlines():
        f = ln.split()
        if len(f) == 3:
            try:
                kids.setdefault(int(f[1]), []).append(int(f[0]))
                cpu[int(f[0])] = secs(f[2])
            except ValueError:
                pass
    todo, seen = [root], set()
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo.extend(kids.get(n, []))
    return sum(cpu.get(n, 0.0) for n in seen)
def stop(code):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except OSError:
            pass
        try:
            p.wait(5)
            break
        except subprocess.TimeoutExpired:
            pass
    sys.exit(code)
out = p.stdout.fileno()
last_act, last_cpu, next_ps = time.time(), None, 0
while True:
    fds = [0, out] if out is not None else [0]
    r, _, _ = select.select(fds, [], [], 1)
    if 0 in r and os.read(0, 1) == b"":
        print("\nNC-RUNNER lost-stdin", flush=True)
        stop(143)
    if out in r:
        data = os.read(out, 65536)
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            last_act = time.time()
        else:
            out = None
    if out is None and p.poll() is not None:
        break
    if p.poll() is not None and not r:
        break
    now = time.time()
    if now >= next_ps:
        next_ps = now + max(1, min(5, stall / 4.0))
        cpu = tree_cpu(p.pid)
        if cpu is not None and cpu != last_cpu:
            last_act = now
        last_cpu = cpu
    if now - last_act > stall:
        print("\nnode-check: stalled: no output and no CPU for %d s\nNC-RUNNER stalled" % stall, flush=True)
        stop(124)
code = p.wait()
code = code if code >= 0 else 128 - code
print("\nNC-RUNNER exit %d" % code, flush=True)
sys.exit(code)
'''

LOCK_SCRIPT = r'''NC=$HOME/$1; shift; mkdir -p "$NC"; i=0; busy=""; keys=("$@")
while [ $i -lt @SLOTS@ ]; do
  if [ $i -eq 0 ]; then L=$NC/lock; else L=$NC/lock.$i; fi
  if mkdir "$L" 2>/dev/null; then
    trap 'rm -rf "$L"' EXIT HUP INT TERM
    python3 - "$NC" "$L" "$$" "${keys[i]}" <<'NCPY' || exit 1
import fcntl, sys
from pathlib import Path

nc, lock, pid, key = sys.argv[1:]
with (Path(nc) / "wt-prune.lock").open("a") as guard:
    fcntl.flock(guard, fcntl.LOCK_EX)
    (Path(lock) / "key").write_text(key + "\n")
    (Path(lock) / "pid").write_text(pid + "\n")
NCPY
    echo "LOCKED $i $HOME"
    cat >/dev/null
    exit 0
  fi
  h=$(cat "$L/pid" 2>/dev/null)
  if [ -n "$h" ] && ! kill -0 "$h" 2>/dev/null; then rm -rf "$L"; continue; fi
  if [ -z "$h" ] && [ -n "$(find "$L" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then rm -rf "$L"; continue; fi
  busy="$busy ${h:-?}"; i=$((i+1))
done
echo "BUSY$busy"; exit 75
'''

WT_PRUNE_SCRIPT = r'''import fcntl, os, shutil, signal, subprocess, sys, time
from pathlib import Path


def free_kib(nc):
    output = subprocess.check_output(["df", "-Pk", str(nc)], text=True)
    return int(output.splitlines()[-1].split()[3])


signal.alarm(55)
sys.tracebacklimit = 0
nc_name, node, current, idle_hours, min_free_gb = sys.argv[1:]
nc = Path.home() / nc_name
cutoff = time.time() - int(idle_hours) * 3600
minimum = int(min_free_gb) * 1024 * 1024
idle = space = 0

# Key publication and removal share this guard so a new slot cannot start using a candidate.
with (nc / "wt-prune.lock").open("a") as guard:
    fcntl.flock(guard, fcntl.LOCK_EX)
    protected = {current}
    for lock in [nc / "lock", *nc.glob("lock.*")]:
        try:
            pid = int((lock / "pid").read_text())
            if pid <= 0:
                continue
            os.kill(pid, 0)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            pass
        protected.add((lock / "key").read_text().strip())

    candidates = sorted((path.stat().st_mtime, path) for path in (nc / "wt").glob("*")
                        if path.name not in protected and not path.is_symlink() and path.is_dir())
    for mtime, path in candidates:
        if mtime >= cutoff:
            break
        shutil.rmtree(path)
        idle += 1

    free = free_kib(nc)
    for _, path in candidates[idle:]:
        if free >= minimum:
            break
        shutil.rmtree(path)
        space += 1
        free = free_kib(nc)

print("wt prune %s: removed %d (idle), %d (space), free %dG" % (node, idle, space, free // (1024 * 1024)))
'''


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def prune_runs(now):
    """Delete run records finished (or, for a dead pid, started) more than RUN_KEEP_S ago."""
    try:
        names = os.listdir(RUN_DIR)
    except OSError:
        return
    for n in names:
        path = os.path.join(RUN_DIR, n)
        try:
            if not n.endswith(".json"):
                continue
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                continue
            t = d.get("finished_at")
            if not isinstance(t, (int, float)):
                pid, t = d.get("pid"), d.get("started_at")
                if not isinstance(pid, int) or not isinstance(t, (int, float)) or pid_alive(pid):
                    continue
            if now - t > RUN_KEEP_S:
                os.unlink(path)
        except (OSError, ValueError):
            continue


class RunRecord:
    """One JSON file per invocation, read by `local-agents-run.py status` for the /codex pane."""

    def __init__(self, cmd, worktree, head, uncommitted, log, wait_s, stall_s):
        now = time.time()
        self.path = os.path.join(RUN_DIR, "%s-%d.json" % (time.strftime("%Y%m%d%H%M%S"), os.getpid()))
        self.data = {"v": 1, "claude_session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "pid": os.getpid(), "cmd": cmd,
                     "worktree": worktree, "head": head, "uncommitted": uncommitted, "state": "waiting", "node": None,
                     "started_at": now, "node_at": None, "finished_at": None, "deadline": now + wait_s + RUN_KEEP_S,
                     "exit_code": None, "summary": "", "log": log}
        prune_runs(now)
        self.save()

    def save(self, **upd):
        self.data.update(upd)
        tmp = self.path + ".tmp"
        try:
            os.makedirs(RUN_DIR, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def finish(self, code):
        self.save(state="done", exit_code=code, finished_at=time.time())


def fail(msg, rc=2):
    print("node-check: " + msg, file=sys.stderr)
    sys.exit(rc)


def git(wt, *args, check=True, raw=False):
    r = subprocess.run(["git", "-C", wt] + list(args), capture_output=True)
    if check and r.returncode:
        fail("git %s failed in %s: %s" % (" ".join(args[:2]), wt, r.stderr.decode(errors="replace").strip()[:200]))
    return r.stdout if raw else r.stdout.decode(errors="replace").strip()


def load_all_hosts():
    hosts = dict(cl.load_hosts())
    hosts[LOCAL_NODE] = LOCAL_HOST
    return hosts


def nc_name(host):
    return host.get("nc", "node-check")


def argv(host, cmd):
    """Command line that runs cmd on the node: bash here for the local node, ssh otherwise."""
    if host.get("local"):
        # A git hook exports GIT_DIR and GIT_INDEX_FILE; left set, the node's git commands act on the caller's repository.
        unset = [a for v in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME") + GIT_HOOK_ENV for a in ("-u", v)]
        return ["env"] + unset + ["bash", "-c", cmd]
    return ["ssh"] + cl.SSH_OPTS + [host["ssh"], cmd]


def run(host, cmd, stdin=None, timeout=30):
    if not host.get("local"):
        return cl.ssh_run(host, cmd, stdin, timeout)
    args = argv(host, cmd)
    try:
        return subprocess.run(args, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, b"", b"timed out after %d s" % timeout)
    except OSError as e:
        return subprocess.CompletedProcess(args, 127, b"", str(e).encode())


NCPU = {}  # core count of each probed remote node; an automatic pick skips a node whose load is at or above it


def probe_load(name, hosts):
    if hosts[name].get("local"):
        return os.getloadavg()[0], ""
    r = cl.ssh_run(hosts[name], "uptime; getconf _NPROCESSORS_ONLN", timeout=15)
    if r.returncode:
        return None, cl.ssh_err(r)
    text = cl.ssh_text(r)
    cores = re.search(r"^(\d+)\s*$", text, re.M)
    if cores:
        NCPU[name] = int(cores.group(1))
    m = re.search(r"load averages?: ([\d.]+)", text)
    return (float(m.group(1)) if m else 999.0), ""


def slots(name):
    return SLOTS.get(name, REMOTE_SLOTS)


DRAINED = os.path.join(TOOLS, "node-check.drained")  # one node name per line; listed nodes take no automatic work


def drained():
    """Nodes the Owner took out of rotation; an explicit --node still reaches them."""
    try:
        with open(DRAINED) as fh:
            return {ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")}
    except OSError:
        return set()


def slot_key(key, slot):
    return "%s.s%d" % (key, slot) if slot else key


def acquire(hosts, want, wait_s, key, need=None):
    """Return (name, home, holder Popen, slot) for the first free slot on a reachable node, retrying until wait_s."""
    if want and want not in hosts:
        fail("unknown node %r; next: use one of %s" % (want, ", ".join(NODES)))
    deadline = time.time() + wait_s
    first = True
    while True:
        unreachable, busy, ranked = [], [], []
        for n in ([want] if want else [x for x in NODES if (x != LOCAL_NODE or LOCAL_AUTO) and x in hosts and x not in drained()
                                       and (not need or hosts[x].get(need))]):
            load, err = probe_load(n, hosts)
            if load is None:
                unreachable.append("%s (%s)" % (n, err))
            elif not want and n in NCPU and load >= NCPU[n]:
                busy.append("%s (load %.1f at or over its %d cores)" % (n, load, NCPU[n]))
            elif n in MAX_LOAD and load >= MAX_LOAD[n]:
                busy.append("%s (load %.1f at or over limit %.0f)" % (n, load, MAX_LOAD[n]))
            else:
                ranked.append((load, n))
        for load, n in sorted(ranked):
            h = hosts[n]
            count = slots(n)
            script = LOCK_SCRIPT.replace("@SLOTS@", str(count))
            cmd = shlex.join(["bash", "-c", script, "--", nc_name(h), *(slot_key(key, i) for i in range(count))])
            p = subprocess.Popen(argv(h, cmd),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            line = p.stdout.readline().decode(errors="replace").strip()
            if line.startswith("LOCKED "):
                _, slot, home = line.split(" ", 2)
                return n, home, p, int(slot)
            p.wait()
            busy.append("%s (%s)" % (n, line or "no answer"))
        if not ranked and not busy and need and not unreachable:
            fail("no build node has %s (host flag \"%s\" in %s); next: set it on a node with the toolchain, or --node" % (need, need, cl.HOSTS_PATH), 3)
        if not ranked and not busy:
            fail("no build node reachable: %s; next: ssh <node> true" % "; ".join(unreachable), 3)
        if time.time() >= deadline:
            fail("no build node free: busy %s%s; next: retry later or raise --wait" % ("; ".join(busy), "; unreachable " + "; ".join(unreachable) if unreachable else ""), 3)
        if first:
            print("node-check: all nodes busy (%s); waiting up to %ds" % ("; ".join(busy), wait_s), flush=True)
            first = False
        time.sleep(15)


def worktree_facts(wt):
    top = git(wt, "rev-parse", "--show-toplevel")
    common = git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = os.path.basename(os.path.dirname(common.rstrip("/"))) or "repo"
    key = "%s-%s" % (re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(top)), hashlib.sha1(top.encode()).hexdigest()[:8])
    return top, common, repo, key


def ship_files(top):
    """(files to ship, files to delete) so the node tree equals the worktree; secrets are never listed."""
    changed = git(top, "diff", "--name-only", "-z", "--diff-filter=ACMRT", "HEAD", raw=True).decode().split("\0")
    other = git(top, "ls-files", "-z", "--others", "--exclude-standard", raw=True).decode().split("\0")
    gone = git(top, "diff", "--name-only", "-z", "--diff-filter=D", "HEAD", raw=True).decode().split("\0")
    files = sorted({f for f in changed + other if f and not SECRET_RE.search(f) and os.path.lexists(os.path.join(top, f))})
    return files, sorted(f for f in gone if f)


def prune_wt(host, node, key, log):
    cmd = shlex.join([
        "python3", "-", nc_name(host), node, key,
        os.environ.get("NODE_CHECK_WT_IDLE_HOURS", str(WT_IDLE_HOURS)),
        os.environ.get("NODE_CHECK_WT_MIN_FREE_GB", str(WT_MIN_FREE_GB)),
    ])
    r = run(host, cmd, WT_PRUNE_SCRIPT.encode(), timeout=60)
    if r.returncode:
        detail = " ".join(cl.ssh_err(r).split())
        log.write("wt prune %s: failed (exit %d): %s\n" % (node, r.returncode, detail))
    else:
        log.write(cl.ssh_text(r))
    log.flush()


def node_sync(host, home, top, repo, key, dirty, log, slot=0):
    """Send HEAD and origin/main to the node store, check HEAD out in the per-worktree, per-slot dir, overlay uncommitted files."""
    ncdir = "%s/%s" % (home, nc_name(host))
    key, om_ref = slot_key(key, slot), slot_key("origin-main", slot)
    store, wdir = "%s/store/%s.git" % (ncdir, repo), "%s/wt/%s" % (ncdir, key)
    head = git(top, "rev-parse", "HEAD")
    om = git(top, "rev-parse", "--verify", "--quiet", "origin/main", check=False)
    r = run(host, "mkdir -p %s && { [ -d %s ] || git init -q --bare %s; }" % (shlex.quote(ncdir + "/store"), shlex.quote(store), shlex.quote(store)), timeout=60)
    if r.returncode:
        fail("cannot prepare the node store: " + cl.ssh_err(r), 3)
    refs = ["+%s:refs/nc/%s" % (head, key)] + (["+%s:refs/nc/%s" % (om, om_ref)] if om else [])
    env = dict(os.environ, GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5")
    p = subprocess.run(["git", "-C", top, "send-pack", "--force", store if host.get("local") else "%s:%s" % (host["ssh"], store)] + refs, capture_output=True, env=env, timeout=900)
    if p.returncode:
        fail("pushing to the node failed: " + p.stderr.decode(errors="replace")[:300], 3)
    q = shlex.quote
    script = "\n".join([
        "set -eu", "mkdir -p %s && cd %s && touch ." % (q(wdir), q(wdir)),
        "[ -d .git ] || { git init -q; echo %s > .git/objects/info/alternates; }" % q(store + "/objects"),
        "git fetch -q %s +refs/nc/%s:refs/nc/head %s" % (q(store), key, "+refs/nc/%s:refs/remotes/origin/main" % om_ref if om else ""),
        "git -c advice.detachedHead=false checkout -qf --detach refs/nc/head", "git clean -fdq", "echo SYNCED"])
    r = run(host, "bash -s", script.encode(), timeout=600)
    if r.returncode or "SYNCED" not in cl.ssh_text(r):
        fail("node checkout failed: " + cl.ssh_err(r) + cl.ssh_text(r)[-200:], 3)
    shipped = 0
    if dirty:
        files, gone = ship_files(top)
        shipped = len(files) + len(gone)
        if files:
            tar = subprocess.Popen(["tar", "-cf", "-", "--null", "-T", "-"], cwd=top, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   env=dict(os.environ, COPYFILE_DISABLE="1"))
            sh = subprocess.Popen(argv(host, "tar -xf - -C %s" % q(wdir)), stdin=tar.stdout)
            tar.stdout.close()
            tar.stdin.write(("\0".join(files) + "\0").encode())
            tar.stdin.close()
            if sh.wait() or tar.wait():
                fail("shipping uncommitted files failed", 3)
        if gone:
            r = run(host, "cd %s && xargs -0 rm -f --" % q(wdir), ("\0".join(gone) + "\0").encode(), timeout=120)
            if r.returncode:
                fail("removing deleted files on the node failed: " + cl.ssh_err(r), 3)
    log.write("[sync] %s dirty=%s files=%d slot=%d\n" % (head[:12], dirty, shipped, slot))
    return wdir


def prelude(host, home, wdir):
    env = ["export %s=%s" % (k, cl.dq(cl.remote_path(v, home))) for k, v in host["env"].items() if "proxy" in k.lower()]
    nc = "$HOME/" + nc_name(host)
    return "\n".join([
        "set -u"] + env + [
        'NC=%s' % nc,
        'export PATH="$NC/tools/uvenv/bin:/opt/homebrew/bin:$PATH"',
        'export UV_PYTHON=/opt/homebrew/bin/python3.13 UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR="$NC/cache/uv" npm_config_cache="$NC/cache/npm"',
        'export PLAYWRIGHT_BROWSERS_PATH="$NC/pw-browsers" TRADING_TEST_PG_REQUIRED=1 TMPDIR="$NC/tmp" PYTHONDONTWRITEBYTECODE=1',
        'export LANG="${LANG:-en_US.UTF-8}"  # initdb refuses an unset locale; ssh forwards LANG only when the caller has one',
        'mkdir -p "$TMPDIR" "$NC/cache"',
        'W=%s; cd "$W" || exit 1' % shlex.quote(wdir),
        'ensure_uv() { [ -x "$NC/tools/uvenv/bin/uv" ] || { echo "== bootstrap uv"; /opt/homebrew/bin/python3.13 -m venv "$NC/tools/uvenv" && "$NC/tools/uvenv/bin/pip" install -q uv || exit 1; }; }',
        'ensure_py() { ensure_uv; h=$(cat uv.lock pyproject.toml | shasum -a 256 | cut -c1-16)',
        '  if [ ! -x .venv/bin/python ] || [ "$(cat .venv/.nc-stamp 2>/dev/null)" != "$h" ]; then echo "== %s"; %s || exit 1; echo "$h" > .venv/.nc-stamp; fi; }' % (PY_SYNC, PY_SYNC),
        'ensure_web() { ( cd "$W/webadmin" || exit 1; h=$(shasum -a 256 package-lock.json | cut -c1-16)',
        '  if [ ! -d node_modules ] || [ "$(cat node_modules/.nc-stamp 2>/dev/null)" != "$h" ]; then echo "== npm ci"; npm ci --no-audit --no-fund || exit 1; echo "$h" > node_modules/.nc-stamp; fi ) || exit 1; }',
        'ensure_chromium() { ( cd "$W/webadmin" || exit 1',
        '  p=$(node -e \'try{process.stdout.write(require("@playwright/test").chromium.executablePath())}catch(e){}\')',
        '  if [ -z "$p" ] || [ ! -e "$p" ]; then echo "== playwright install chromium"; npx playwright install chromium || exit 1; fi ) || exit 1; }',
        'free_port() { python3 -c \'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])\'; }',
        'tick() { date +%s; }',
        # A killed postmaster leaves its 56-byte SysV interlock segment; enough of them exhaust kern.sysv.shmmni and initdb fails.
        'shmclean() { [ "$(uname)" = Darwin ] || return 0; local n=0 x me; me=$(id -un)',
        '  for x in $(ipcs -m -a 2>/dev/null | awk -v u="$me" \'$1=="m" && $5==u && $9==0 && $10==56 && $11+0>0 {print $2":"$11}\'); do',
        '    ps -p "${x#*:}" >/dev/null 2>&1 || { ipcrm -m "${x%%:*}" 2>/dev/null && n=$((n+1)); }; done',
        '  echo "node-check: removed $n orphaned PostgreSQL shared memory segments"; }',
        'shmclean',
    ]) + "\n"


def preflight_phase(top):
    """`push` when the checkout's own run_preflight.py offers that phase, else `cheap`."""
    try:
        with open(os.path.join(top, "scripts", "checks", "run_preflight.py"), encoding="utf-8") as fh:
            m = re.search(r'add_argument\("--phase", choices=\(([^)]*)\)', fh.read())
    except OSError:
        return "cheap"
    return "push" if m and '"push"' in m.group(1) else "cheap"


PG_DSN_VAR = os.environ.get("NODE_CHECK_PG_DSN_VAR", "TEST_PG_DSN")  # the variable the repository's tests read the DSN from
PG_SCRATCH = r"""export PATH=/opt/homebrew/opt/postgresql@16/bin:$PATH
pgd=
pgstop() { [ -z "$pgd" ] || { pg_ctl -D "$pgd/data" -m immediate stop >/dev/null 2>&1; rm -rf "$pgd"; pgd=; }; unset @DSN@ DATABASE_URL; }
pgstart() {
  local port; pgd=$(mktemp -d "${TMPDIR:-/tmp}/nc-pg.XXXXXX") || return 1
  port=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])') || return 1
  env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 initdb -D "$pgd/data" -U postgres --auth=trust -E UTF8 >/dev/null 2>&1 \
    && env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 pg_ctl -D "$pgd/data" -w -l "$pgd/log" -o "-p $port -k '$pgd' -c listen_addresses=127.0.0.1 -c fsync=off -c full_page_writes=off -c synchronous_commit=off" start >/dev/null 2>&1 \
    && createdb -h 127.0.0.1 -p "$port" -U postgres app_test >/dev/null 2>&1 || { echo "node-check: scratch postgres failed to start"; pgstop; return 1; }
  export @DSN@="postgresql+asyncpg://postgres@127.0.0.1:$port/app_test" DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:$port/app_test"
}
trap pgstop EXIT
pgstart || exit 1""".replace("@DSN@", PG_DSN_VAR)


def script_preflight(top, flags, sha, phase="cheap"):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", PG_DSN_VAR):
        fail("NODE_CHECK_PG_DSN_VAR must be a shell variable name, got %r" % PG_DSN_VAR, 2)
    py, docs, web = flags
    lines = ["ensure_py"]
    if web == "true":
        lines.append("ensure_web")
    lines += [PG_SCRATCH, "echo '== run_preflight --phase %s'" % phase,
              ".venv/bin/python scripts/checks/run_preflight.py --phase %s --python %s --docs %s --webadmin %s || exit 1" % ((phase,) + flags)]
    # The push phase runs mypy itself.
    if py == "true" and phase == "cheap":
        lines += ["echo '== mypy'", ".venv/bin/python -m mypy || exit 1"]
    lines.append("echo 'node-check: preflight passed %s'" % sha)
    return "\n".join(lines) + "\n"


def merge_sides(top, mode):
    """(main-side paths, branch-side paths) when HEAD contains origin/main commits its previously pushed head lacks, else None."""
    ok = lambda *a: subprocess.run(["git", "-C", top, *a], capture_output=True).returncode == 0
    if mode == "off":
        return None
    contained = git(top, "merge-base", "HEAD", "origin/main", check=False)
    prev = ""
    for ref in ("@{upstream}", "HEAD^1"):
        cand = git(top, "rev-parse", "--verify", "--quiet", ref, check=False)
        if cand and cand != git(top, "rev-parse", "HEAD") and ok("merge-base", "--is-ancestor", cand, "HEAD"):
            prev = cand
            break
    if not contained or not prev:
        return None
    if mode == "auto" and ok("merge-base", "--is-ancestor", contained, prev):
        return None
    base = git(top, "merge-base", prev, contained, check=False)
    if not base:
        return None
    side = lambda b: [f for f in git(top, "diff", "--name-only", "--no-renames", base, b).splitlines() if f]
    return side(contained), side(prev)


MYPY_DRIFT = r"\[(call-arg|name-defined|import-not-found)\]|Module .* has no attribute"


PM_SELECT = r'''import sys
from pathlib import Path
sys.path.insert(0, "scripts/ci")
import select_related_tests as s
def read(f):
    return [l.strip() for l in open(f) if l.strip()]
m, b = read(sys.argv[1]), read(sys.argv[2])
pick = lambda ps: {t for t, _ in s.select(Path("."), ps)}
a_, b_ = pick(b), pick(m)
core = ({p for p in b if s.is_selectable(p)} & b_) | ({p for p in m if s.is_selectable(p)} & a_)
cross = core | (a_ & b_)
if len(cross) > 60:
    print("post-merge NOTE: %d tests import files changed on both sides; ran only the %d changed tests that import the other side's files" % (len(a_ & b_), len(core)), file=sys.stderr)
    cross = core
print("\n".join(sorted(cross)))
'''


def script_postmerge(main_files, branch_files):
    q = shlex.quote
    return "\n".join([
        "echo '== post-merge: %d main-side, %d branch-side changed files'" % (len(main_files), len(branch_files)),
        "PM=\"$TMPDIR/nc-pm-$$\"; mkdir -p \"$PM\"; trap 'rm -rf \"$PM\"; ! declare -F pgstop >/dev/null || pgstop' EXIT",
        "printf '%s\\n' " + " ".join(map(q, main_files)) + " > \"$PM/main\"",
        "printf '%s\\n' " + " ".join(map(q, branch_files)) + " > \"$PM/branch\"",
        "cat > \"$PM/sel.py\" <<'NCSEL'", PM_SELECT.rstrip("\n"), "NCSEL",
        ".venv/bin/python \"$PM/sel.py\" \"$PM/main\" \"$PM/branch\" > \"$PM/related\" 2> \"$PM/note\" || exit 1",
        "{ cat \"$PM/related\"; ls tests/ai/test_*pin*.py 2>/dev/null; grep -rlE 'prompt_identity\\(' tests/ai tests/app --include='test_*.py'; } | sort -u > \"$PM/tests\"",
        "echo \"post-merge: $(wc -l < \"$PM/tests\") test files (cross-side related + prompt/identity pins)\"",
        "s=$(tick)",
        "if [ -s \"$PM/tests\" ]; then .venv/bin/python -m pytest -p no:cacheprovider --junitxml=\"$PM/j.xml\" $(cat \"$PM/tests\"); rc=$?; else rc=0; fi",
        "echo \"post-merge pytest $(( $(tick) - s ))s rc=$rc\"",
        "if [ $rc -ne 0 ]; then python3 - \"$PM/j.xml\" <<'NCPY'",
        "import sys, xml.etree.ElementTree as E",
        "for c in E.parse(sys.argv[1]).getroot().iter('testcase'):",
        "    if c.find('failure') is not None or c.find('error') is not None:",
        "        cn = c.get('classname', '').split('.')",
        "        i = next((k for k, x in enumerate(cn) if x[:1].isupper()), len(cn))",
        "        print('POST-MERGE FAILED %s.py::%s' % ('/'.join(cn[:i]), '::'.join(cn[i:] + [c.get('name')])))",
        "NCPY",
        "exit 1; fi",
        "s=$(tick)",
        "printf '[mypy]\\nmypy_path = src:.\\nexplicit_package_bases = True\\ncheck_untyped_defs = True\\nignore_missing_imports = True\\nfollow_imports = silent\\npython_version = 3.13\\n' > \"$PM/mypy.ini\"",
        "if [ -s \"$PM/tests\" ]; then .venv/bin/python -m mypy --config-file \"$PM/mypy.ini\" --no-error-summary $(cat \"$PM/tests\") > \"$PM/mypy.out\" 2>&1; mrc=$?; [ $mrc -ge 2 ] && { tail -20 \"$PM/mypy.out\"; echo 'POST-MERGE MYPY crashed'; exit 1; }; grep -E '%s' \"$PM/mypy.out\" > \"$PM/mypy.bad\"; fi" % MYPY_DRIFT,
        "echo \"post-merge mypy tests $(( $(tick) - s ))s\"",
        "if [ -s \"$PM/mypy.bad\" ]; then sed 's/^/POST-MERGE MYPY /' \"$PM/mypy.bad\" | head -40; exit 1; fi",
        "cat \"$PM/note\"; echo 'post-merge checks passed'"]) + "\n"


# Vitest 4 removed --minWorkers; the installed major decides on the node.
MIN_WORKERS = "$(node -p \"require('vitest/package.json').version.split('.')[0]<4?'--minWorkers=1':''\" 2>/dev/null)"


def worker_flags(args):
    """Vitest worker cap that keeps min at or below max; flags the caller already passed are not repeated."""
    given = lambda name: any(a == name or a.startswith(name + "=") for a in args)
    return " ".join(f for f in ("" if given("--minWorkers") else MIN_WORKERS, "" if given("--maxWorkers") else "--maxWorkers=4") if f)


def script_web(files, specs):
    related = [f[len("webadmin/"):] for f in files if re.match(r"^webadmin/(src/.*\.(ts|tsx)|tests/.*\.test\.(ts|tsx))$", f)]
    L = ["ensure_web", "cd webadmin || exit 1", "s=$(tick)", "echo '== npm run typecheck'", "npm run typecheck || exit 1",
         'echo "typecheck $(( $(tick) - s ))s"']
    if related:
        L += ["s=$(tick)", "echo '== vitest related'",
              "npx vitest related --run --reporter=dot --passWithNoTests --testTimeout=60000 %s %s || exit 1" % (worker_flags([]), " ".join(map(shlex.quote, related))),
              'echo "vitest related $(( $(tick) - s ))s"']
    if specs:
        L += ["ensure_chromium", "s=$(tick)", "echo '== build'", "npm run build || exit 1", "export E2E_PORT=$(free_port)",
              "echo '== playwright'", "npx playwright test --timeout=90000 %s || exit 1" % " ".join(map(shlex.quote, specs)),
              'echo "build+e2e $(( $(tick) - s ))s"']
    L.append("echo 'node-check: web checks passed (%d related, %d spec)'" % (len(related), len(specs)))
    return "\n".join(L) + "\n"


REPO_KINDS = ("go", "npm")
NPM_STAMP = ('ensure_npm() { ( cd "$W/$1" || exit 1; h=$(shasum -a 256 package-lock.json | cut -c1-16)\n'
             '  if [ ! -d node_modules ] || [ "$(cat node_modules/.nc-stamp 2>/dev/null)" != "$h" ]; then echo "== npm ci ($1)"; '
             'npm ci --no-audit --no-fund || exit 1; echo "$h" > node_modules/.nc-stamp; fi ) || exit 1; }\n')


def repo_kind_config(repo, kind):
    """The node-check.json repos.<clone name>.<kind> entry, or exit naming the missing setting."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            entry = ((json.load(f).get("repos") or {}).get(repo) or {}).get(kind)
    except (OSError, ValueError) as e:
        fail("cannot read %s: %s" % (CONFIG_PATH, e))
    if not isinstance(entry, dict):
        fail("repo %s has no %s test kind in %s repos; next: add one" % (repo, kind, CONFIG_PATH))
    return entry


def _under_dir(path, d):
    """path relative to package dir d when it lies under it, else None; d "." takes every path."""
    if d in (".", ""):
        return path
    return path[len(d) + 1:] if path.startswith(d.rstrip("/") + "/") else ("." if path == d else None)


def script_repo_test(kind, args, cfg):
    """go: `go test -race` in the module dir; npm: per package dir, npm ci when the lock changed, typecheck, then npm test."""
    q = shlex.quote
    if kind == "go":
        d = cfg.get("dir") or "."

        def pkg(a):
            r = None if a.startswith("-") else _under_dir(a[2:] if a.startswith("./") else a, d)
            return a if r is None else r if r.startswith(("./", "/")) or r == "." else "./" + r
        pkgs = [pkg(a) for a in args] or ["./..."]
        return "cd %s || exit 1\ngo version || exit 1\ngo test -race %s\n" % (q(d), " ".join(map(q, pkgs)))
    dirs = cfg.get("dirs") or ["."]
    groups = {d: [] for d in dirs} if not args else {}
    for a in args:
        d = max((d for d in dirs if _under_dir(a, d) is not None), key=len, default=None)
        if d is None:
            fail("%s is under none of the npm package dirs %s" % (a, ", ".join(dirs)))
        groups.setdefault(d, []).append(_under_dir(a, d))
    L = [NPM_STAMP.rstrip("\n"), "rc=0"]
    for d, files in groups.items():
        files = [f for f in files if f != "."]
        L += ["ensure_npm %s" % q(d), "echo '== %s: npm run typecheck'" % d,
              "( cd %s && npm run typecheck --if-present ) || rc=1" % q(d), "echo '== %s: npm test'" % d,
              "( cd %s && npm test%s ) || rc=1" % (q(d), (" -- " + " ".join(map(q, files))) if files else "")]
    return "\n".join(L + ["exit $rc"]) + "\n"


def script_test(kind, args):
    a = " ".join(map(shlex.quote, args))
    strip = " ".join(shlex.quote(x[len("webadmin/"):] if x.startswith("webadmin/") else x) for x in args)
    if kind == "pytest":
        given = next((x.split("=", 1)[1] if "=" in x else (args[i + 1] if i + 1 < len(args) else "")
                      for i, x in enumerate(args) if x == "--junitxml" or x.startswith("--junitxml=")), None)
        jx = shlex.quote(given) if given else '"$TMPDIR/nc-junit-$$.xml"'
        return ("ensure_py\nJX=%s\n.venv/bin/python -m pytest %s %s; rc=$?\npython3 - \"$JX\" <<'NCPY'\n%sNCPY\n%sexit $rc\n"
                % (jx, "" if given else '--junitxml="$JX"', a, JUNIT_SUM, "" if given else 'rm -f "$JX"\n'))
    if kind == "vitest":
        return "ensure_web\ncd webadmin || exit 1\nnpx vitest run %s %s\n" % (worker_flags(args), strip)
    return ("ensure_web\nensure_chromium\ncd webadmin || exit 1\nnpm run build || exit 1\nexport E2E_PORT=$(free_port)\n"
            "npx playwright test %s\n" % strip)


def run_remote(host, home, wdir, body, stall_sec, log, label):
    rid = "%s-%d" % (time.strftime("%H%M%S"), os.getpid())
    rdir = "%s/%s/run/%s" % (home, nc_name(host), rid)
    files = [("run.sh", (prelude(host, home, wdir) + body).encode(), 0o755), ("nc_run.py", RUNNER.encode(), 0o644)]
    r = run(host, "mkdir -p %s && tar -xf - -C %s" % ((shlex.quote(rdir),) * 2), cl.tar_bytes(files), timeout=60)
    if r.returncode:
        fail("cannot ship the run script: " + cl.ssh_err(r), 3)
    cmd = "python3 %s/nc_run.py %d bash %s/run.sh; rc=$?; rm -rf %s; exit $rc" % (rdir, stall_sec, rdir, shlex.quote(rdir))
    p = subprocess.Popen(argv(host, cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    tail, info = [], {"marker": None, "summary": None, "junit": None}
    try:
        for raw in p.stdout:
            line = raw.decode(errors="replace")
            log.write(line)
            log.flush()
            m = RUNNER_MARK_RE.match(line)
            if m:
                info["marker"] = (m.group(1), int(m.group(2) or 0))
                continue
            j = JUNIT_MARK_RE.match(line)
            if j:
                info["junit"] = tuple(int(x) for x in j.groups())
                continue
            if "post-merge NOTE" in line:
                info.setdefault("notes", []).append(line.strip())
            if PYTEST_SUMMARY_RE.search(line):
                info["summary"] = line.strip()
            tail.append(line)
            del tail[:-30]
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        rc = p.wait()
    info["ssh_rc"] = rc
    info["stall_sec"] = stall_sec
    return rc, tail, info


#: Test-harness file and exception that mark a failure as the harness's own (plain configuration); either empty turns ENV off.
HARNESS_FILE = os.environ.get("NODE_CHECK_HARNESS_FILE", "")
HARNESS_EXC = os.environ.get("NODE_CHECK_HARNESS_EXC", "")


def failure_ends(log_path):
    """(file, exception) of the last traceback location in each FAILURES/ERRORS section of a pytest log; None if unreadable."""
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return [pfail.section_end(sec) for sec in pfail.failure_sections(raw.rstrip("\n") for raw in f)]
    except OSError:
        return None


def harness_fix(top):
    """Newest origin/main commit not in HEAD that changed HARNESS_FILE, or ""."""
    return git(top, "log", "-1", "--format=%h", "origin/main", "--not", "HEAD", "--", HARNESS_FILE, check=False)


def harness_only(ends):
    """True when every failure section ends in HARNESS_EXC raised from HARNESS_FILE."""
    return bool(HARNESS_FILE and HARNESS_EXC and ends) and all(e == (HARNESS_FILE, HARNESS_EXC) for e in ends)


def verdict(kind, info):
    """(PASS|FAIL|ERROR|STALLED|ENV, reason): PASS only if the runner reported a normal exit 0 and, for pytest, a clean summary with passes.
    ENV: every failure is the test harness's own exception and origin/main holds a newer harness (info pg_ends, harness_fix)."""
    mark, ssh_rc = info["marker"], info["ssh_rc"]
    if mark is None:
        return "ERROR", "connection lost: no result from the node runner (ssh exit %d)" % ssh_rc
    what, code = mark
    if what == "stalled":
        return "STALLED", "stalled: no output and no CPU for %d s" % info.get("stall_sec", 0)
    if what == "lost-stdin":
        return "ERROR", "runner lost its control connection and stopped the check"
    summary = info["summary"]
    junit, ends = info.get("junit"), info.get("pg_ends")
    if kind == "pytest" and code == 1 and junit and info.get("harness_fix") and junit[1] + junit[2] == len(ends or []) and harness_only(ends):
        return "ENV", "test harness predates main's fix %s; it arrives with the branch's one main merge" % info["harness_fix"]
    if kind == "pytest" and code in PYTEST_EXIT:
        status, why = PYTEST_EXIT[code]
        return status, "%s, pytest exit %d" % (why, code)
    if code:
        return "FAIL", "exit %d" % code
    if kind != "pytest":
        return "PASS", ""
    if info.get("junit"):
        tests, failed, errors, skipped = info["junit"]
        if failed or errors:
            return "FAIL", "pytest junit reports %d failed, %d errors" % (failed, errors)
        if tests - skipped < 1:
            return "ERROR", "pytest junit shows no passed test"
        return "PASS", ""
    if not summary:
        return "ERROR", "exit 0 but no pytest summary or junit result"
    counts = {k: int(n) for n, k in re.findall(r"(\d+) (passed|failed|errors?|xfailed|xpassed|skipped|deselected)", summary)}
    bad = counts.get("failed", 0) + counts.get("error", 0) + counts.get("errors", 0)
    if bad:
        return "FAIL", "pytest summary reports failures or errors"
    if not counts.get("passed"):
        return "ERROR", "pytest summary shows no passed test"
    return "PASS", ""


def cmd_status(hosts, args):
    for n in [x for x in NODES if x in hosts]:
        load, err = probe_load(n, hosts)
        if load is None:
            print("%s: unreachable (%s)" % (n, err))
            continue
        nc = nc_name(hosts[n])
        r = run(hosts[n], 'b=0; for L in $(find "$HOME/%s" -maxdepth 1 -name "lock*" 2>/dev/null); do p=$(cat "$L/pid" 2>/dev/null); [ -n "$p" ] && kill -0 $p 2>/dev/null && b=$((b+1)); done; echo "$b/%d"; ls "$HOME/%s/wt" 2>/dev/null | wc -l' % (nc, slots(n), nc), timeout=15)
        st = cl.ssh_text(r).split()
        print("%s: load %.1f, check slots busy %s, %s work dir(s)" % (n, load, st[0] if st else "?", st[1] if len(st) > 1 else "?"))
    return 0


def cmd_clean(hosts, args):
    for n in [args.node] if args.node else [x for x in NODES if x in hosts]:
        nc = nc_name(hosts[n])
        cmd = ('find "$HOME/%s/wt" "$HOME/%s/run" -mindepth 1 -maxdepth 1 -mtime +%d -print -exec rm -rf {} + 2>&1; '
               'find "$HOME/%s/store" -maxdepth 0 >/dev/null 2>&1' % (nc, nc, args.days, nc))
        r = run(hosts[n], cmd, timeout=300)
        print("%s: removed %s" % (n, cl.ssh_text(r).split() or "nothing"))
    return 0


OVER_CAP = "this change needs a targeted node-check test run or the batch gate"  # run_preflight.py push-test cap refusal
DRIFT = ("checkout changed during checks", "cannot verify checkout")
NO_PASS = ("pytest junit shows no passed test", "pytest summary shows no passed test")


def unproven_selection(args, rest, status, why, info, tail):
    """Why this run proves nothing either way (collect mode, no test selected, no test file matched, ENV), else None."""
    if why.endswith(("pytest exit 4", "pytest exit 5")) or status == "ENV":
        return why
    if info.get("marker") is None or info["marker"][0] == "lost-stdin":
        return "no result from the node runner"
    if args.cmd != "test":
        return None
    if args.kind == "pytest" and any(a in ("--collect-only", "--co") for a in rest):
        return "collect mode, no test run"
    if status == "ERROR" and why in NO_PASS:
        junit = info.get("junit")
        ran = re.search(r"\d+ (passed|skipped|xfailed|xpassed)", info.get("summary") or "")
        if (junit and junit[0] == 0) or (not junit and not ran):
            return "no test selected, exit 0"
    if args.kind == "vitest" and any("No test files found" in l for l in tail):
        return "no test file matched the filter"
    return None


def selection_key(cmd, selection):
    """Short stable id of one test/web invocation's selected set."""
    return hashlib.sha1("\0".join([cmd] + list(selection)).encode()).hexdigest()[:12]


def record_targeted(common_dir, sha, key, status, summary):
    """Keep targeted-ok/<sha> only while no selection key of that sha is red; return the lines to print."""
    ok = os.path.join(common_dir, "targeted-ok", sha)
    fdir = os.path.join(common_dir, "targeted-fail", sha)
    fpath = os.path.join(fdir, key)
    # A run stopped with no failure in its summary is unverified, not red.
    if status in ("STALLED", "TIMEOUT") and not re.search(r"\b\d+ (failed|errors?)\b", summary or ""):
        return ["targeted-pass: not recorded for %s, group %s %s with no failure (unverified, not red)"
                % (sha, key, "stalled" if status == "STALLED" else "timed out")]
    if status != "PASS":
        os.makedirs(fdir, exist_ok=True)
        with open(fpath, "w") as fh:
            fh.write("%s %s\n" % (status, summary))
        had = os.path.exists(ok)
        if had:
            os.remove(ok)
        return ["targeted-pass: withheld for %s, group %s is %s%s" % (sha, key, status, "; removed existing marker" if had else "")]
    if os.path.exists(fpath):
        os.remove(fpath)
    red = sorted(os.listdir(fdir)) if os.path.isdir(fdir) else []
    if red:
        return ["targeted-pass: withheld for %s, still red: %s" % (sha, ", ".join(red))]
    os.makedirs(os.path.dirname(ok), exist_ok=True)
    with open(ok, "w") as fh:
        fh.write(summary + "\n")
    red = sorted(os.listdir(fdir)) if os.path.isdir(fdir) else []
    if red:  # a concurrent failure recorded after the check above; it may have found no marker to remove
        os.remove(ok)
        return ["targeted-pass: withheld for %s, still red: %s" % (sha, ", ".join(red))]
    return ["targeted-pass: recorded %s" % sha]


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--worktree", default=os.getcwd())
    common.add_argument("--node", help="force one node")
    common.add_argument("--timeout", type=int, default=None, help="refused: no check is stopped by elapsed time")
    common.add_argument("--stall-sec", type=int, default=1800, help="stop a check only after this many seconds with no output and no CPU in its process tree")
    common.add_argument("--wait", type=int, default=900, help="seconds to wait for a free node")
    common.add_argument("--log", help="log file on this Mac")
    ap = argparse.ArgumentParser(description=__doc__, epilog="No check is stopped by elapsed time; one is stopped only after --stall-sec (default 1800) seconds with no output and no CPU in its process tree.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pf = sub.add_parser("preflight", parents=[common], help="push-phase preflight (cheap phase on branches without it) on a clean committed HEAD; writes the preflight-ok marker on pass")
    pf.add_argument("--post-merge", choices=("auto", "on", "off"), default="off",
                    help="auto: also run related tests, prompt pins and a tests mypy pass when HEAD merged a newer origin/main")
    w = sub.add_parser("web", parents=[common], help="typecheck, vitest related, build, selected Playwright specs")
    w.add_argument("--files", nargs="*", help="repo-relative files; default is the staged webadmin files")
    t = sub.add_parser("test", parents=[common], help="test pytest|vitest|playwright ARGS...")
    t.add_argument("--clean", action="store_true", help="test the committed HEAD only, without uncommitted changes")
    t.add_argument("kind", choices=("pytest", "vitest", "playwright") + REPO_KINDS)
    t.add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("status", help="node reachability, load and lock")
    c = sub.add_parser("clean", help="remove node work dirs older than --days")
    c.add_argument("--days", type=int, default=14)
    c.add_argument("--node")
    argv_in = sys.argv[1:]
    if argv_in[:1] == ["e2e"]:
        i, rest = 1, argv_in[1:]
        while i <= len(rest) and i - 1 < len(rest) and rest[i - 1] in ("--worktree", "--node", "--timeout", "--stall-sec", "--wait", "--log", "--clean"):
            i += 1 if rest[i - 1] == "--clean" else 2
        argv_in = ["test"] + rest[:i - 1] + ["playwright"] + rest[i - 1:]
        if "--project" not in argv_in and "-c" not in argv_in:
            argv_in += ["--project", "chromium"]
    args = ap.parse_args(argv_in)
    if args.cmd in ("preflight", "web", "test") and args.timeout is not None:
        fail("--timeout is refused: no check is stopped by elapsed time; next: drop it, a stuck check is stopped by --stall-sec", 2)
    if args.cmd in ("preflight", "web", "test") and args.stall_sec <= 0:
        fail("--stall-sec must be positive", 2)
    hosts = load_all_hosts()
    if args.cmd == "status":
        return cmd_status(hosts, args)
    if args.cmd == "clean":
        return cmd_clean(hosts, args)

    top, common_dir, repo, key = worktree_facts(args.worktree)
    sha = git(top, "rev-parse", "HEAD")
    dirty_tree = bool(git(top, "status", "--porcelain"))
    flags = None
    if args.cmd == "preflight":
        if dirty_tree:
            fail("commit first; the pass is recorded for a clean HEAD")
        base = git(top, "merge-base", "HEAD", "origin/main")
        files = git(top, "diff", "--name-only", base, "HEAD").splitlines()
        web = any(f.startswith("webadmin/") for f in files)
        classifier = os.path.join(top, "scripts", "ci", "classify_changes.py")
        if not web and os.path.isfile(classifier):
            # The repository's CI classifier decides when the webadmin surface (and its node_modules) is needed.
            out = subprocess.run(["python3", "-I", classifier, "--mode", "quick", "--event-name", "pull_request",
                                  "--base", base, "--head", "HEAD"], cwd=top, capture_output=True, text=True)
            web = "webadmin=true" in out.stdout.split()
        docs = any(f.startswith("docs/") or f.endswith(".md") for f in files)
        py = any(not (f.startswith(("webadmin/", "docs/")) or f.endswith(".md")) for f in files)
        flags = ("true" if py else "false", "true" if (docs or py) else "false", "true" if web else "false")
        phase = preflight_phase(top)
        body, dirty = script_preflight(top, flags, sha, phase), False
        sides = merge_sides(top, args.post_merge)
        if sides:
            body = body.replace("echo 'node-check: preflight passed", script_postmerge(*sides) + "echo 'node-check: preflight passed", 1)
    elif args.cmd == "web":
        files = args.files if args.files is not None else git(top, "diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines()
        files = [f for f in files if f.startswith("webadmin/")]
        sel = subprocess.run(["python3", "-I", os.path.join(HOOKS, "select_e2e.py")] + files, cwd=top, capture_output=True, text=True)
        if sel.returncode:
            fail("select_e2e.py failed: " + sel.stderr[:200])
        body, dirty = script_web(files, sel.stdout.split()), True
    else:
        rest = [a for a in args.args if a != "--"] if args.args[:1] == ["--"] else args.args
        if args.kind in REPO_KINDS:
            body, dirty = script_repo_test(args.kind, rest, repo_kind_config(repo, args.kind)), not args.clean
        else:
            body, dirty = script_test(args.kind, rest), not args.clean

    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = args.log or os.path.join(LOG_DIR, "%s-%s-%s.log" % (time.strftime("%Y%m%d-%H%M%S"), args.cmd, key))
    start = time.time()
    global RUN
    RUN = RunRecord(args.cmd if args.cmd != "test" else args.kind, top, sha, dirty and dirty_tree, log_path, args.wait, args.stall_sec)
    if args.cmd == "test" and args.kind == "go":
        name, home, holder, slot = acquire(hosts, args.node, args.wait, key, need="go")
    else:
        name, home, holder, slot = acquire(hosts, args.node, args.wait, key)
    RUN.save(state="running", node=name, node_at=time.time())
    host = hosts[name]
    rc, tail, info = 1, [], {"marker": None, "summary": None, "junit": None, "ssh_rc": 1}
    try:
        with open(log_path, "w", encoding="utf-8") as log:
            log.write("node-check %s on %s worktree %s head %s\n" % (args.cmd, name, top, sha))
            prune_wt(host, name, slot_key(key, slot), log)
            wdir = node_sync(host, home, top, repo, key, dirty, log, slot)
            rc, tail, info = run_remote(host, home, wdir, body, args.stall_sec, log, args.cmd)
            log.write("[exit %d after %ds]\n" % (rc, time.time() - start))
    finally:
        try:
            holder.stdin.close()
        except OSError:
            pass
        holder.wait()
    secs = int(time.time() - start)
    kind = args.kind if args.cmd == "test" else None
    if kind == "pytest" and info.get("junit") and (info["junit"][1] or info["junit"][2]) and HARNESS_FILE and HARNESS_EXC:
        info["pg_ends"] = failure_ends(log_path)
        if harness_only(info["pg_ends"]):
            info["harness_fix"] = harness_fix(top)
    status, why = verdict(kind, info)
    over_cap = (args.cmd == "preflight" and phase == "push" and not sides and status == "FAIL" and why == "exit 1"
                and any(OVER_CAP in l for l in tail) and not any(m in l for l in tail for m in DRIFT))
    if over_cap:  # every earlier phase passed; only the related-test set is too large, and the batch gate runs the full suite
        phase += ", over-cap: push tests left to the batch gate"
        print("preflight-head: all checks before the push tests passed; %s" % OVER_CAP)
    if (status == "PASS" or over_cap) and args.cmd == "preflight":
        d = os.path.join(common_dir, "preflight-ok")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sha), "w") as fh:
            fh.write(phase + "\n")
        print("preflight-head: passed %s (%s phase)" % (sha, phase))
    elif args.cmd in ("test", "web") and not dirty_tree and not (args.cmd == "test" and not args.clean):
        # A targeted-test pass on a clean committed HEAD lets that head be pushed; the full preflight runs in CI.
        sel = [args.kind] + [x[len("webadmin/"):] if args.kind != "pytest" and x.startswith("webadmin/") else x for x in rest] \
            if args.cmd == "test" else sorted(files)
        unproven = unproven_selection(args, rest if args.cmd == "test" else [], status, why, info, tail)
        if unproven:  # a selection that ran no test proves nothing about the code, so it is neither red nor a pass
            print("targeted-pass: not recorded for %s, %s (unverified, not red)" % (sha, unproven))
        else:
            for line in record_targeted(common_dir, sha, selection_key(args.cmd, sel), status, info.get("summary") or args.cmd):
                print(line)
    print("node-check %s: %s%s on %s in %ds; log %s" % (args.cmd, status, " (%s)" % why if why else "", name, secs, log_path))
    shown = [l for l in tail[-25:] if l.strip()] if status != "PASS" else []
    if info.get("junit") and not info["summary"]:
        t, f, e, sk = info["junit"]
        print("pytest: %d passed, %d skipped, %d failed, %d errors" % (t - f - e - sk, sk, f, e))
    if info["summary"] and not any(info["summary"] == l.strip() for l in shown):
        print("pytest: " + info["summary"])
    for n in info.get("notes", []):
        print(n)
    sys.stdout.write("".join(shown))
    RUN.save(summary="; ".join([status + (" (%s)" % why if why else "")] + (["pytest: " + info["summary"]] if info["summary"] else [])))
    return {"PASS": 0, "FAIL": 1, "ERROR": 2, "ENV": 2, "STALLED": 124}[status]

def entry():
    """Run main() and close the run record with the exit code, also on sys.exit and Ctrl-C."""
    global RUN
    RUN = None
    code = 1
    try:
        code = main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        raise
    except KeyboardInterrupt:
        code = 130
        raise
    finally:
        if RUN is not None:
            RUN.finish(code)
    return code


if __name__ == "__main__":
    sys.exit(entry())
