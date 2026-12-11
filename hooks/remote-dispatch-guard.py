#!/usr/bin/python3
"""Hooks around rdispatch.py: pre (direct Codex launches, dispatch fields, bare-ssh agents, destructive commands), post-failure, post-edit, batch,
session-end, and stop_reason() for dispatch-stop-guard.py. Every mode fails open; each has a kill switch file.

Kill switches: REMOTE_DISPATCH_HOOKS_OFF=1, or <state>/hooks-off/all, or <state>/hooks-off/<mode>.
Log-only checks (missing dispatch fields, bare-ssh coding agents) block only while <state>/ENFORCE exists.
A direct local-agents-run.py run or codex-queue.py submit|drain always blocks; its own switch is <state>/hooks-off/direct-launch.
"""
import calendar
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
TOOLS = os.environ.get("RDISPATCH_TOOLS") or os.path.join(HOME, ".claude", "tools")


def _state_dir():
    """RDISPATCH_STATE, else the dispatcher config's state_dir, else the default."""
    if os.environ.get("RDISPATCH_STATE"):
        return os.path.expanduser(os.environ["RDISPATCH_STATE"])
    try:
        conf = os.environ.get("RDISPATCH_CONFIG") or os.path.join(TOOLS, "rdispatch.json")
        with open(conf, encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict) and isinstance(cfg.get("state_dir"), str) and cfg["state_dir"]:
            sd = os.path.expanduser(cfg["state_dir"])
            return sd if os.path.isabs(sd) else os.path.join(os.path.dirname(os.path.abspath(conf)), sd)
    except (OSError, ValueError):
        pass
    return os.path.join(TOOLS, "remote-dispatch")


STATE = _state_dir()
LOG = os.path.join(STATE, "hooks.log")
FINAL = {"accepted", "handback", "refused", "orphaned"}
AGENT_RE = re.compile(r"\bcodex\s+(exec|e)\b|\bopencode\b|\bpi\s+(-p|--print)\b|\bclaude\s+(-p|--print)\b")


def off(mode):
    return (os.environ.get("REMOTE_DISPATCH_HOOKS_OFF") == "1" or os.path.exists(os.path.join(STATE, "hooks-off", "all"))
            or os.path.exists(os.path.join(STATE, "hooks-off", mode)))


def enforce():
    return os.path.exists(os.path.join(STATE, "ENFORCE"))


def log(line):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line[:600] + "\n")
    except OSError:
        pass


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def config():
    cfg = read_json(os.environ.get("RDISPATCH_CONFIG") or os.path.join(TOOLS, "rdispatch.json"), {})
    return cfg if isinstance(cfg, dict) else {}


# ---------------------------------------------------------------- pre

HEREDOC_RE = re.compile(r"<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|(\w+))")


def command_lines(cmd):
    """Turn newlines outside quotes into `;` and drop heredoc bodies, so each line is its own command."""
    out, i, n, quote, pending, esc = [], 0, len(cmd), "", [], -1
    while i < n:
        c = cmd[i]
        if quote:
            out.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(cmd[i + 1])
                i += 1
            elif c == quote:
                quote = ""
        elif c == "\\" and i + 1 < n:
            out.append(c + cmd[i + 1] if cmd[i + 1] != "\n" else " ")
            i += 1
            esc = i
        elif c in "'\"":
            quote = c
            out.append(c)
        elif c == "<" and cmd.startswith("<<", i) and not cmd.startswith("<<<", i) and (i == 0 or cmd[i - 1] != "<") and HEREDOC_RE.match(cmd, i):
            m = HEREDOC_RE.match(cmd, i)
            pending.append((bool(m.group(1)), m.group(2) or m.group(3) or m.group(4)))
            out.append(m.group(0))
            i = m.end() - 1
        elif c == "#" and (i == 0 or (cmd[i - 1] in " \t\n;&|()" and esc != i - 1)):
            j = cmd.find("\n", i)
            i = (n if j < 0 else j) - 1
        elif c == "\n":
            out.append(";")
            for strip, word in pending:
                i += 1
                while i < n:
                    j = cmd.find("\n", i)
                    j = n if j < 0 else j
                    line = cmd[i:j]
                    i = j
                    if (line.lstrip("\t") if strip else line) == word:
                        break
                    i += 1
            pending = []
        else:
            out.append(c)
        i += 1
    return "".join(out)


def tokens(cmd):
    cmd = command_lines(cmd)
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return cmd.split()


def segments(toks):
    seg = []
    for t in toks:
        if t and set(t) <= set(";&|()\n"):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(t)
    if seg:
        yield seg


WRAPPERS = {"env", "command", "sudo", "nohup", "time", "exec"}
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}


def force_push(seg):
    i = 0
    while i < len(seg) and os.path.basename(seg[i]) != "git":
        if not (os.path.basename(seg[i]) in WRAPPERS or seg[i].startswith("-") or (i and seg[i - 1].startswith("-"))
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", seg[i])):
            return False
        i += 1
    if i >= len(seg):
        return False
    i += 1
    while i < len(seg) and seg[i].startswith("-"):
        i += 2 if seg[i] in GIT_OPTS_WITH_VALUE else 1
    if i >= len(seg) or seg[i] != "push":
        return False
    args, skip = [], False
    for a in seg[i + 1:]:
        if skip:
            skip = False
        elif set(a) <= set("<>&"):
            skip = True
        else:
            args.append(a)
    return any(a in ("-f", "--force") or a.startswith(("--force-with-lease", "--force-if-includes")) or
               (a.startswith("-") and not a.startswith("--") and "f" in a[1:] and len(a) <= 4) or
               (a.startswith("+") and len(a) > 1) for a in args)


def protected_roots():
    reg = read_json(os.path.join(TOOLS, "local-agents-run.repos.json"), {})
    roots = {"/", HOME, os.path.join(HOME, ".claude")}
    for p in (config().get("hooks") or {}).get("protected_paths") or []:
        if isinstance(p, str) and p:
            roots |= {os.path.expanduser(p), os.path.realpath(os.path.expanduser(p))}
    parents = set()
    for v in reg.values() if isinstance(reg, dict) else []:
        if isinstance(v, dict):
            for k in ("repo", "wt_parent", "home"):
                if isinstance(v.get(k), str) and v[k]:
                    roots.add(os.path.normpath(v[k]))
            if isinstance(v.get("wt_parent"), str):
                parents.add(os.path.normpath(v["wt_parent"]))
    return {os.path.normpath(r) for r in roots}, parents


def rm_targets(seg, cwd):
    if not seg or os.path.basename(seg[0]) != "rm":
        return []
    flags = [a for a in seg[1:] if a.startswith("-") and a != "--"]
    if not any(a in ("-r", "-R", "--recursive") or (not a.startswith("--") and ("r" in a[1:] or "R" in a[1:])) for a in flags):
        return []
    out = []
    for a in seg[1:]:
        if a.startswith("-") or any(c in a for c in "*?["):
            continue
        p = os.path.expandvars(os.path.expanduser(a))
        out.append(os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd or "/", p)))
    return out


SSH_OPTS_WITH_VALUE = {"-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"}


def ssh_hosts():
    hosts = read_json(os.environ.get("LOCAL_AGENTS_RUN_HOSTS_FILE") or os.path.join(TOOLS, "local-agents-run.hosts.json"), {})
    names = set()
    for name, h in hosts.items() if isinstance(hosts, dict) else []:
        names.add(name)
        if isinstance(h, dict) and isinstance(h.get("ssh"), str) and h["ssh"] != "local":
            names.add(h["ssh"])
    return names


def bare_ssh_agent(seg, cmd, hosts):
    if not seg or os.path.basename(seg[0]) != "ssh":
        return ""
    target, k = "", 1
    while k < len(seg):
        if seg[k].startswith("-"):
            k += 2 if seg[k] in SSH_OPTS_WITH_VALUE else 1
            continue
        target = seg[k]
        break
    host = target.split("@")[-1]
    if host in hosts and AGENT_RE.search(cmd):
        return host
    return ""


def dispatch_spec_gap(cmd):
    if not re.search(r"rdispatch\.py\b[^\n]*\brun\b", cmd) or "--dry-run" in cmd:
        return ""
    m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\s*(\n|$)", cmd, re.S)
    if not m:
        return ""
    try:
        spec = json.loads(m.group(2))
    except ValueError:
        return ""
    gaps = [k for k in ("verify_cmd", "allowed_write_paths") if not spec.get(k)]
    return ", ".join(gaps)


DIRECT = {"local-agents-run.py": ("run",), "codex-queue.py": ("submit", "drain")}
SHELLS = {"bash", "sh", "zsh"}


def direct_launch(seg, depth=0):
    """'<tool> <sub>' when the segment launches Codex without rdispatch, else ''; help, dry runs and read commands pass."""
    i = 0
    while i < len(seg) and (os.path.basename(seg[i]) in WRAPPERS or (i and seg[i].startswith("-"))
                            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", seg[i])):
        i += 1
    if i < len(seg) and os.path.basename(seg[i]) in SHELLS and "-c" in seg[i + 1:] and depth < 2:
        j = seg.index("-c", i + 1) + 1
        return next((h for s in segments(tokens(seg[j])) for h in [direct_launch(s, depth + 1)] if h), "") if j < len(seg) else ""
    if i < len(seg) and re.fullmatch(r"python[0-9.]*", os.path.basename(seg[i])):
        i += 1
        while i < len(seg) and seg[i].startswith("-"):
            i += 1
    if i >= len(seg):
        return ""
    tool = os.path.basename(seg[i])
    tool = tool if tool.endswith(".py") else tool + ".py"
    rest = seg[i + 1:]
    sub = next((a for a in rest if not a.startswith("-")), "")
    if sub not in DIRECT.get(tool, ()) or any(a in ("-h", "--help", "--dry-run") for a in rest):
        return ""
    if sub == "run" and any(a == "--wave" or a.startswith("--wave=") for a in rest) and \
            (config().get("hooks") or {}).get("direct_codex_wave_open", True):
        return ""
    return "%s %s" % (tool, sub)


def pre(payload):
    if payload.get("tool_name") != "Bash":
        return 0
    cmd = str((payload.get("tool_input") or {}).get("command") or "")
    cwd = payload.get("cwd") or os.getcwd()
    toks = tokens(cmd)
    roots, parents = protected_roots()
    hosts = ssh_hosts()
    direct = not off("direct-launch")
    for seg in segments(toks):
        hit = direct_launch(seg) if direct else ""
        if hit:
            log("block direct %s" % hit)
            print("remote-dispatch-guard: `%s` launches Codex without rdispatch; dispatch through `rdispatch.py run` with a JSON spec. "
                  "Read and collect commands (status, report, retire, cancel, list) stay open; kill switch: %s/hooks-off/direct-launch"
                  % (hit, STATE), file=sys.stderr)
            return 2
        if force_push(seg):
            log("block force-push")
            print("remote-dispatch-guard: force-push is not allowed (no --force, -f, --force-with-lease or +refspec). "
                  "Push a new commit instead, or ask the Owner; kill switch: %s/hooks-off/pre" % STATE, file=sys.stderr)
            return 2
        for t in rm_targets(seg, cwd):
            if t in roots or any(r.startswith(t.rstrip("/") + "/") for r in roots if t != "/"):
                log("block rm root %s" % t)
                print("remote-dispatch-guard: refusing recursive delete of %s (a repository root, worktree parent, home, ~/.claude "
                      "or a path in rdispatch.json hooks.protected_paths). Remove a worktree with `git worktree remove` then `git worktree prune`." % t, file=sys.stderr)
                return 2
            if any(t.startswith(p.rstrip("/") + "/") for p in parents):
                log("warn rm worktree dir %s" % t)
        host = bare_ssh_agent(seg, cmd, hosts)
        if host:
            msg = ("remote-dispatch-guard: a coding agent launched over bare ssh on build node %s bypasses the dispatcher; "
                   "use rdispatch.py run (or local-agents-run.py run --host)." % host)
            log(("block " if enforce() else "log-only ") + "bare-ssh agent on %s" % host)
            if enforce():
                print(msg, file=sys.stderr)
                return 2
    gap = dispatch_spec_gap(cmd)
    if gap:
        log(("block " if enforce() else "log-only ") + "dispatch without %s" % gap)
        if enforce():
            print("remote-dispatch-guard: rdispatch spec lacks %s; every dispatch needs a verify_cmd and allowed_write_paths." % gap,
                  file=sys.stderr)
            return 2
    return 0


# ---------------------------------------------------------------- post

def is_dispatch(cmd):
    return re.search(r"rdispatch\.py\b[^\n]*\brun\b", cmd or "") is not None


def post_failure(payload):
    cmd = str((payload.get("tool_input") or {}).get("command") or "")
    if payload.get("tool_name") != "Bash" or not is_dispatch(cmd):
        return 0
    ctx = ("rdispatch run ended abnormally (%s). Its remote attempt may still be running: `rdispatch.py status` shows it; "
           "`rdispatch.py reap <id>` closes it once its dispatcher process is gone." % str(payload.get("error") or "")[:160])
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": ctx}}))
    return 0


def post_edit(payload):
    path = str((payload.get("tool_input") or {}).get("file_path") or "")
    if not path or not os.path.isfile(path) or os.path.getsize(path) > 2_000_000:
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return 0
    err = ""
    if path.endswith(".py"):
        try:
            compile(text, path, "exec", dont_inherit=True)
        except SyntaxError as e:
            err = newer_python_syntax_error(path)
    elif path.endswith(".json") and not is_jsonc(path):
        try:
            json.loads(text)
        except ValueError as e:
            err = "%s: %s" % (path, e)
    if err:
        print("remote-dispatch-guard: syntax check failed after this edit: %s" % err, file=sys.stderr)
        return 2
    return 0


def is_jsonc(path):
    base = os.path.basename(path)
    return (base.startswith(("tsconfig", "jsconfig")) or base in ("devcontainer.json", ".devcontainer.json")
            or os.path.basename(os.path.dirname(path)) == ".vscode")


RECHECK = "import sys; compile(open(sys.argv[1], encoding='utf-8').read(), sys.argv[1], 'exec', dont_inherit=True)"


def newer_python_syntax_error(path):
    """Recheck with the newest trusted python3: the error text, or "" when it compiles, none is newer or the recheck failed."""
    t0 = time.monotonic()
    best, ver = None, sys.version_info[:2]
    for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if not os.access(p, os.X_OK):
            continue
        try:
            out = subprocess.run([p, "-c", "import sys; print(*sys.version_info[:2])"], capture_output=True, text=True, timeout=3).stdout.split()
            v = (int(out[0]), int(out[1]))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            continue
        if v > ver:
            best, ver = p, v
    if not best:
        log("post-edit: no python newer than %d.%d to recheck %s" % (sys.version_info[0], sys.version_info[1], path))
        return ""
    try:
        r = subprocess.run([best, "-c", RECHECK, path], capture_output=True, text=True, timeout=max(1.0, 12.0 - (time.monotonic() - t0)))
    except (OSError, subprocess.SubprocessError):
        log("post-edit: recheck of %s with %s did not finish" % (path, best))
        return ""
    if r.returncode == 0 or not re.search(r"(Syntax|Indentation|Tab)Error", r.stderr):
        return ""
    return "%s (python %d.%d): %s" % (path, ver[0], ver[1], (r.stderr.strip().splitlines() or ["?"])[-1])


def heredoc_spec(cmd):
    m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\s*(\n|$)", cmd or "", re.S)
    try:
        return json.loads(m.group(2)) if m else {}
    except ValueError:
        return {}


def load_rdispatch():
    spec = importlib.util.spec_from_file_location("rdispatch_hook", os.path.join(TOOLS, "rdispatch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _age_min(stamp):
    try:
        return (time.time() - calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))) / 60
    except (TypeError, ValueError):
        return None


def stuck_notes(sid):
    """Running dispatches of this session whose state has not changed for `stuck_min`; one reminder per dispatch per `stuck_gap_min`."""
    lim = config().get("limits") or {}
    stuck_min, gap_min = float(lim.get("stuck_min", 60)), float(lim.get("stuck_gap_min", 15))
    path, notes = os.path.join(STATE, "stuck-reminded.json"), []
    seen = read_json(path, {})
    for st in states():
        if st.get("owner") != sid or st.get("status") in FINAL or not pid_alive(st.get("pid")):
            continue
        age = _age_min(st.get("updated"))
        if age is None or age < stuck_min or time.time() - float(seen.get(st["id"], 0)) < gap_min * 60:
            continue
        seen[st["id"]] = time.time()
        node = (st.get("current") or {}).get("node") or "-"
        notes.append("%s (%s) unchanged for %d min on %s: check the run's worktree for edits and `rdispatch.py status`; "
                     "abort and re-dispatch if nothing changed" % (st["id"], st.get("task") or "?", age, node))
    if notes:
        try:
            tmp = path + ".tmp.%d" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(seen, f)
            os.replace(tmp, path)
        except OSError:
            pass
    return notes


def batch(payload):
    stuck = [] if off("stuck") else stuck_notes(payload.get("session_id") or "")
    if stuck:
        log("stuck reminder %s" % "; ".join(n.split()[0] for n in stuck))
    calls = [c for c in payload.get("tool_calls") or []
             if c.get("tool_name") == "Bash" and is_dispatch(str((c.get("tool_input") or {}).get("command") or ""))]
    if len(calls) < 2:
        if stuck:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolBatch",
                                                     "additionalContext": "Stuck dispatches:\n" + "\n".join("- " + n for n in stuck)}}))
        return 0
    rd = load_rdispatch()
    specs, lines = [], []
    for c in calls:
        spec = heredoc_spec(str(c["tool_input"].get("command")))
        specs.append(spec)
        resp = c.get("tool_response")
        first = (json.dumps(resp) if not isinstance(resp, str) else resp)
        head = next((l for l in first.replace("\\n", "\n").splitlines() if "rdispatch d" in l), first[:160])
        lines.append("- %s: %s" % (spec.get("task") or spec.get("branch") or "?", head.strip()[:200]))
    overlaps, repo = [], config().get("default_repo") or ""
    for i in range(len(specs)):
        for j in range(i + 1, len(specs)):
            hits = rd.paths_overlap(specs[i].get("allowed_write_paths") or [], specs[j].get("allowed_write_paths") or [])
            if hits and (specs[i].get("repo") or repo) == (specs[j].get("repo") or repo):
                overlaps.append("%s / %s: %s" % (specs[i].get("task") or i, specs[j].get("task") or j, "; ".join(hits[:3])))
    ctx = "rdispatch batch of %d:\n%s" % (len(calls), "\n".join(lines))
    if overlaps:
        ctx += "\nWrite-path overlap (integrate these in order, or fold them): " + " | ".join(overlaps)
    if stuck:
        ctx += "\nStuck dispatches:\n" + "\n".join("- " + n for n in stuck)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolBatch", "additionalContext": ctx}}))
    return 0


# ---------------------------------------------------------------- stop and session end

def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def states():
    root = os.path.join(STATE, "runs")
    for did in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        st = read_json(os.path.join(root, did, "state.json"), None)
        if isinstance(st, dict) and st.get("id"):
            yield st


def stop_reason(payload):
    """Refusal text for a stop while this session owns orphaned dispatches or unacknowledged handbacks; None otherwise."""
    if off("stop") or payload.get("stop_hook_active"):
        return None
    sid = payload.get("session_id") or ""
    if not sid:
        return None
    owed = []
    for st in states():
        if st.get("owner") != sid:
            continue
        if st.get("status") not in FINAL and not pid_alive(st.get("pid")):
            owed.append("%s orphaned (dispatcher gone): `rdispatch.py reap %s`" % (st["id"], st["id"]))
        elif st.get("status") == "handback" and not st.get("acked"):
            owed.append("%s handed back (%s): take it over, then `rdispatch.py ack %s`" % (st["id"], str(st.get("reason"))[:100], st["id"]))
    if not owed:
        return None
    cap = int((config().get("limits") or {}).get("stop_block_cap", 2))
    path = os.path.join(STATE, "stop-gate.json")
    gate = read_json(path, {})
    key = "%s|%s" % (sid, ",".join(sorted(o.split()[0] for o in owed)))
    if int(gate.get(key, 0)) >= cap:
        log("stop gate cap reached %s" % key)
        return None
    gate[key] = int(gate.get(key, 0)) + 1
    try:
        os.makedirs(STATE, exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w") as f:
            json.dump(gate, f)
        os.replace(tmp, path)
    except OSError:
        pass
    log("stop refused %s" % key)
    return "Remote dispatch owed by this session: " + "; ".join(owed)


def session_end(payload):
    sid = payload.get("session_id") or ""
    if not sid:
        return 0
    for st in states():
        mark = os.path.join(STATE, "runs", st["id"], "session-ended")
        if st.get("owner") == sid and st.get("status") not in FINAL and not os.path.exists(mark):
            try:
                with open(mark, "w", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                log("session-end %s marked %s (pid alive %s)" % (sid, st["id"], pid_alive(st.get("pid"))))
            except OSError:
                pass
    return 0


MODES = {"pre": pre, "post-failure": post_failure, "post-edit": post_edit, "batch": batch, "session-end": session_end}


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in MODES or off(mode):
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    try:
        return MODES[mode](payload if isinstance(payload, dict) else {})
    except Exception as e:  # noqa: BLE001 - a hook failure must never block work
        log("error in %s: %s" % (mode, e))
        return 0


if __name__ == "__main__":
    sys.exit(main())
