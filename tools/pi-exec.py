#!/usr/bin/env python3
"""Run pi in place of `codex exec` on a build node: same arguments and output files, pi's JSON events rewritten as Codex events.

Writes stay in the Codex writable roots plus /tmp and $TMPDIR and no ~/.<name>/api_key is readable; the key stays in this process, whose
local proxy adds it to pi's requests. pi exits 0 in JSON mode even when the request failed, so the last assistant message decides. See README "pi 节点".
"""
import argparse
import contextlib
import errno
import hmac
import http.client
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import urllib.parse
import uuid

THINKING = {"none": "off"}  # Codex effort name -> pi thinking level; the other names are the same in both
ENV_EXIT = 70  # local-agents-run and rdispatch read 70 as an environment failure (node cooldown), never as a model failure
TOOL_TEXT = 4000
UPSTREAM_TIMEOUT = 900  # plain configuration: seconds the proxy waits on a silent upstream socket (a long reasoning stretch)
PROXY_PATH = "/chat/completions"  # the only request the proxy forwards; anything else gets 403
HOP = {"host", "authorization", "connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "content-length", "accept-encoding"}


def die_env(msg: str) -> None:
    print("pi-exec: %s" % msg, file=sys.stderr, flush=True)
    sys.exit(ENV_EXIT)


def parse(argv):
    if argv[:1] != ["exec"]:
        die_env("expected the local-agents-run call `exec --json -C <dir> -m <provider>/<model> ... -o <file> -`")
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


# local-agents-run.py builds the Codex profile with the same text of these two functions.
def steps(path):
    """The places the system passes on its way to `path`, the end last, and the links among them; None if it cannot get there.

    A part that does not exist yet is passed; more than 40 links, `..` after a missing part and every other error of the system end the walk."""
    todo, at, seen, links = os.path.join(os.getcwd(), path).split("/")[::-1], "/", [], []
    while todo:
        part = todo.pop()
        place = {"": at, ".": at, "..": os.path.dirname(at)}.get(part, os.path.join(at, part))
        seen.append(place)
        try:
            target = os.readlink(os.path.join(at, part))
        except OSError as e:
            if e.errno != errno.EINVAL and (e.errno != errno.ENOENT or part in (".", "..")):
                return None
            at = place
            continue
        links.append(place)
        if len(links) > 40:
            return None
        todo += target.split("/")[::-1]
        at = "/" if target.startswith("/") else at
    return seen + [at], links


def protect(roots, closed, reopened):
    """The writable, closed and reopened folders, each at the end of its walk; a closed one also by its own spelling, with every link on the way to it.

    The sandbox judges the real path, so a closed link cannot be replaced while the folders beside its target stay writable. It keeps the folders above a closed
    name in place too; a closed folder that passes any other place, or does not resolve, raises. A root that passes a closed folder or does not resolve is dropped.
    A reopened folder is opened by its path under the end of the closed one, never by the end of a link, so a link put there later opens nothing."""
    ends, shut, free, back = {}, set(), set(), set()
    for r in (os.path.join(os.getcwd(), r) for r in closed):
        walk = steps(r)
        if not walk:
            raise ValueError("the closed folder %s does not resolve" % r)
        ends[r] = walk[0][-1]
        names = [r, ends[r]] + walk[1]
        if not all((p + "/").startswith(ends[r] + "/") or any((n + "/").startswith(p.rstrip("/") + "/") for n in names) for p in walk[0]):
            raise ValueError("the way to the closed folder %s can be changed" % r)
        shut.update(names)
    for r in roots:
        walk = steps(r)
        if not walk:
            sys.stderr.write("sandbox: %s does not resolve and is not writable\n" % r)
        elif not any((p.lower() + "/").startswith(c.lower() + "/") for p in walk[0] for c in ends.values()):
            free.add(walk[0][-1])
    for r in (os.path.join(os.getcwd(), r) for r in reopened):
        path = next((ends[c] + r[len(c):] for c in ends if r.startswith(c + "/")), None)
        walk = path and steps(path)
        if walk and walk[0][-1] == path:
            back.add(path)
        else:
            sys.stderr.write("sandbox: %s is a link or does not resolve and stays closed\n" % r)
    return sorted(free), sorted(shut), sorted(back)


def profile(roots, closed, reopened, keydir: str, home: str) -> str:
    """Seatbelt profile: everything allowed except writes outside the roots or in `closed`, any access to the key directory and reads of any provider key.

    The last matching rule wins, so the rules run from the shortest path to the longest. No folder above a closed one can be moved: it would take it along."""
    rules = sorted([(r.count("/"), "allow", r) for r in roots + reopened] + [(r.count("/"), "deny", r) for r in closed])
    fixed = sorted({r[:i] for r in closed + reopened for i in range(1, len(r) + 1) if (r + "/")[i] == "/"})
    devices = ['(literal "/dev/null")', '(literal "/dev/zero")', '(literal "/dev/tty")', '(regex #"^/dev/fd/")', '(regex #"^/dev/ttys[0-9]+$")']
    keys = '(regex #"^%s/\\.[^/]+/api_key$")' % re.sub(r'([.^$|?*+()\[\]{}\\"])', r"\\\1", home)
    return "\n".join(["(version 1)", "(allow default)", "(deny file-write*)", "(allow file-write* %s)" % " ".join(devices)]
                     + ["(%s file-write* (subpath %s))" % (act, sbpl(r)) for _, act, r in rules] + ["(deny file-write* (literal %s))" % sbpl(r) for r in fixed] + [
                      "(deny file-read* file-write* (subpath %s))" % sbpl(keydir), "(deny file-read* %s)" % keys]) + "\n"


def text_of(result) -> str:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return "".join(c.get("text", "") for c in result["content"] if isinstance(c, dict))
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


UNBUNDLED_HOSTS = {"api.deepinfra.com"}  # plain configuration: hosts a models file may name as the upstream of a provider with no bundled data


def upstream_of(provider: str, models: str = "") -> str:
    """The provider's https base URL from pi's bundled model data, else from the run's models file for an allow-listed host."""
    data = os.path.join(os.path.dirname(os.path.realpath(__file__)), "node_modules", "@earendil-works", "pi-ai", "dist", "providers", "data",
                        provider + ".json")
    if not os.path.exists(data):
        try:
            with open(models, encoding="utf-8") as f:
                url = json.load(f)["providers"][provider]["baseUrl"]
            u = urllib.parse.urlsplit(url)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            die_env("no pi model data for %s and no baseUrl in the models file: %s" % (provider, e.__class__.__name__))
        if u.scheme != "https" or u.hostname not in UNBUNDLED_HOSTS:
            die_env("the models file base URL for %s is not an https URL on an allowed host" % provider)
        return url
    try:
        with open(data, encoding="utf-8") as f:
            urls = {m.get("baseUrl") for api in json.load(f).values() for m in api.values() if m.get("provider") == provider}
    except (OSError, ValueError, AttributeError) as e:
        die_env("cannot read pi's model data for %s: %s" % (provider, e.__class__.__name__))
    if len(urls) != 1 or urllib.parse.urlsplit(next(iter(urls)) or "").scheme != "https":
        die_env("pi's model data for %s has no single https base URL" % provider)
    return urls.pop()


def start_proxy(upstream: str, key: str, token: str, log):
    """Local proxy: forwards a request bearing the run token to the upstream with the real key; the key never enters pi's environment."""
    up = urllib.parse.urlsplit(upstream)

    class Relay(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # close-delimited replies, so a streamed body needs no re-chunking

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.relay()

        def do_POST(self):
            self.relay()

        def relay(self):
            status = 401
            try:
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
                    return self.send_error(401)
                status = 403
                if self.command != "POST" or self.path != PROXY_PATH:
                    return self.send_error(403)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
                hdrs.update({"Authorization": "Bearer " + key, "Host": up.netloc, "Accept-Encoding": "identity", "Content-Length": str(len(body))})
                conn = http.client.HTTPSConnection(up.hostname, up.port or 443, context=ssl.create_default_context(), timeout=UPSTREAM_TIMEOUT)
                conn.request("POST", up.path.rstrip("/") + self.path, body, hdrs)
                r = conn.getresponse()
                status = r.status
                self.send_response(r.status, r.reason)
                for k, v in r.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.end_headers()
                for chunk in iter(lambda: r.read1(65536), b""):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                conn.close()
            except (OSError, ValueError, http.client.HTTPException) as e:
                status = "%s %s" % (status, e.__class__.__name__)
                if status.startswith(("401", "403")):
                    return
                try:
                    self.send_error(502)
                except OSError:
                    pass
            finally:
                log.write("%s %s [%s] -> %s\n" % (self.command, self.path, ",".join(sorted(k.lower() for k in self.headers.keys())), status))
                log.flush()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/usr/bin/git", "-C", cwd] + list(args), capture_output=True, timeout=300)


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
        roots, closed, reopened = ([os.path.expanduser(r) for r in json.loads(a.cfg.get("sandbox_workspace_write." + k, "[]"))]
                                   for k in ("writable_roots", "read_only_roots", "reopened_roots"))
    except ValueError:
        die_env("writable_roots, read_only_roots or reopened_roots is not JSON")
    try:
        roots, closed, reopened = protect(roots + [a.cwd, "/tmp", os.environ.get("TMPDIR") or "/tmp"], closed, reopened)
    except ValueError as e:
        die_env(str(e))
    agent_dir = os.path.join(rdir, "pi-agent")
    os.makedirs(agent_dir, exist_ok=True)
    proxy = None
    if key:
        token = secrets.token_hex(32)  # hex: pi reads a leading $ or ! in apiKey as an env name or a command
        try:
            proxy = start_proxy(upstream_of(provider, models), key, token, open(os.path.join(rdir, "pi-proxy.log"), "a", encoding="utf-8"))
        except OSError as e:
            die_env("cannot start the key proxy: %s" % e.__class__.__name__)
        doc = {"providers": {}}
        if has_models:
            with open(models, encoding="utf-8") as f:
                doc = json.load(f)
        doc["providers"][provider] = dict(doc["providers"].get(provider) or {}, baseUrl="http://127.0.0.1:%d" % proxy.server_address[1], apiKey=token)
        with open(os.path.join(agent_dir, "models.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f)
    elif has_models:
        shutil.copyfile(models, os.path.join(agent_dir, "models.json"))
    effort = a.cfg.get("model_reasoning_effort", "high").strip("'\"")
    cmd = ["/usr/bin/sandbox-exec", "-p", profile(roots, closed, reopened, os.path.realpath(os.path.dirname(keyfile)), os.path.realpath(os.path.expanduser("~"))), pi,
           "--mode", "json", "--no-session", "--provider", provider, "--model", model, "--thinking", THINKING.get(effort, effort)]
    standing = os.path.expanduser("~/.codex/AGENTS.md")  # the Codex hosts' standing run rules apply to pi runs too
    if os.path.isfile(standing):
        cmd += ["--append-system-prompt", standing]
    cmd.append("Carry out the task given above.")
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}  # pi's bash tool hands its whole environment to every command
    env.update(PI_CODING_AGENT_DIR=agent_dir, PI_SKIP_VERSION_CHECK="1")
    prompt = sys.stdin.buffer.read()
    head = git(a.cwd, "rev-parse", "HEAD").stdout.decode().strip()

    signal.signal(signal.SIGTERM, lambda *_: None)  # the watchdog signals the whole group; pi ends, then the summary is written
    out = sys.stdout

    def emit(ev) -> None:
        out.write(scrub(json.dumps(ev, ensure_ascii=False, separators=(",", ":"))) + "\n")
        out.flush()

    emit({"type": "thread.started", "thread_id": "pi-" + uuid.uuid4().hex})
    emit({"type": "turn.started"})
    rawlog = open(os.path.join(rdir, "pi-events.jsonl"), "w", encoding="utf-8")  # before pi can put a link there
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
    with rawlog:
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
    if proxy:
        proxy.shutdown()
    emit({"type": "turn.completed", "usage": dict(tot, cost_usd=round(cost, 6))})

    final = ""
    if last:
        final = "".join(c.get("text", "") for c in last.get("content") or [] if c.get("type") == "text")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(a.last)
    with open(a.last, "x", encoding="utf-8") as f:  # a new file: never through a link the run left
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
        if key.encode() in git(a.cwd, "diff", "--binary", head, "--ignore-submodules=dirty").stdout:
            git(a.cwd, "reset", "-q", "--hard", head)
            git(a.cwd, "clean", "-qfd")
            rc, reason = 3, "the %s key appeared in the checkout; the checkout was reset" % provider
    if rc:
        sys.stderr.write(scrub(reason) + "\n")
        emit({"type": "turn.failed", "error": {"message": reason}})
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main())
