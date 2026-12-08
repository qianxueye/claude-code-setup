#!/usr/bin/env python3
"""Run pi in place of `codex exec` on a build node: same arguments and output files, pi's JSON events rewritten as Codex events.

Writes stay in the Codex writable roots plus /tmp and $TMPDIR, no ~/.<name>/api_key is readable, and the provider key is scrubbed
from every output; pi exits 0 in JSON mode even when the request failed, so the last assistant message decides. See README "pi 节点".
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import uuid

THINKING = {"none": "off"}  # Codex effort name -> pi thinking level; the other names are the same in both
ENV_EXIT = 70  # codex-local and rdispatch read 70 as an environment failure (node cooldown), never as a model failure
TOOL_TEXT = 4000


def die_env(msg: str) -> None:
    print("pi-exec: %s" % msg, file=sys.stderr, flush=True)
    sys.exit(ENV_EXIT)


def parse(argv):
    if argv[:1] != ["exec"]:
        die_env("expected the codex-local call `exec --json -C <dir> -m <provider>/<model> ... -o <file> -`")
    ap = argparse.ArgumentParser(prog="pi-exec.py exec")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-C", dest="cwd", required=True)
    ap.add_argument("-m", dest="model", required=True)
    ap.add_argument("-s", dest="sandbox")
    ap.add_argument("-c", dest="config", action="append", default=[])
    ap.add_argument("-o", dest="last", required=True)
    ap.add_argument("prompt", nargs="?")
    a = ap.parse_args(argv[1:])
    a.cfg = dict(c.split("=", 1) for c in a.config if "=" in c)
    return a


def sbpl(s: str) -> str:
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"')


def profile(roots, keydir: str, home: str) -> str:
    """Seatbelt profile: everything allowed except writes outside the roots, any access to the key directory and reads of any provider key."""
    allow = ["(subpath %s)" % sbpl(r) for r in roots]
    allow += ['(literal "/dev/null")', '(literal "/dev/zero")', '(literal "/dev/tty")', '(regex #"^/dev/fd/")', '(regex #"^/dev/ttys[0-9]+$")']
    keys = '(regex #"^%s/\\.[^/]+/api_key$")' % re.sub(r'([.^$|?*+()\[\]{}\\"])', r"\\\1", home)
    return "\n".join(["(version 1)", "(allow default)", "(deny file-write*)", "(allow file-write* %s)" % " ".join(allow),
                      "(deny file-read* file-write* (subpath %s))" % sbpl(keydir), "(deny file-read* %s)" % keys]) + "\n"


def text_of(result) -> str:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return "".join(c.get("text", "") for c in result["content"] if isinstance(c, dict))
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, timeout=300)


def main() -> int:
    a = parse(sys.argv[1:])
    provider, _, model = a.model.partition("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", provider) or not model:
        die_env("-m must be <provider>/<model>, got %r" % a.model)
    if not os.path.exists("/usr/bin/sandbox-exec"):
        die_env("no sandbox-exec on this node; pi runs only where its writes can be confined")
    pi = os.environ.get("PI_EXEC_BIN") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "node_modules", ".bin", "pi")
    if not os.access(pi, os.X_OK):
        die_env("pi not found at %s" % pi)
    rdir = os.path.dirname(os.path.abspath(a.last))
    models = os.path.join(os.path.dirname(rdir), ".rdispatch", os.path.basename(rdir) + ".pi-models.json")
    has_models = os.path.isfile(models)
    keyfile = os.path.expanduser("~/.%s/api_key" % provider)
    key = ""
    try:
        with open(keyfile, encoding="utf-8") as f:
            key = f.read().strip()
    except FileNotFoundError:
        if not has_models:
            die_env("no %s key file and no models file for this run" % provider)
    except OSError as e:
        die_env("cannot read the %s key file: %s" % (provider, e.strerror))
    if (key or not has_models) and len(key) < 8:
        die_env("the %s key file is empty or too short" % provider)
    scrub = (lambda s: s.replace(key, "[redacted]")) if key else (lambda s: s)  # noqa: E731

    try:
        roots = json.loads(a.cfg.get("sandbox_workspace_write.writable_roots", "[]"))
    except ValueError:
        die_env("writable_roots is not JSON")
    roots = sorted({os.path.realpath(os.path.expanduser(r)) for r in roots + [a.cwd, "/tmp", os.environ.get("TMPDIR") or "/tmp"]})
    agent_dir = os.path.join(rdir, "pi-agent")
    os.makedirs(agent_dir, exist_ok=True)
    if has_models:
        shutil.copyfile(models, os.path.join(agent_dir, "models.json"))
    effort = a.cfg.get("model_reasoning_effort", "high").strip("'\"")
    cmd = ["/usr/bin/sandbox-exec", "-p", profile(roots, os.path.realpath(os.path.dirname(keyfile)), os.path.realpath(os.path.expanduser("~"))), pi,
           "--mode", "json", "--no-session", "--provider", provider, "--model", model, "--thinking", THINKING.get(effort, effort)]
    standing = os.path.expanduser("~/.codex/AGENTS.md")  # the Codex hosts' standing run rules apply to pi runs too
    if os.path.isfile(standing):
        cmd += ["--append-system-prompt", standing]
    cmd.append("Carry out the task given above.")
    env = dict(os.environ, PI_CODING_AGENT_DIR=agent_dir, PI_SKIP_VERSION_CHECK="1")
    if key:
        env[re.sub(r"[^A-Z0-9]", "_", provider.upper()) + "_API_KEY"] = key
    prompt = sys.stdin.buffer.read()
    head = git(a.cwd, "rev-parse", "HEAD").stdout.decode().strip()

    signal.signal(signal.SIGTERM, lambda *_: None)  # the watchdog signals the whole group; pi ends, then the summary is written
    out = sys.stdout

    def emit(ev) -> None:
        out.write(scrub(json.dumps(ev, ensure_ascii=False, separators=(",", ":"))) + "\n")
        out.flush()

    emit({"type": "thread.started", "thread_id": "pi-" + uuid.uuid4().hex})
    emit({"type": "turn.started"})
    proc = subprocess.Popen(cmd, cwd=a.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def pump_stderr() -> None:
        for raw in proc.stderr:
            sys.stderr.write(scrub(raw.decode("utf-8", "replace")))
            sys.stderr.flush()

    t = threading.Thread(target=pump_stderr, daemon=True)
    t.start()
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except BrokenPipeError:
        pass

    tot = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    cost, n, last, started = 0.0, 0, None, {}
    with open(os.path.join(rdir, "pi-events.jsonl"), "w", encoding="utf-8") as rawlog:
        for raw in proc.stdout:
            line = scrub(raw.decode("utf-8", "replace"))
            rawlog.write(line)
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "tool_execution_start":
                started[ev.get("toolCallId")] = ev.get("args") or {}
            elif kind == "tool_execution_end":
                n += 1
                args, name, err = started.pop(ev.get("toolCallId"), {}), ev.get("toolName") or "?", bool(ev.get("isError"))
                status = "failed" if err else "completed"
                if name in ("edit", "write"):
                    item = {"id": "item_%d" % n, "type": "file_change", "changes": [{"path": args.get("path") or "", "kind": "update"}], "status": status}
                else:
                    item = {"id": "item_%d" % n, "type": "command_execution",
                            "command": args.get("command") if name == "bash" else "%s %s" % (name, json.dumps(args, ensure_ascii=False)[:300]),
                            "aggregated_output": text_of(ev.get("result"))[:TOOL_TEXT], "exit_code": 1 if err else 0, "status": status}
                emit({"type": "item.completed", "item": item})
            elif kind == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
                last = ev["message"]
                u = last.get("usage") or {}
                tot["input_tokens"] += int(u.get("input") or 0) + int(u.get("cacheRead") or 0)
                tot["cached_input_tokens"] += int(u.get("cacheRead") or 0)
                tot["output_tokens"] += int(u.get("output") or 0)
                tot["reasoning_output_tokens"] += int(u.get("reasoning") or 0)
                cost += float((u.get("cost") or {}).get("total") or 0)
                text = "".join(c.get("text", "") for c in last.get("content") or [] if c.get("type") == "text")
                if text.strip():
                    n += 1
                    emit({"type": "item.completed", "item": {"id": "item_%d" % n, "type": "agent_message", "text": text}})
            elif kind == "auto_retry_start":
                sys.stderr.write(scrub("pi: retry %s/%s: %s\n" % (ev.get("attempt"), ev.get("maxAttempts"), ev.get("errorMessage"))))
    rc = proc.wait()
    t.join(5)
    emit({"type": "turn.completed", "usage": dict(tot, cost_usd=round(cost, 6))})

    final = ""
    if last:
        final = "".join(c.get("text", "") for c in last.get("content") or [] if c.get("type") == "text")
    with open(a.last, "w", encoding="utf-8") as f:
        f.write(scrub(final))
    reason = ""
    if rc:
        reason = "pi exited %d" % rc
    elif last is None:
        rc, reason = 1, "pi produced no assistant message"
    elif last.get("stopReason") in ("error", "aborted", "length"):
        rc, reason = 1, "pi: %s: %s" % (last["stopReason"], last.get("errorMessage") or "no message")
    if head and key:
        git(a.cwd, "add", "-N", ".")
        if key.encode() in git(a.cwd, "diff", "--binary", head).stdout:
            git(a.cwd, "reset", "-q", "--hard", head)
            git(a.cwd, "clean", "-qfd")
            rc, reason = 3, "the %s key appeared in the checkout; the checkout was reset" % provider
    if rc:
        sys.stderr.write(scrub(reason) + "\n")
        emit({"type": "turn.failed", "error": {"message": reason}})
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main())
