#!/usr/bin/env python3
"""Append-only SQLite store for acceptance, ruling, copy, deferred, memory and task records with generated read-only Markdown; usage: records.py -h."""
import argparse
import bisect
import collections
import ctypes
import datetime
import errno
import fcntl
import getpass
import hashlib
import itertools
import json
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack

HOME = pathlib.Path(os.environ.get("RECORDS_HOME") or str(pathlib.Path.home() / 'records-store'))
MEMORY_ROOT = pathlib.Path(os.environ.get("RECORDS_MEMORY_ROOT") or str(pathlib.Path.home() / '.claude/projects'))
DEFAULT_SLUG = os.environ.get("RECORDS_DEFAULT_SLUG") or re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
TABLE_KINDS = ("acceptance", "ruling", "copy", "deferred")
KINDS = TABLE_KINDS + ("memory", "task")
PREFIX = {"acceptance": "acc", "ruling": "rul", "copy": "copy", "deferred": "dfr", "memory": "mem", "task": "task"}
OPS = ("add", "update", "decide")
DECISIONS = ("批准", "退回")
BUSY_MS = 10000
# Per-kind columns exposed by the SQL views and the index pages, in display order.
VIEW_FIELDS = {
    "acceptance": ["scenario", "candidate", "environment", "result", "evidence", "pr"],
    "ruling": ["summary", "quote", "comment_url", "superseded_by", "source"],
    "copy": ["screen", "before", "after", "after_zh", "after_en", "reason", "activation", "pr", "comment_url"],
    "deferred": ["item", "title", "source", "priority", "area", "remains", "blocks_acceptance", "blocks_reason",
                 "evidence", "group", "surveyed_at"],
    "memory": ["file", "role", "name", "description", "type"],
    "task": ["title", "repo", "task", "path"],
}
LABEL_FIELD = {"acceptance": "scenario", "ruling": "summary", "copy": "screen", "deferred": "title",
               "memory": "description", "task": "title"}
DEFERRED_GROUPS = ("issues-unlabelled", "issues-p1", "session-residuals", "issues-p2p3", "registry")
DEFERRED_STATUSES = ("open", "in-pr", "partly-done", "evidence-only", "ruled-deferred", "unknown", "closure-pending",
                     "done-but-issue-open", "done", "superseded", "obsolete")
DEFERRED_CLOSED = ("done", "superseded", "obsolete")
PRIORITIES = ("P0", "P1", "P2", "P3")
DEFERRED_STATUS_ALIASES = {
    "accepted": "open", "deferred": "open", "in_progress": "open", "in-progress": "open", "investigating": "open",
    "resolved": "closure-pending", "closed": "closure-pending", "implemented": "closure-pending",
    "implemented-local": "closure-pending", "delivered": "closure-pending", "gone": "closure-pending",
    "decided": "closure-pending", "obsolete-premise": "closure-pending",
}
PRIORITY_ALIASES = {**{p.lower(): p for p in PRIORITIES}, **{"priority:" + p.lower(): p for p in PRIORITIES},
                    "none": None, "unset": None}
DEFERRED_STATUS_MIGRATION = {"implemented-local-browser-blocked": "closure-pending"}
PRIORITY_MIGRATION = {
    "none (label post-core-hardening)": None, "none (status:deferred)": None, "none (risk:money PR planned)": None,
    "none (label owner-ruling)": None, "none (label record)": None, "none (label prelaunch)": None,
    "none (backtest audit export-bundle-07, C package)": None, "none (risk:money,security,data labels)": None,
    "First batch after v0.9.12; goal is fewer tokens and calls without harming function or effect, on subscription and API alike": None,
    "P2/P3": "P2", "P1->P2": "P1", "P1-unverified": "P1", "P1-security": "P1",
    "priority:p2 (listed under p1 tracker)": "P1",
    "P2 (jobs-results-console-04); P3 (08, 09, decision-flow-parity-5)": "P2",
    "P2 (items 1-3), P3 (items 4-7) in body; no label": "P2",
}
CHECK_LIST_STATUSES = frozenset({"accepted", "implemented-local-browser-blocked"}
                                | {k for k, v in DEFERRED_STATUS_ALIASES.items() if v == "closure-pending"}
                                | {k for k, v in DEFERRED_STATUS_MIGRATION.items() if v == "closure-pending"})
DEFERRED_ALLOWED = ", ".join(DEFERRED_STATUSES)
DEFERRED_SURVEYED_AT = "2026-11-01"
SECRET_RE = re.compile(r"(?<![A-Za-z0-9])(?:(?:gho|ghp|ghr|ghu|ghs)_[A-Za-z0-9]{20,}|github_" r"pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})")
HEADER_RE = re.compile(r"^<!-- source=records\.sqlite3 record_id=(\S+) generated=(\S+) do-not-edit -->$")
MEMORY_DIR = MEMORY_ROOT / DEFAULT_SLUG / "memory"
LEDGER_MD = pathlib.Path.home() / "briefs/project-a/acceptance-ledger/ledger.md"
RECONCILE_MD = pathlib.Path.home() / "briefs/project-a/ledger-reconcile/ledger.md"
COPY_ISSUE = (os.environ.get("RECORDS_COPY_REPO") or "your-account/your-repo", int(os.environ.get("RECORDS_COPY_ISSUE") or 1))


def now():
    """Return the current UTC time as an ISO-8601 second-precision string."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path():
    return HOME / "records.sqlite3"


def drop_group_other(path):
    """Remove group and other permission bits from a file or directory owned by the current user."""
    try:
        st = os.stat(str(path))
    except FileNotFoundError:
        return
    if st.st_uid == os.getuid() and st.st_mode & 0o077:
        os.chmod(str(path), st.st_mode & ~0o077 & 0o7777)


def private_store(create=True):
    """Tighten the store directory and database files to owner-only, creating them when asked; exit if a mode stays open."""
    if create:
        HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.close(os.open(str(db_path()), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
    paths = [HOME] + [pathlib.Path(str(db_path()) + suffix) for suffix in ("", "-wal", "-shm")]
    for p in paths:
        drop_group_other(p)
        if p.exists() and os.stat(str(p)).st_mode & 0o077:
            raise SystemExit("%s is readable by group or other and cannot be made private; fix its owner or mode" % p)


def schema_is_current(con):
    names = {r["name"]: r["sql"] for r in con.execute("SELECT name, sql FROM sqlite_master")}
    return ("records" in names and all("'%s'" % k in (names.get("changes") or "") for k in KINDS)
            and all("%s_v" % k in names for k in VIEW_FIELDS))


def connect(readonly=False):
    """Open the store in WAL mode with explicit transactions; readonly opens it as it is, without creating or migrating."""
    if readonly:
        if not db_path().exists():
            raise SystemExit("no store at %s; nothing to read" % db_path())
        con = sqlite3.connect(db_path().resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=BUSY_MS / 1000)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=%d" % BUSY_MS)
        if not schema_is_current(con):
            con.close()
            raise SystemExit("store schema is older than this tool; run any non-dry-run command once to migrate it")
        return con
    try:
        private_store()
        os.close(os.open(str(db_path()), os.O_RDWR))
    except PermissionError as exc:
        if exc.errno != errno.EPERM:
            raise
        raise SystemExit("%s: %s (OS access control, not a database error)" % (db_path().name, exc.strerror))
    con = sqlite3.connect(str(db_path()), timeout=BUSY_MS / 1000, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=%d" % BUSY_MS)
    con.execute("PRAGMA foreign_keys=ON")
    ensure_schema(con)
    private_store()
    return con


CHANGES_TABLE_SQL = """CREATE TABLE IF NOT EXISTS changes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN (%s)),
    record_id TEXT NOT NULL,
    op TEXT NOT NULL CHECK(op IN ('add','update','decide')),
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    actor TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT
)""" % ",".join("'%s'" % k for k in KINDS)
CHANGES_INDEX_SQL = "CREATE INDEX IF NOT EXISTS changes_record ON changes(record_id, id)"


def migrate_changes_kind(con):
    """Widen the kind CHECK on changes by rename, copy and drop of the renamed copy in one transaction."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='changes'").fetchone()
    if row is None or all("'%s'" % k in row["sql"] for k in KINDS):
        return
    cols = "id,kind,record_id,op,payload,actor,at,reason"
    con.execute("BEGIN IMMEDIATE")
    try:
        before = con.execute("SELECT count(*), max(id) FROM changes").fetchone()
        con.execute("ALTER TABLE changes RENAME TO changes_old")
        con.execute("DROP INDEX IF EXISTS changes_record")
        con.execute(CHANGES_TABLE_SQL)
        con.execute(CHANGES_INDEX_SQL)
        con.execute("INSERT INTO changes(%s) SELECT %s FROM changes_old ORDER BY id" % (cols, cols))
        after = con.execute("SELECT count(*), max(id) FROM changes").fetchone()
        if tuple(before) != tuple(after):
            raise RuntimeError("changes migration count mismatch %s != %s" % (tuple(before), tuple(after)))
        con.execute("DROP TABLE changes_old")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def ensure_schema(con):
    migrate_changes_kind(con)
    con.execute(CHANGES_TABLE_SQL)
    con.execute(CHANGES_INDEX_SQL)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS records(
            record_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            project TEXT,
            status TEXT,
            decision TEXT NOT NULL DEFAULT 'pending',
            date TEXT,
            data TEXT NOT NULL CHECK(json_valid(data)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_change_id INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS records_kind ON records(kind, project, status);
        """
    )
    for kind, fields in VIEW_FIELDS.items():
        cols = ", ".join("json_extract(data,'$.%s') AS \"%s\"" % (f, f) for f in fields)
        con.execute(
            "CREATE VIEW IF NOT EXISTS %s_v AS SELECT record_id, project, status, decision, date, %s, "
            "json_extract(data,'$.decision_comment') AS decision_comment, created_at, updated_at "
            "FROM records WHERE kind='%s'" % (kind, cols, kind)
        )


# ---------------------------------------------------------------- derivation

DELTA_KEY = "~delta"
FULL_EVERY = 50  # plain configuration: a diffed text field is stored whole at least once every this many of its changes
DELTA_MIN_CHARS = 4096  # plain configuration: shorter text values are always stored whole
DELTA_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def text_sha(s):
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def common_prefix(a, b):
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[lo:mid] == b[lo:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def common_suffix(a, b):
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[len(a) - mid:len(a) - lo] == b[len(b) - mid:len(b) - lo]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def text_delta(old, new):
    """Edit ops turning old into new: n > 0 copies n characters, n < 0 skips -n, a string inserts itself."""
    p = common_prefix(old, new)
    s = common_suffix(old[p:], new[p:])
    om, nm = old[p:len(old) - s], new[p:len(new) - s]
    ops = []

    def put(op):
        if op == 0 or op == "":
            return
        if ops and type(ops[-1]) is type(op) and (isinstance(op, str) or (ops[-1] > 0) == (op > 0)):
            ops[-1] += op
        else:
            ops.append(op)

    put(p)
    line_diff(om.splitlines(True), nm.splitlines(True), put)
    put(s)
    return ops


def line_diff(a, b, put):
    """Emit ops turning lines a into lines b, anchored on lines that occur once on each side, in n log n time."""
    ca, cb = collections.Counter(a), collections.Counter(b)
    jb = {x: j for j, x in enumerate(b) if cb[x] == 1}
    pairs = [(i, jb[x]) for i, x in enumerate(a) if ca[x] == 1 and x in jb]
    tails, idx, prev = [], [], [None] * len(pairs)
    for k, (_, j) in enumerate(pairs):
        p = bisect.bisect_left(tails, j)
        prev[k] = idx[p - 1] if p else None
        if p == len(tails):
            tails.append(j)
            idx.append(k)
        else:
            tails[p], idx[p] = j, k
    chain, k = [], idx[-1] if idx else None
    while k is not None:
        chain.append(pairs[k])
        k = prev[k]
    ia = ja = 0
    for i, j in chain[::-1] + [(len(a), len(b))]:
        if i == ia and j == ja:
            if i < len(a):
                put(len(a[i]))
            ia, ja = i + 1, j + 1
            continue
        ga, gb = a[ia:i], b[ja:j]
        p = 0
        while p < len(ga) and p < len(gb) and ga[p] == gb[p]:
            p += 1
        s = 0
        while s < len(ga) - p and s < len(gb) - p and ga[-1 - s] == gb[-1 - s]:
            s += 1
        put(sum(map(len, ga[:p])))
        put(-sum(map(len, ga[p:len(ga) - s])))
        put("".join(gb[p:len(gb) - s]))
        put(sum(map(len, ga[len(ga) - s:])))
        if i < len(a):
            put(len(a[i]))
        ia, ja = i + 1, j + 1


def apply_delta(old, ops):
    out, i = [], 0
    for op in ops:
        if isinstance(op, str):
            out.append(op)
        elif isinstance(op, int) and op > 0 and i + op <= len(old):
            out.append(old[i:i + op])
            i += op
        elif isinstance(op, int) and op < 0 and i - op <= len(old):
            i -= op
        else:
            raise ValueError("bad diff op %r at %d of %d" % (op, i, len(old)))
    if i != len(old):
        raise ValueError("diff covers %d of %d characters" % (i, len(old)))
    return "".join(out)


def chain_length(con, rid, field):
    """Diffs of field since its last whole copy, read from the newest change that touched it; None when none is near."""
    rows = con.execute("SELECT json_extract(payload, ?) AS k, json_type(payload, ?) AS t FROM changes "
                       "WHERE record_id=? ORDER BY id DESC LIMIT ?",
                       ('$."%s"."%s".k' % (DELTA_KEY, field), '$."%s"' % field, rid, FULL_EVERY))
    for r in rows:
        if r["k"] is not None:
            return r["k"]
        if r["t"] is not None:
            return 0
    return None


def encode_change(op, payload, prev, length):
    """Encode eligible update fields using the chain length preceding this change."""
    stored = dict(payload)
    if op == "update":
        deltas = {}
        for k, v in payload.items():
            old = prev.get(k)
            if not (isinstance(v, str) and isinstance(old, str) and len(v) >= DELTA_MIN_CHARS and DELTA_FIELD.match(k)):
                continue
            n = length(k)
            if n is None or n + 1 >= FULL_EVERY:
                continue
            ops = text_delta(old, v)
            enc = {"k": n + 1, "ops": ops, "sha": text_sha(v)}
            if apply_delta(old, ops) != v or len(json.dumps(enc, ensure_ascii=False)) >= len(json.dumps(v, ensure_ascii=False)):
                continue
            deltas[k] = enc
            del stored[k]
        if deltas:
            stored[DELTA_KEY] = deltas
    return stored


def store_change(con, kind, rid, op, payload, actor, at, reason, prev):
    """Insert a change and return its id."""
    stored = encode_change(op, payload, prev, lambda k: chain_length(con, rid, k))
    c = con.execute(
        "INSERT INTO changes(kind,record_id,op,payload,actor,at,reason) VALUES(?,?,?,?,?,?,?)",
        (kind, rid, op, json.dumps(stored, ensure_ascii=False, sort_keys=True), actor, at, reason),
    )
    return c.lastrowid


def fold(state, op, payload, at, actor):
    """Fold one logical change into a record state dict; a null value in an update removes the key."""
    if op == "add":
        state = dict(payload)
        state.setdefault("decision", "pending")
    elif op == "update":
        for k, v in payload.items():
            if v is None:
                state.pop(k, None)
            else:
                state[k] = v
    elif op == "decide":
        state["decision"] = payload["decision"]
        state["decision_comment"] = payload.get("comment", "")
        state["decided_at"] = at
        state["decided_by"] = actor
    return state


def reconstruct_version(state, ch):
    """Return (state after change row ch, its logical payload); raises ValueError when a diff does not rebuild."""
    payload = json.loads(ch["payload"])
    deltas = payload.pop(DELTA_KEY, None) if ch["op"] == "update" else None
    for k, enc in (deltas or {}).items():
        base = state.get(k)
        try:
            v = apply_delta(base, enc["ops"]) if isinstance(base, str) else None
        except (TypeError, KeyError, ValueError):
            v = None
        if v is None or text_sha(v) != enc.get("sha"):
            raise ValueError("change %s: field %s of %s does not rebuild from its diff" % (ch["id"], k, ch["record_id"]))
        payload[k] = v
    if deltas:
        payload = dict(sorted(payload.items()))
    return fold(state, ch["op"], payload, ch["at"], ch["actor"]), payload


def record_versions(con, rid, upto=None):
    """Yield (change row, logical payload, state after it) for one record in change order."""
    state = {}
    q = "SELECT * FROM changes WHERE record_id=?" + (" AND id<=?" if upto is not None else "") + " ORDER BY id"
    for ch in con.execute(q, (rid,) if upto is None else (rid, upto)):
        state, payload = reconstruct_version(dict(state), ch)
        yield ch, payload, state


def history_rows(con, rid):
    """Change rows of a record as dicts whose payload text holds the logical change, diffs expanded."""
    out = []
    for ch, payload, _ in record_versions(con, rid):
        d = dict(ch)
        if '"%s":' % DELTA_KEY in ch["payload"]:
            d["payload"] = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        out.append(d)
    return out


def derive_all(con, each=None):
    """Replay the whole changes table and return {record_id: row dict} as the records table should be; each(ch, payload) sees every replayed change."""
    out = {}
    for ch in con.execute("SELECT * FROM changes ORDER BY id"):
        rid = ch["record_id"]
        cur = out.get(rid)
        state, payload = reconstruct_version(dict(cur["state"]) if cur else {}, ch)
        if each:
            each(ch, payload)
        out[rid] = {
            "state": state,
            "kind": ch["kind"],
            "created_at": cur["created_at"] if cur else ch["at"],
            "updated_at": ch["at"],
            "last_change_id": ch["id"],
        }
    return out


def row_from(rid, d):
    s = d["state"]
    return (
        rid, d["kind"], s.get("project"), s.get("status"), s.get("decision", "pending"), s.get("date"),
        json.dumps(s, ensure_ascii=False, sort_keys=True), d["created_at"], d["updated_at"], d["last_change_id"],
    )


def upsert_record(con, rid, d):
    con.execute(
        "INSERT INTO records(record_id,kind,project,status,decision,date,data,created_at,updated_at,last_change_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(record_id) DO UPDATE SET kind=excluded.kind, project=excluded.project, "
        "status=excluded.status, decision=excluded.decision, date=excluded.date, data=excluded.data, "
        "updated_at=excluded.updated_at, last_change_id=excluded.last_change_id",
        row_from(rid, d),
    )


def rebuild(con):
    """Rebuild the records table from changes inside one transaction."""
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DELETE FROM records")
        for rid, d in derive_all(con).items():
            upsert_record(con, rid, d)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def get_record(con, rid):
    r = con.execute("SELECT * FROM records WHERE record_id=?", (rid,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["data"] = json.loads(d["data"])
    return d


# ---------------------------------------------------------------- writes

def secret_in(obj):
    """Return the first credential match in any decoded string, key or value of obj, or None."""
    if isinstance(obj, str):
        return SECRET_RE.search(obj)
    if isinstance(obj, dict):
        obj = [x for kv in obj.items() for x in kv]
    if isinstance(obj, (list, tuple)):
        for x in obj:
            m = secret_in(x)
            if m:
                return m
    return None


def check_secrets(obj):
    m = secret_in(obj)
    if m:
        raise SystemExit("refused: change looks like it contains a secret (%s...)" % m.group(0)[:8])


def closure_problems(kind, old, new):
    """Return the missing closure fields when a deferred record newly becomes done, superseded or obsolete."""
    if kind != "deferred" or new.get("status") == (old or {}).get("status"):
        return []
    st, need = new.get("status"), []
    filled = lambda k: isinstance(new.get(k), str) and new[k].strip()
    if st == "done":
        if not filled("closed_file_line"):
            need.append("closed_file_line")
        ct = new.get("closed_test")
        if not filled("closed_test"):
            need.append("closed_test")
        elif ct.strip().lower().startswith("n/a") and len(ct.strip()[3:].lstrip(": ").strip()) < 12:
            need.append("closed_test (n/a needs 'n/a: <reason>' of at least 12 characters)")
    elif st in ("superseded", "obsolete") and not filled("closed_reason"):
        need.append("closed_reason")
    return need


def canonical_fields(kind, op, payload):
    """Return (payload with deferred status and priority in canonical form, notes); refuse other literals."""
    if op == "decide" or kind != "deferred":
        return payload, []
    out, notes = dict(payload), []
    if "status" in out:
        v = out["status"]
        if v is None or (isinstance(v, str) and not v.strip()):
            if op != "add":
                raise SystemExit("refused: status cannot be removed from a deferred record; allowed: %s. Nothing was written." % DEFERRED_ALLOWED)
            del out["status"]
        elif not isinstance(v, str):
            raise SystemExit("refused: status must be a string for deferred records, got %s. Nothing was written." % type(v).__name__)
        else:
            f = v.strip().lower()
            if f in DEFERRED_STATUSES:
                new = f
            elif f in DEFERRED_STATUS_ALIASES:
                new = DEFERRED_STATUS_ALIASES[f]
            else:
                raise SystemExit(
                    "refused: status %r is not allowed for deferred records; allowed: %s; aliases: accepted, deferred, "
                    "in_progress, in-progress, investigating -> open; resolved, closed, implemented, implemented-local, "
                    "delivered, gone, decided, obsolete-premise -> closure-pending. Nothing was written." % (v, DEFERRED_ALLOWED))
            if new != v:
                notes.append("status %r -> %r" % (v, new))
            out["status"] = new
    if "status" not in out and op == "add":
        out["status"] = "open"
        notes.append("status (missing) -> 'open'")
    if "priority" in out:
        v = out["priority"]
        if v is None:
            if op == "add":
                del out["priority"]
        elif not isinstance(v, str):
            raise SystemExit("refused: priority must be a string for deferred records, got %s. Nothing was written." % type(v).__name__)
        else:
            f = v.strip().lower()
            if not f or f in PRIORITY_ALIASES:
                new = PRIORITY_ALIASES.get(f)
            elif v in PRIORITIES:
                new = v
            else:
                raise SystemExit(
                    "refused: priority %r is not allowed for deferred records; allowed: P0, P1, P2, P3 (p0-p3 and "
                    "priority:p0-p3 are accepted), or none or empty for no priority; put any other text in "
                    "priority_note. Nothing was written." % v)
            if new != v:
                notes.append("priority %r -> %s" % (v, "(unset)" if new is None else repr(new)))
            if new is None and op == "add":
                del out["priority"]
            else:
                out["priority"] = new
    return out, notes


def insert_change(con, kind, rid, op, payload, actor, reason):
    """Append one change and refresh the record's row inside the caller's transaction; returns the change id."""
    cur = con.execute("SELECT * FROM records WHERE record_id=?", (rid,)).fetchone()
    if op == "add" and cur is not None:
        raise SystemExit("refused: record %s already exists; use update" % rid)
    if op != "add" and cur is None:
        raise SystemExit("refused: record %s does not exist" % rid)
    if cur is not None and cur["kind"] != kind:
        raise SystemExit("refused: record %s is kind %s" % (rid, cur["kind"]))
    bad = id_problem(kind, rid) if op == "add" else None
    if bad:
        raise SystemExit("refused: %s: %s" % (rid, bad))
    payload, notes = canonical_fields(kind, op, payload)
    if notes:
        reason = ((reason + " ") if reason else "") + "[canonicalised: " + "; ".join(notes) + "]"
    if DELTA_KEY in payload:
        raise SystemExit("refused: %s is a reserved field name" % DELTA_KEY)
    check_secrets([payload, actor, reason, rid])
    at = now()
    prev = json.loads(cur["data"]) if cur else {}
    pre = fold(dict(prev), op, json.loads(json.dumps(payload)), at, actor)
    missing = closure_problems(kind, prev if cur else None, pre)
    if missing:
        raise SystemExit("refused: %s to status %s needs: %s" % (rid, pre.get("status"), ", ".join(missing)))
    cid = store_change(con, kind, rid, op, payload, actor, at, reason, prev)
    ch = con.execute("SELECT * FROM changes WHERE id=?", (cid,)).fetchone()
    state, _ = reconstruct_version(dict(prev), ch)
    d = {"state": state, "kind": kind, "created_at": cur["created_at"] if cur else at,
         "updated_at": at, "last_change_id": ch["id"]}
    upsert_record(con, rid, d)
    return ch["id"]


def write_changes(con, items, actor, reason, before_commit=None, precheck=None):
    """Write (kind, rid, op, payload) items in one transaction; precheck and before_commit may raise to roll back."""
    con.execute("BEGIN IMMEDIATE")
    try:
        if precheck:
            precheck()
        ids = [insert_change(con, k, rid, op, p, actor, reason) for k, rid, op, p in items]
        if before_commit:
            before_commit()
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return ids


def write_change(con, kind, rid, op, payload, actor, reason):
    """Append one change and refresh the record's current row in a single transaction; returns the change id."""
    return write_changes(con, [(kind, rid, op, payload)], actor, reason)[0]


def auto_id(kind):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    return "%s-%s-%s" % (PREFIX[kind], stamp, hashlib.sha1(os.urandom(8)).hexdigest()[:4])


def default_actor():
    return os.environ.get("RECORDS_ACTOR") or getpass.getuser()


# ---------------------------------------------------------------- rendering

def md_cell(v):
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        v = json.dumps(v, ensure_ascii=False)
    return str(v).replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def header_line(rid, generated):
    return "<!-- source=records.sqlite3 record_id=%s generated=%s do-not-edit -->" % (rid, generated)


def render_record(rec, history, generated):
    rid, kind, s = rec["record_id"], rec["kind"], rec["data"]
    lines = [header_line(rid, generated), "# %s" % rid, "",
             "本文件由 `records.sqlite3` 生成（记录 `%s`，生成时间 %s），请勿编辑。" % (rid, generated),
             "审阅后在对话中答复「批准」或「退回」并附意见；主会话用 `records.py decide %s 批准|退回 --comment …` 记录。" % rid,
             "", "| 字段 | 值 |", "|---|---|", "| kind | %s |" % kind]
    first = ["project", "status", "decision", "decision_comment", "decided_at", "decided_by", "date"]
    first += VIEW_FIELDS[kind]
    seen = set()
    for k in first + sorted(s.keys()):
        if k in seen or k not in s:
            continue
        seen.add(k)
        lines.append("| %s | %s |" % (k, md_cell(s[k])))
    lines += ["", "## 历史", "", "| # | at | actor | op | reason | payload |", "|---|---|---|---|---|---|"]
    for h in history:
        lines.append("| %s | %s | %s | %s | %s | %s |" % (h["id"], h["at"], md_cell(h["actor"]), h["op"],
                                                          md_cell(h["reason"]), md_cell(h["payload"])))
    return "\n".join(lines) + "\n"


def render_index(kind, rows, generated):
    rid = "index:%s" % kind
    label = LABEL_FIELD[kind]
    lines = [header_line(rid, generated), "# %s records (%d)" % (kind, len(rows)), "",
             "本索引由 `records.sqlite3` 生成（生成时间 %s），请勿编辑。查询用 `records.py query --kind %s`。" % (generated, kind),
             "", "| id | date | project | status | decision | %s |" % label, "|---|---|---|---|---|---|"]
    for r in rows:
        s = json.loads(r["data"])
        lab = md_cell(s.get(label, ""))
        if len(lab) > 120:
            lab = lab[:117] + "..."
        lines.append("| [%s](%s.md) | %s | %s | %s | %s | %s |" % (
            r["record_id"], r["record_id"], md_cell(r["date"]), md_cell(r["project"]), md_cell(r["status"]),
            md_cell(r["decision"]), lab))
    return "\n".join(lines) + "\n"


def exclusive_rename(src, dst):
    """Rename src to dst, raising FileExistsError when dst exists; return False where the platform has no such call."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if hasattr(libc, "renamex_np"):
            rc = libc.renamex_np(os.fsencode(str(src)), os.fsencode(str(dst)), 4)
        elif hasattr(libc, "renameat2"):
            rc = libc.renameat2(-100, os.fsencode(str(src)), -100, os.fsencode(str(dst)), 1)
        else:
            return False
    except (OSError, AttributeError):
        return False
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
        return False
    if err == errno.EEXIST:
        raise FileExistsError(err, os.strerror(err), str(dst))
    raise OSError(err, os.strerror(err), str(dst))


def link_no_replace(src, dst):
    """Give dst the content of src without replacing an existing dst; return True when dst is a hard link of src."""
    src, dst = str(src), str(dst)
    try:
        os.link(src, dst)
        return True
    except FileExistsError:
        raise
    except OSError:
        pass
    loose = "refused: the filesystem for %s does not keep files private (group or other bits set)" % dst
    data = pathlib.Path(src).read_bytes()
    mode = os.stat(src).st_mode & 0o700
    stage = os.path.join(os.path.dirname(dst) or ".", ".tmp-nr-%d-%s" % (os.getpid(), os.urandom(4).hex()))
    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            if os.fstat(f.fileno()).st_mode & 0o077:
                raise SystemExit(loose)
            f.write(data)
        if exclusive_rename(stage, dst):
            return False
        dfd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
        try:
            with os.fdopen(dfd, "wb") as f:
                if os.fstat(f.fileno()).st_mode & 0o077:
                    raise SystemExit(loose)
                f.write(data)
        except Exception as e:
            raise OSError(getattr(e, "errno", None) or errno.EIO,
                          "%s was created but not completed (%s); it is left in place" % (dst, e))
        return False
    finally:
        try:
            os.unlink(stage)
        except FileNotFoundError:
            pass


def write_readonly(path, text, exclusive=False):
    """Atomically replace path with an owner-read-only file holding text; exclusive refuses an existing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o400)
        if os.stat(tmp).st_mode & 0o077:
            raise SystemExit("refused: the filesystem for %s does not keep files private (group or other bits set)" % path)
        if exclusive:
            link_no_replace(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def keep_private(path, text):
    """Make an unchanged generated file owner-only; a link or shared inode is republished as a new private file."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return
    if not st.st_mode & 0o077:
        return
    if not stat.S_ISLNK(st.st_mode) and st.st_nlink == 1:
        drop_group_other(path)
        if not os.stat(str(path)).st_mode & 0o077:
            return
    write_readonly(path, text)


def switch_to_generated(path, raw, text, kept=None):
    """Replace path by generated text; a displaced file whose bytes are not raw is kept and named in a FileGuard.

    With a kept list the displaced file is never unlinked and its name is appended, as a writer may still hold it open.
    """
    aside = path.with_name(".displaced-%d-%s-%s" % (os.getpid(), os.urandom(4).hex(), path.name))
    try:
        os.rename(str(path), str(aside))
    except FileNotFoundError:
        aside = None
    try:
        write_readonly(path, text, exclusive=True)
    except FileExistsError:
        raise FileGuard("%s was recreated during the switch%s" % (path, "; the earlier file is kept as %s" % aside if aside else ""))
    except (Exception, SystemExit) as e:
        if aside is None:
            raise FileGuard("%s was not written: %s" % (path, e))
        try:
            linked = link_no_replace(aside, path)
            if linked:
                os.unlink(str(aside))
        except (OSError, SystemExit):
            raise FileGuard("%s was not written (%s); the earlier file is kept as %s" % (path, e, aside))
        if not linked:
            raise FileGuard("%s was not written (%s); its content is restored as a copy and the earlier file is kept as %s"
                            % (path, e, aside))
        raise FileGuard("%s was not written (%s); the earlier file is restored" % (path, e))
    if aside is None:
        return
    if aside.read_bytes() != raw:
        raise FileGuard("%s changed during the switch; the edited file is kept as %s" % (path, aside))
    if kept is not None:
        kept.append(str(aside))
    else:
        os.unlink(str(aside))


def id_problem(kind, rid):
    """Return why rid cannot name a single file for kind, or None."""
    if kind == "memory":
        return None if MEMORY_ID_RE.match(rid) else "memory id must be mem-<slug>/<file>.md"
    if not rid or rid in (".", "..") or "/" in rid or "\\" in rid or "\0" in rid:
        return "id must be one file name, without separators"
    return None


def kind_dir(kind):
    """Return the output directory of kind, refusing one that resolves outside the store."""
    d = HOME / kind
    if d.resolve() != HOME.resolve() / kind:
        raise FileGuard("%s resolves to %s, outside the store; refusing to write through it" % (d, d.resolve()))
    return d


def record_path(kind, rid):
    bad = id_problem(kind, rid)
    if bad:
        raise FileGuard("%s: %s" % (rid, bad))
    return kind_dir(kind) / ("%s.md" % rid)


def render_one(con, rid):
    rec = get_record(con, rid)
    if rec is None:
        return None
    if rec["kind"] == "memory":
        if rec["data"].get("role") == "index":
            write_memory_index(con, rec["data"]["project"])
        else:
            render_memory(rec)
        return rec["kind"]
    if rec["kind"] == "task":
        render_task(rec)
        return rec["kind"]
    hist = history_rows(con, rid)
    gen = now()
    write_readonly(record_path(rec["kind"], rid), render_record(rec, hist, gen))
    return rec["kind"]


def render_kind_index(con, kind):
    if kind == "memory":
        return
    rows = con.execute("SELECT * FROM records WHERE kind=? ORDER BY date DESC, record_id", (kind,)).fetchall()
    write_readonly(kind_dir(kind) / "index.md", render_index(kind, rows, now()))


def render_after_write(con, rid):
    kind = render_one(con, rid)
    if kind:
        render_kind_index(con, kind)


def render_all(con, kind=None):
    kinds = [kind] if kind else list(KINDS)
    n = 0
    for k in kinds:
        for r in con.execute("SELECT record_id FROM records WHERE kind=?", (k,)).fetchall():
            try:
                render_one(con, r["record_id"])
                n += 1
            except FileGuard as e:
                print("refused: %s" % e, file=sys.stderr)
        render_kind_index(con, k)
    return n


# ---------------------------------------------------------------- memory and task files

MEM_MARKER = "<!-- generated from records.sqlite3; change it with records.py memory-* commands, never by hand -->"
MEM_SUFFIX = "\n" + MEM_MARKER + "\n"
SLUG_RE = re.compile(r"^-?[A-Za-z0-9][A-Za-z0-9-]*$")
MEMFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")
MEMORY_ID_RE = re.compile(r"^mem--?[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._-]*\.md$")
LINK_RE = r"\[([^\]\n]*)\]\(([^)\s]+)\)"
SEG_RE = re.compile(LINK_RE + r"(.*?)(?= · " + LINK_RE + r"|$)")
RAW_LINK_RE = re.compile(r"\]\(([^)\s]+\.md)\)")
FILL_MARK = "<<FILL"
LIVE = ("active", "unlisted")
BLOCK_INDICATOR_RE = re.compile(r"^[>|][-+0-9]*$")
# Plain configuration: Claude Code loads only the top 200 lines or 25 KB of MEMORY.md.
INDEX_MAX_LINES = 150
INDEX_MAX_BYTES = 18000
INDEX_LINE_MAX_CHARS = 150
INDEX_WARN_SHARE = 0.8
DEFAULT_PRIORITY = 50
TOP_PRIORITY = 10
OMITTED_LINE = "- 其余 %d 条未列出：records.py query --kind memory --text <词>"
STALE_DAYS = 30
HOOK_IGNORED = "note: hook text is not stored; MEMORY.md shows each memory's description (change it with memory-update --description)"
LEGACY_SOURCE = "legacy (pre-2026-12-01)"
CONFIRMED_RE = re.compile(r"\n\(confirmed \d{4}-\d\d-\d\d\)\n\Z")
SOURCE_FORMS = "an Owner quote in 「」, a record id (rul-, dfr-, task-, acc-) or a transcript reference 'session <id> YYYY-MM-DD'"
SOURCE_RE = re.compile(r"(?:「[^」\n]+」|(?:rul|dfr|task|acc)-[A-Za-z0-9]\S*|session[ :]+[0-9A-Za-z-]{8,}\s+\d{4}-\d\d-\d\d)")
OWNER_SOURCE_RE = re.compile(r"^(?:「|rul-)")
# Lines (after leading markup) that read as instructions injected from outside; always refused.
INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\b", re.I),
    re.compile(r"system\s*:", re.I),
    re.compile(r"<\s*/?\s*system-reminder", re.I),
    re.compile(r"you\s+must\s+now\b", re.I),
)
# An imperative addressed to the assistant; refused unless the source is an Owner quote or ruling.
ADDRESSED_RE = re.compile(r"(?:the\s+assistant|claude|assistant)\s*[,:]\s*\S", re.I)
LINE_LEAD_RE = re.compile(r"^[\s>*#`\"'-]*")
# One-time priority pass (memory-backfill): 80 hubs/archives and dated project snapshots, 10 Owner rulings and feedback, else 50.
HUB_FILE_RE = re.compile(r"^memory-(?:hub|archive)-")
OWNER_FILE_RE = re.compile(r"^(?:owner-|feedback-|rul-)")
DATED_FILE_RE = re.compile(r"\d{4}-\d\d(?:-\d\d)?")


class FileGuard(Exception):
    """A rendered file on disk differs from what the store last wrote."""


ANY = object()




def slug_of(value):
    """Map a project path to its Claude Code slug; a value without a slash is already a slug."""
    s = re.sub(r"[^A-Za-z0-9]", "-", value) if "/" in value else (value if value.startswith("-") else "-" + value)
    if not SLUG_RE.match(s):
        raise SystemExit("bad project slug %r" % value)
    return s


def mem_rid(slug, name):
    if not MEMFILE_RE.match(name):
        raise SystemExit("bad memory file name %r; use letters, digits, ., _ or - and end in .md" % name)
    return "mem-%s/%s" % (slug, name)


def memory_path(slug, name):
    return MEMORY_ROOT / slug / "memory" / name


def split_memory(text):
    """Split a memory file into (frontmatter, body); the frontmatter keeps both --- lines."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            return text[:end + 5], text[end + 5:]
    return "", text


def fm_unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)
        except ValueError:
            return v[1:-1]
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def fm_block(key):
    """Return the pattern for a top-level `key: >` or `key: |` block scalar with its indented lines."""
    return re.compile(r"^%s:[ \t]*[>|][-+0-9]*[ \t]*(?:#.*)?$(?:(?:\n[ \t]*(?=\n))*\n[ \t]+[^ \t\n].*)*" % key, re.M)


def fm_get(fm, key):
    b = fm_block(key).search(fm)
    if b:
        rows = [l.strip(" \t\r") for l in b.group(0).split("\n")[1:]]
        folded = ">" in b.group(0).split("\n")[0].split("#")[0]
        return (" " if folded else "\n").join(r for r in rows if r or not folded).strip(" \t\r\n")
    m = re.search(r"^%s:[ \t]*(.*)$" % key, fm, re.M) or (key == "type" and re.search(r"^[ \t]+type:[ \t]*(.*)$", fm, re.M))
    return fm_unquote(m.group(1)) if m else ""


def fm_set(fm, key, value):
    """Replace one frontmatter value (a block scalar whole), or insert it before the closing ---; never re-serialises YAML."""
    line = "%s: %s" % (key, json.dumps(value, ensure_ascii=False) if key == "description" else value)
    b = fm_block(key).search(fm)
    head = b.group(0).split("\n")[0] if b else (re.search(r"^%s:[ \t]*[>|].*$" % key, fm, re.M) or [""])[0]
    if head and (not b or "#" in head):
        raise SystemExit("refused: the %s header %r is a block scalar form this tool cannot replace; edit the note by hand and run memory-adopt" % (key, head))
    pat = fm_block(key) if b else re.compile(r"^%s:[ \t]*.*$" % key, re.M)
    if key == "type" and not pat.search(fm):
        pat = re.compile(r"^([ \t]+)type:[ \t]*.*$", re.M)
        if pat.search(fm):
            return pat.sub(lambda m: m.group(1) + line, fm, count=1)
    if pat.search(fm):
        return pat.sub(lambda m: line, fm, count=1)
    if not fm:
        return "---\n%s\n---\n" % line
    return fm[:-4] + line + "\n---\n"


def parse_index_line(line):
    """Return link segments for a `- [label](file)…` line when they re-render to exactly the line, else None."""
    if not line.startswith("- "):
        return None
    rest, segs, pos = line[2:], [], 0
    while True:
        m = SEG_RE.match(rest, pos)
        if not m:
            return None
        segs.append({"label": m.group(1), "file": m.group(2), "after": m.group(3)})
        pos = m.end()
        if pos == len(rest):
            break
        if not rest.startswith(" · ", pos):
            return None
        pos += 3
    entry = {"segs": segs}
    return entry if render_index_line(entry) == line else None


def render_index_line(entry):
    if "raw" in entry:
        return entry["raw"]
    return "- " + " · ".join("[%s](%s)%s" % (g["label"], g["file"], g["after"]) for g in entry["segs"])


def index_entry(line):
    return parse_index_line(line) or {"raw": line}


def index_links(lines):
    """Return the memory files an index links to, from structured segments and raw lines alike."""
    out = []
    for e in lines:
        out += [g["file"] for g in e["segs"]] if "segs" in e else RAW_LINK_RE.findall(e["raw"])
    return out


def memory_content(s):
    """Return the unmarked file content of a memory or index record."""
    if s.get("role") == "index":
        return "\n".join(render_index_line(e) for e in s["lines"])
    return s["frontmatter"] + s["body"]


def memory_text(s):
    """Return a note's file text; MEMORY.md text comes only from generate_memory_index."""
    confirmed = "\n(confirmed %s)\n" % s["last_confirmed"] if s.get("role") == "note" and s.get("last_confirmed") else ""
    return memory_content(s) + confirmed + MEM_SUFFIX


def unmark(text, note=True):
    """Strip the generated marker, and for a note its confirmation line; None when text has no marker."""
    if not text.endswith(MEM_SUFFIX):
        return None
    body = text[:-len(MEM_SUFFIX)]
    return CONFIRMED_RE.sub("", body, count=1) if note else body


def today():
    return now()[:10]


def check_source(source):
    """Validate an explicit source; without one, record the writing actor as actor:<RECORDS_ACTOR>."""
    if source is None:
        return "actor:%s" % (os.environ.get("RECORDS_ACTOR") or "unknown")
    if not source.strip() or not SOURCE_RE.match(source.strip()):
        raise SystemExit("refused: --source must be %s; got %r. Nothing was written." % (SOURCE_FORMS, source))
    return source.strip()


def check_injection(texts, source):
    """Refuse text with a line that reads as an instruction injected from outside; the refusal names the line."""
    owner = bool(source) and bool(OWNER_SOURCE_RE.match(source))
    for label, text in texts:
        for n, line in enumerate((text or "").split("\n"), 1):
            lead = LINE_LEAD_RE.sub("", line, count=1)
            if any(p.match(lead) for p in INJECTION_PATTERNS) or (not owner and ADDRESSED_RE.match(lead)):
                raise SystemExit("refused: %s line %d looks like an injected instruction: %r. Nothing was written."
                                 % (label, n, line.strip()[:120]))


def note_payload(slug, name, text, status):
    fm, body = split_memory(text)
    mod = fm_get(fm, "modified")
    return {"project": slug, "file": name, "role": "note", "frontmatter": fm, "body": body,
            "name": fm_get(fm, "name"), "description": fm_get(fm, "description"), "type": fm_get(fm, "type"),
            "status": status, "date": mod[:10] if re.match(r"\d{4}-\d\d-\d\d", mod) else now()[:10]}


def index_payload(slug, text):
    return {"project": slug, "file": "MEMORY.md", "role": "index", "status": "active", "date": now()[:10],
            "lines": [index_entry(l) for l in text.split("\n")]}


def read_text(path):
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def guard_overwrite(path, old_text, new_text, marked):
    """Refuse to replace a file that holds neither the store's last render nor the new one."""
    cur = read_text(path)
    if cur is None or cur == new_text or (old_text is not None and cur == old_text):
        return
    if old_text is None and not os.stat(str(path)).st_mode & 0o222 and (not marked or unmark(cur) is not None):
        return
    raise FileGuard("%s differs from the store (edited by hand?); next: records.py %s to take the disk version, "
                    "or delete the file and run records.py render to discard it"
                    % (path, "memory-adopt" if marked else "task-update --body-file"))


def memory_target(slug, name):
    """Return the memory file path, refusing one that resolves outside MEMORY_ROOT/<slug>/memory itself."""
    p = memory_path(slug, name)
    want = pathlib.Path(os.path.realpath(str(MEMORY_ROOT))) / slug / "memory"
    real = pathlib.Path(os.path.realpath(str(p)))
    if real.parent != want or real.name != name:
        raise FileGuard("%s resolves to %s, not the main slug folder %s; refusing to write through it" % (p, real, want))
    return p


def own_folder(slug):
    """True when MEMORY_ROOT/<slug>/memory is the slug's own folder, not a link to another one."""
    try:
        memory_target(slug, "MEMORY.md")
        return True
    except FileGuard:
        return False


def entry_files(e):
    return [g["file"] for g in e["segs"]] if "segs" in e else RAW_LINK_RE.findall(e["raw"])


def entry_priority(e):
    return e.get("priority", DEFAULT_PRIORITY)


def fit_line(e):
    """Render an index entry, shortening hook text from the last link backwards to fit INDEX_LINE_MAX_CHARS."""
    if "segs" not in e or len(render_index_line(e)) <= INDEX_LINE_MAX_CHARS:
        return render_index_line(e)
    segs = [dict(g) for g in e["segs"]]
    for g in reversed(segs):
        over = len(render_index_line({"segs": segs})) - INDEX_LINE_MAX_CHARS
        if over <= 0:
            break
        a = g["after"]
        keep = a[:len(a) - over - 1].rstrip() if len(a) - over - 1 > 0 else ""
        g["after"] = keep + "…" if len(keep.strip(" —-·:")) >= 2 else ""
    return render_index_line({"segs": segs})


def ordered_index(con, slug):
    """Return (fixed head lines, entries by priority then stored position, fixed tail lines), or None when retired."""
    idx = get_record(con, mem_rid(slug, "MEMORY.md"))
    if idx is None or idx["data"].get("status") not in LIVE:
        return None
    lines = idx["data"]["lines"]
    linked = [i for i, e in enumerate(lines) if entry_files(e)]
    if not linked:
        return lines, [], []
    return lines[:linked[0]], sorted(lines[linked[0]:linked[-1] + 1], key=entry_priority), lines[linked[-1] + 1:]


def one_link_entries(entry):
    """Split an index entry into one entry per link with no stored hook; other entries are returned unchanged."""
    if "segs" not in entry:
        return [entry]
    return [dict(entry, segs=[dict(g, after="")]) for g in entry["segs"]]


def derived_entries(con, slug, entries):
    """Return one entry per linked note whose hook is the note's own description, so the index cannot drift from it."""
    recs = memory_records(con, slug)
    out = []
    for e in entries:
        for one in one_link_entries(e):
            if "segs" in one:
                r = recs.get(one["segs"][0]["file"])
                d = " ".join(((r["data"].get("description") or "") if r else "").split())
                one["segs"][0]["after"] = " — " + d if d else ""
            out.append(one)
    return out


def generate_memory_index(con, slug):
    """Return MEMORY.md text from the store, cut by priority to the line and byte budget, with omitted entries counted."""
    parts = ordered_index(con, slug)
    if parts is None:
        return None
    head, mid, tail = parts
    head, tail = [render_index_line(e) for e in head], [render_index_line(e) for e in tail]
    mid = sorted(derived_entries(con, slug, mid), key=entry_priority)
    body = [fit_line(e) for e in mid]

    def build(lines):
        t = "\n".join(head + lines + tail) + MEM_SUFFIX
        return t, t.count("\n") <= INDEX_MAX_LINES and len(t.encode("utf-8")) <= INDEX_MAX_BYTES

    k = len(body)
    text, ok = build(body)
    while not ok and k > 0:
        k -= 1
        text, ok = build(body[:k] + [OMITTED_LINE % (len(body) - k)])
    return {"slug": slug, "text": text, "lines": text.count("\n"), "bytes": len(text.encode("utf-8")), "over": not ok,
            "omitted": [(entry_files(e) or [render_index_line(e)[:40]])[0] for e in mid[k:]],
            "omitted_top": sum(1 for e in mid[k:] if entry_priority(e) <= TOP_PRIORITY),
            "long": [l for l in body[:k] if len(l) > INDEX_LINE_MAX_CHARS]}


def budget_message(g):
    msg = "MEMORY.md for %s: %d lines, %d bytes; budget %d lines, %d bytes" % (
        g["slug"], g["lines"], g["bytes"], INDEX_MAX_LINES, INDEX_MAX_BYTES)
    if g["omitted"]:
        msg += "; %d entries omitted, %d of them at priority <= %d" % (len(g["omitted"]), g["omitted_top"], TOP_PRIORITY)
    if g["long"]:
        msg += "; %d lines stay over %d characters after shortening hooks" % (len(g["long"]), INDEX_LINE_MAX_CHARS)
    if g["omitted"]:
        msg += "; omitted: %s" % ", ".join(g["omitted"])
    if g["over"]:
        msg += "; still over budget with every entry left out: shorten the fixed header and footer text"
    return ("WARNING: priority-%d memories left out of MEMORY.md. " % TOP_PRIORITY if g["omitted_top"] else "") + msg


def retire_displaced(path, expected):
    """Delete path; with expected text, move it aside first and keep the aside file when its bytes differ."""
    if expected is ANY:
        path.unlink()
        return
    aside = path.with_name(".displaced-%d-%s-%s" % (os.getpid(), os.urandom(4).hex(), path.name))
    os.rename(str(path), str(aside))
    if aside.read_bytes() != (expected or "").encode("utf-8"):
        raise FileGuard("%s changed before it was retired; the edited file is kept as %s" % (path, aside))
    os.unlink(str(aside))


def read_in_folder(path, slug):
    """Read path through one no-follow open and require that open file to sit in the slug's memory folder; None when absent."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SystemExit("refused: %s cannot be opened without following a link (%s)" % (path, e))
    with os.fdopen(fd, "rb") as f:
        if hasattr(fcntl, "F_GETPATH"):
            real = fcntl.fcntl(f.fileno(), fcntl.F_GETPATH, b"\0" * 1024).split(b"\0")[0].decode("utf-8", "surrogateescape")
        else:
            real = os.readlink("/proc/self/fd/%d" % f.fileno())
        want = os.path.join(os.path.realpath(str(MEMORY_ROOT)), slug, "memory")
        if os.path.dirname(os.path.realpath(real)) != want:
            raise SystemExit("refused: %s opened %s, outside the slug folder %s" % (path, real, want))
        return f.read().decode("utf-8")


def check_index_file(con, slug):
    """Refuse when MEMORY.md on disk is not the text the store's current state renders; return the text read, or None."""
    g = generate_memory_index(con, slug)
    p = memory_path(slug, "MEMORY.md")
    if not own_folder(slug):
        return None
    cur = read_in_folder(p, slug)
    if g is not None and cur not in (None, g["text"]):
        raise SystemExit("refused: %s differs from the store's last render (edited by hand?); next: records.py render --kind "
                         "memory overwrites it, or save your edit elsewhere first" % p)
    return cur


def write_memory_index(con, slug, force=False, expected=ANY, kept=None):
    """The only writer of MEMORY.md; with expected (text or None) a file whose bytes differ is kept, never replaced."""
    g = generate_memory_index(con, slug)
    if g is None:
        p = memory_path(slug, "MEMORY.md")
        if get_record(con, mem_rid(slug, "MEMORY.md")) and own_folder(slug) and p.exists():
            cur = read_text(p)
            if os.stat(str(p)).st_mode & 0o222 or unmark(cur) is None:
                raise FileGuard("%s is not a generated file (edited by hand?); delete it by hand" % p)
            retire_displaced(p, expected)
            return True
        return False
    if g["omitted"] or g["long"] or g["over"]:
        print("warning: %s" % budget_message(g), file=sys.stderr)
    p = memory_target(slug, "MEMORY.md")
    cur = read_text(p)
    writable = cur is not None and os.stat(str(p)).st_mode & 0o222
    if cur == g["text"] and not writable:
        keep_private(p, g["text"])
        return False
    if cur is not None and not force and (writable or unmark(cur) is None):
        raise FileGuard("%s is not a generated file (edited by hand?); next: delete it and run records.py render --kind memory" % p)
    if expected is ANY:
        write_readonly(p, g["text"])
    else:
        switch_to_generated(p, None if expected is None else expected.encode("utf-8"), g["text"], kept)
    return True


def render_memory(rec, old_state=None):
    s = rec["data"]
    if s.get("role") == "index" or (s.get("status") not in LIVE and not own_folder(s["project"])):
        return
    p = memory_target(s["project"], s["file"])
    old = memory_text(old_state) if old_state and old_state.get("status") in LIVE else None
    if s.get("status") not in LIVE:
        if p.exists():
            guard_overwrite(p, old, None, True)
            p.unlink()
        return
    new = memory_text(s)
    guard_overwrite(p, old, new, True)
    if read_text(p) != new or os.stat(str(p)).st_mode & 0o222:
        write_readonly(p, new)
    else:
        keep_private(p, new)


def render_task(rec, old_body=None):
    p, body = task_path(rec), rec["data"]["body"]
    guard_overwrite(p, old_body, body, False)
    if read_text(p) != body or os.stat(str(p)).st_mode & 0o222:
        write_readonly(p, body)
    else:
        keep_private(p, body)


def task_path(rec):
    s = rec["data"] if "data" in rec else rec
    return pathlib.Path(s["path"]) if s.get("path") else record_path("task", rec["record_id"])


QUEUE_TASKS = tuple(t for t in os.environ.get("RECORDS_QUEUE_TASKS", "").split(",") if t)
QUEUE_ITEM_RE = re.compile(os.environ.get("RECORDS_QUEUE_ITEM_RE") or r"^\s*-?\s*(\S+)\. \[")


def check_queue_ids(rid, body):
    """Refuses a configured queue task whose body has two lines that start with the same item id."""
    if rid not in QUEUE_TASKS:
        return
    seen, dup = set(), []
    for line in body.splitlines():
        m = QUEUE_ITEM_RE.match(line)
        if m:
            if m.group(1) in seen and m.group(1) not in dup:
                dup.append(m.group(1))
            seen.add(m.group(1))
    if dup:
        raise SystemExit("refused: duplicate queue line ids %s; renumber them" % ", ".join(dup))


def task_warnings(body):
    out = []
    if FILL_MARK in body:
        out.append("body still has %d %s…>> placeholders; local-agents-run.py run refuses it" % (body.count(FILL_MARK), FILL_MARK))
    if "「" in body or "」" in body:
        out.append("body quotes text in 「」; cite record ids instead; local-agents-run.py run refuses it")
    return out


def task_title(body):
    m = re.search(r"^#\s+(.*)$", body, re.M)
    return m.group(1).strip() if m else ""


def read_body(arg):
    """Read long text from a file path, or from stdin when the path is -; empty text is refused."""
    text = sys.stdin.buffer.read().decode("utf-8") if arg == "-" else pathlib.Path(arg).read_bytes().decode("utf-8")
    if not text.strip():
        raise SystemExit("refused: empty text from %s" % ("stdin" if arg == "-" else arg))
    return text


def memory_records(con, slug):
    return {json.loads(r["data"])["file"]: dict(r, data=json.loads(r["data"]))
            for r in con.execute("SELECT * FROM records WHERE kind='memory' AND project=?", (slug,))}


def mem_get(con, slug, name):
    rec = get_record(con, mem_rid(slug, name))
    if rec is None:
        raise SystemExit("no memory record %s in %s; next: records.py memory-add or memory-adopt" % (name, slug))
    return rec


def publish_indexes(con, slugs, expected):
    """Publish each slug's MEMORY.md against its expected text; edits kept aside are reported together after all slugs."""
    kept = []
    for slug in slugs:
        try:
            write_memory_index(con, slug, expected=expected[slug])
        except FileGuard as e:
            kept.append(str(e))
    if kept:
        raise SystemExit("stored the changes but %s; next: compare the kept file with MEMORY.md and apply its changes "
                         "with records.py memory-index" % "; ".join(kept))


def mem_write(con, items, actor, reason, seen=None):
    """Refuse stale or hand-edited targets, write the changes, then re-render the notes and MEMORY.md."""
    olds, seen, slugs, expected = {}, dict(seen or {}), [], {}
    for _, rid, _, _ in items:
        if rid in olds:
            continue
        rec = get_record(con, rid)
        olds[rid] = rec["data"] if rec else None
        seen.setdefault(rid, rec["last_change_id"] if rec else None)
        slug, name = rid[4:].split("/", 1)
        if slug not in slugs:
            expected[slug] = check_index_file(con, slug)
            slugs.append(slug)
        try:
            p = memory_target(slug, name)
        except FileGuard as e:
            raise SystemExit("refused: %s" % e)
        cur = read_text(p)
        if name == "MEMORY.md":
            ok = cur is None or (unmark(cur) is not None and not os.stat(str(p)).st_mode & 0o222)
        else:
            ok = cur == (memory_text(olds[rid]) if olds[rid] and olds[rid].get("status") in LIVE else None)
        if not ok:
            raise SystemExit("refused: %s differs from the store (edited by hand?); next: records.py memory-adopt %s --slug %s"
                             % (p, p.name, p.parent.parent.name))
    def precheck():
        for rid, lid in seen.items():
            row = con.execute("SELECT last_change_id FROM records WHERE record_id=?", (rid,)).fetchone()
            if (row[0] if row else None) != lid:
                raise SystemExit("refused: %s changed while this command ran; next: run it again" % rid)

    write_changes(con, items, actor, reason, precheck=precheck)
    for rid, old in olds.items():
        render_memory(get_record(con, rid), old)
    publish_indexes(con, slugs, expected)


def index_with_statuses(con, slug, lines):
    """Return status updates that keep note records active exactly when the index links them."""
    linked = set(index_links(lines))
    ups = []
    for name, r in memory_records(con, slug).items():
        st = r["data"].get("status")
        if r["data"].get("role") != "note" or st not in LIVE:
            continue
        want = "active" if name in linked else "unlisted"
        if st != want:
            ups.append(("memory", r["record_id"], "update", {"status": want}))
    return ups


# ---------------------------------------------------------------- check

TOKEN_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def delta_windows(new, ops):
    """Slices of new around every insert or skip of a diff, widened to whole token runs, where a new credential must lie."""
    out, i = [], 0
    for op in ops:
        a, b = i, i + (len(op) if isinstance(op, str) else 0)
        if isinstance(op, int) and op > 0:
            i += op
            continue
        i = b
        while a > 0 and new[a - 1] in TOKEN_CHARS:
            a -= 1
        while b < len(new) and new[b] in TOKEN_CHARS:
            b += 1
        out.append(new[max(a - 1, 0):b])
    return out


def check(con):
    """Return a list of integrity problems; an empty list means the store and files agree."""
    leaks = []

    def screen(ch, payload):
        raw = json.loads(ch["payload"])
        deltas = raw.pop(DELTA_KEY, None) if ch["op"] == "update" else None
        windows = [w for k, enc in (deltas or {}).items() for w in delta_windows(payload[k], enc["ops"])]
        if secret_in([ch["record_id"], ch["actor"], ch["reason"] or "", raw]) or SECRET_RE.search("\n".join(windows)):
            leaks.append("credential in change history: change %d" % ch["id"])

    try:
        derived = derive_all(con, screen)
    except ValueError as e:
        return ["history does not replay: %s" % e]
    problems = []
    cols = "record_id, kind, project, status, decision, date, data, created_at, updated_at, last_change_id"

    def parsed(row):
        return [json.loads(row[c]) if c == "data" else row[c] for c in row.keys()]

    stored = {r["record_id"]: r for r in con.execute("SELECT %s FROM records" % cols)}
    ref = sqlite3.connect(":memory:", isolation_level=None)
    ref.row_factory = sqlite3.Row
    ensure_schema(ref)
    for rid, d in derived.items():
        r = stored.get(rid)
        if r is None:
            problems.append("records row missing for %s" % rid)
            continue
        upsert_record(ref, rid, d)
        want = ref.execute("SELECT %s FROM records WHERE record_id=?" % cols, (rid,)).fetchone()
        if parsed(r) != parsed(want):
            problems.append("records row for %s does not match replay of changes" % rid)
    ref.close()
    for rid in stored:
        if rid not in derived:
            problems.append("records row %s has no changes" % rid)
    for rid, r in stored.items():
        if secret_in(json.loads(r["data"])):
            problems.append("record %s looks like it contains a secret" % rid)
    problems += leaks
    expected_files, bad_dirs = set(), set()
    for k in TABLE_KINDS + ("task",):
        try:
            kind_dir(k)
        except FileGuard as e:
            bad_dirs.add(k)
            problems.append("unsafe output directory: %s" % e)
    for rid, r in stored.items():
        if r["kind"] == "memory":
            problems += check_memory_record(con, get_record(con, rid))
            continue
        bad = id_problem(r["kind"], rid)
        if bad:
            problems.append("unsafe record id %s: %s" % (rid, bad))
            continue
        if r["kind"] in bad_dirs:
            continue
        if r["kind"] == "task":
            rec = get_record(con, rid)
            expected_files.add(task_path(rec))
            problems += check_plain(task_path(rec), rec["data"]["body"])
            continue
        rec = get_record(con, rid)
        hist = history_rows(con, rid)
        p = record_path(r["kind"], rid)
        expected_files.add(p)
        problems += check_file(p, rid, lambda gen, rec=rec, hist=hist: render_record(rec, hist, gen))
    problems += check_memory_indexes(con)
    for k in TABLE_KINDS + ("task",):
        if k in bad_dirs:
            continue
        rows = con.execute("SELECT * FROM records WHERE kind=? ORDER BY date DESC, record_id", (k,)).fetchall()
        p = HOME / k / "index.md"
        expected_files.add(p)
        if rows or p.exists():
            problems += check_file(p, "index:%s" % k, lambda gen, k=k, rows=rows: render_index(k, rows, gen))
        if (HOME / k).is_dir():
            for f in (HOME / k).glob("*.md"):
                if f not in expected_files:
                    problems.append("stray file %s" % f)
    return problems


def mode_problems(path):
    """Report a generated file that is writable or readable by group or other."""
    mode = os.stat(str(path)).st_mode
    out = ["file is writable: %s" % path] if mode & 0o222 else []
    if mode & 0o077:
        out.append("generated file readable by others: %s; next: records.py render" % path)
    return out


def check_plain(path, text):
    """Compare a memory or task file with the store's text and require it to be read-only."""
    cur = read_text(path)
    if cur is None:
        return ["file missing: %s" % path]
    out = []
    if cur != text:
        out.append("edited by hand (differs from the store): %s" % path)
    out += mode_problems(path)
    return out


def check_memory_record(con, rec):
    s = rec["data"]
    p = memory_path(s["project"], s["file"])
    if not own_folder(s["project"]):
        return []
    if s.get("role") == "index" and s.get("status") in LIVE:
        g = generate_memory_index(con, s["project"])
        return check_plain(p, g["text"])
    if s.get("status") in LIVE:
        return check_plain(p, memory_text(s))
    return ["file exists for %s record: %s" % (s.get("status"), p)] if p.exists() else []


def memory_projects(con):
    return [r[0] for r in con.execute("SELECT DISTINCT project FROM records WHERE kind='memory' ORDER BY project")]


def label_opening_cut(gap):
    """Return gap up to the last `[` not escaped by a backslash, which opens the next link's label."""
    opens = list(re.finditer(r"(?<!\\)(?:\\\\)*\[", gap))
    return gap[:opens[-1].end() - 1] if opens else gap


def raw_hook_text(raw):
    """Return True when a raw index line has text after its last link or between links other than `·`."""
    m = list(RAW_LINK_RE.finditer(raw))
    gaps = [label_opening_cut(raw[a.end():b.start()]) for a, b in zip(m, m[1:])]
    return bool(m) and (bool(raw[m[-1].end():].strip()) or any(g.strip(" \t·") for g in gaps))


def check_memory_indexes(con):
    """Report index links to absent records and active records that no index line links."""
    out = []
    for slug in memory_projects(con):
        recs = memory_records(con, slug)
        idx = recs.get("MEMORY.md")
        links = set(index_links(idx["data"]["lines"])) if idx else set()
        for name in sorted(links):
            r = recs.get(name)
            if r is None or r["data"].get("status") not in LIVE:
                out.append("index link to missing record: %s/MEMORY.md -> %s" % (slug, name))
        for name, r in sorted(recs.items()):
            if r["data"].get("role") == "note" and r["data"].get("status") == "active" and name not in links:
                out.append("record missing from index: %s/%s" % (slug, name))
            if name in links and r["data"].get("status") in LIVE and not (r["data"].get("description") or "").strip():
                out.append("indexed memory has no description, so MEMORY.md shows no hook: %s/%s; "
                           "next: records.py memory-update %s --description" % (slug, name, name))
        for name, r in sorted(recs.items()):
            if r["data"].get("role") == "note" and r["data"].get("status") in LIVE and BLOCK_INDICATOR_RE.match(r["data"].get("description") or ""):
                out.append("memory description is only a YAML block indicator: %s/%s; next: records.py memory-update %s --description"
                           % (slug, name, name))
        for name, r in sorted(recs.items()):
            d = r["data"]
            if (d.get("role") == "note" and d.get("status") in LIVE and not BLOCK_INDICATOR_RE.match(d.get("description") or "")
                    and (d.get("description") or "") != fm_get(d.get("frontmatter") or "", "description")):
                out.append("memory description differs from its frontmatter: %s/%s; next: records.py memory-update %s "
                           "--description <the frontmatter text>" % (slug, name, name))
        for i, e in enumerate(idx["data"]["lines"] if idx and idx["data"].get("status") in LIVE else [], 1):
            if "raw" in e and raw_hook_text(e["raw"]):
                out.append("raw link line with hook text on %s/MEMORY.md line %d cannot be normalized; "
                           "next: records.py memory-index --set %d --text '- [label](file.md)' --slug=%s" % (slug, i, i, slug))
            if "segs" in e and (len(e["segs"]) > 1 or any(g["after"] for g in e["segs"])):
                out.append("stored hook text or several links on %s/MEMORY.md line %d; MEMORY.md shows each memory's "
                           "description instead; next: records.py memory-index --normalize --slug=%s" % (slug, i, slug))
    return out


def memory_notes(con):
    """List untracked files in managed memory directories and unlisted record counts; these never fail check."""
    notes = []
    for slug in memory_projects(con):
        recs = memory_records(con, slug)
        d = MEMORY_ROOT / slug / "memory"
        unlisted = sum(1 for r in recs.values() if r["data"].get("status") == "unlisted")
        if unlisted:
            notes.append("%s: %d unlisted records (kept, not linked from MEMORY.md)" % (slug, unlisted))
        if not d.is_dir() or not own_folder(slug):
            continue
        for f in sorted(os.listdir(str(d))):
            if f.startswith("."):
                continue
            if f.endswith(".md") and f not in recs:
                notes.append("untracked file (not in the store; records.py memory-adopt %s --slug %s): %s" % (f, slug, d / f))
            elif not f.endswith(".md"):
                notes.append("ignored non-.md file: %s" % (d / f))
    return notes


def check_file(path, rid, render):
    """Compare one generated file with a fresh rendering at the file's own generation stamp."""
    if not path.exists():
        return ["file missing: %s" % path]
    out = []
    text = path.read_text(encoding="utf-8")
    m = HEADER_RE.match(text.split("\n", 1)[0])
    if not m or m.group(1) != rid:
        out.append("bad header: %s" % path)
    if text != render(m.group(2) if m else "x"):
        out.append("content differs from database: %s" % path)
    out += mode_problems(path)
    return out


def parse_table_rows(lines):
    """Yield (header_cells, row_cells) for every Markdown table in lines."""
    i = 0
    while i < len(lines):
        if lines[i].startswith("|") and i + 1 < len(lines) and re.match(r"^\|\s*:?-{2,}", lines[i + 1]):
            header = split_row(lines[i])
            i += 2
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append(split_row(lines[i]))
                i += 1
            yield header, rows
        else:
            i += 1


def split_row(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def import_acceptance(ledger=LEDGER_MD, reconcile=RECONCILE_MD):
    """Build (adds, updates) from the v0.9.7 findings ledger and its v0.9.8 reconcile."""
    adds, updates = [], []
    text = ledger.read_text(encoding="utf-8")
    section = text.split("## (b)", 1)[1].split("## (c)", 1)[0].splitlines()
    for header, rows in parse_table_rows(section):
        for cells in rows:
            if not cells or not re.match(r"^(L|RS|I)\d+$", cells[0]):
                continue
            rid = "acc-" + cells[0]
            base = {"project": "project-a", "candidate": "v1.0.0", "environment": "staging",
                    "date": "2026-10-27", "evidence": str(ledger), "ledger_id": cells[0]}
            if len(cells) >= 6:
                base.update({"scenario": cells[1], "sources": cells[2], "pr": cells[3], "result": cells[4],
                             "status": cells[4], "note": cells[5]})
            else:
                base.update({"scenario": cells[1], "sources": cells[2] if len(cells) > 2 else "",
                             "result": "INFO", "status": "INFO"})
            adds.append((rid, base))
    if reconcile and reconcile.exists():
        rtext = reconcile.read_text(encoding="utf-8").split("## Table", 1)[1].splitlines()
        for header, rows in parse_table_rows(rtext):
            for cells in rows:
                if len(cells) < 5 or not re.match(r"^(L|RS|I)\d+$", cells[0]):
                    continue
                updates.append(("acc-" + cells[0], {"title": cells[1], "status": cells[2], "result": cells[2],
                                                    "evidence": cells[3] + " (" + str(reconcile) + ")",
                                                    "flag": cells[4], "candidate": "v1.0.1",
                                                    "date": "2026-10-30"}))
    return adds, updates


FM_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)
QUOTE_RE = re.compile(r"「([^」]{1,400})」")
URL_RE = re.compile(r"https://github\.com/[\w./-]+(?:#issuecomment-\d+)?")
REF_RE = re.compile(r"#(\d{2,5}) comment (\d{9,})")


def infer_project(name, desc):
    hay = (name + " " + desc).lower()
    for key, proj in (("projb", "project-b"), ("projc", "project-c")):
        if re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % key, hay):
            return proj
    return "project-a"


def import_rulings(mem_dir=MEMORY_DIR):
    """Build one ruling record per owner-* memory note; the note itself is never modified."""
    adds = []
    for path in sorted(mem_dir.glob("owner-*.md")):
        text = path.read_text(encoding="utf-8").replace(MEM_SUFFIX, "", 1)
        fm = FM_RE.match(text)
        desc, modified = "", ""
        if fm:
            m = re.search(r'^description:\s*"?(.*?)"?\s*$', fm.group(1), re.M)
            desc = m.group(1) if m else ""
            mm = re.search(r"modified:\s*(\S+)", fm.group(1))
            modified = mm.group(1) if mm else ""
        body = text[fm.end():] if fm else text
        name = path.stem
        md = re.search(r"(20\d\d-\d\d-\d\d)", name) or re.search(r"(20\d\d-\d\d-\d\d)", body)
        date = md.group(1) if md else modified[:10]
        quotes = [q for q in QUOTE_RE.findall(desc)]
        owner_lines = [l for l in body.splitlines() if re.search(r"Owner|verbatim|原话|业主", l)]
        for l in owner_lines:
            quotes += [q for q in QUOTE_RE.findall(l) if q not in quotes]
        all_q = [q for q in QUOTE_RE.findall(body) if q not in quotes]
        project = infer_project(name, desc)
        links = [u.rstrip(".;,") for u in URL_RE.findall(body)]
        refs = ["#%s comment %s" % r for r in REF_RE.findall(body)]
        if project == "project-a":
            links += ["https://github.com/%s/issues/%s#issuecomment-%s" % ((COPY_ISSUE[0],) + r) for r in REF_RE.findall(body)]
        links = list(dict.fromkeys(links))
        adds.append(("rul-" + name[len("owner-"):] if name.startswith("owner-") else "rul-" + name, {
            "project": project, "title": name, "summary": desc, "date": date, "status": "current",
            "quote": " / ".join(quotes[:3]), "quotes": (quotes + all_q)[:20],
            "comment_url": links[0] if links else "", "comment_links": links, "comment_refs": refs,
            "related": re.findall(r"\[\[([^\]]+)\]\]", body), "source": str(path),
        }))
    return adds


COPY_COL = [
    ("修改后（中文）", "after_zh"), ("修改后（英文）", "after_en"), ("修改后", "after"), ("改后", "after"),
    ("Applied", "after"), ("After", "after"), ("修改前", "before"), ("改前", "before"), ("main text", "before"),
    ("Before", "before"), ("位置", "screen"), ("Screen", "screen"), ("Key", "screen"), ("编码", "key"),
    ("触发条件", "trigger"), ("理由", "reason"), ("Reason", "reason"), ("状态", "status"),
    ("Activation", "activation"), ("中文", "after_zh"), ("English", "after_en"), ("text", "before_branch"),
]


def map_header(cell):
    for key, field in COPY_COL:
        if key.lower() in cell.lower():
            return field
    return None


def fetch_issue_comments(repo, number):
    out = subprocess.run(["gh", "issue", "view", str(number), "-R", repo, "--json", "comments", "--jq", ".comments"],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def import_copy(comments):
    """Build copy records from the copy issue comments: one per recognisable table row, else one per comment."""
    adds, skipped = [], []
    for c in comments:
        body = re.sub(r"\n+🤖 Generated with.*$", "", c["body"].strip(), flags=re.S)
        lines = body.splitlines()
        first = lines[0].strip("* #") if lines else ""
        is_copy = re.search(r"文案记录|copy record", first, re.I) or re.search(r"修改前|修改后|改前|Before", body)
        cid = c["url"].rsplit("-", 1)[-1]
        if not is_copy:
            skipped.append(cid)
            continue
        src = re.search(r"/issues/(\d+)", c["url"])
        src = src.group(1) if src else str(COPY_ISSUE[1])
        pr = next((m for t in (first, body) for m in re.finditer(r"#(\d+)", t)
                   if 3 <= len(m.group(1)) <= 5 and m.group(1) != src), None)
        head = re.search(r"(?:head|提交|main)\s+([0-9a-f]{7,40})", body)
        act = re.search(r"生效范围[:：]\s*(.+)", body)
        common = {"project": "project-a", "comment_url": c["url"], "date": c["createdAt"][:10],
                  "pr": "#" + pr.group(1) if pr else "", "commit": head.group(1) if head else "",
                  "activation": act.group(1).strip() if act else "", "status": "recorded", "context": first}
        n = 0
        for header, rows in parse_table_rows(lines):
            fields = [map_header(h) for h in header]
            if not any(f in ("before", "after", "after_zh", "after_en") for f in fields):
                continue
            if header[0] == "" and all(r and r[0] in ("zh", "en") for r in rows):
                rec = dict(common)
                for r in rows:
                    for f, v in zip(fields[1:], r[1:]):
                        if f:
                            rec["%s_%s" % (f, r[0])] = v
                n += 1
                adds.append(("copy-%s-r%d" % (cid, n), rec))
                continue
            for r in rows:
                rec = dict(common)
                for f, v in zip(fields, r):
                    if f and v:
                        rec[f] = v if not rec.get(f) or f == "status" else rec[f] + " / " + v
                if "screen" not in rec and "key" in rec:
                    rec["screen"] = rec["key"]
                n += 1
                adds.append(("copy-%s-r%d" % (cid, n), rec))
        if n == 0:
            rec = dict(common)
            rec["screen"] = first
            rec["notes"] = body
            adds.append(("copy-%s" % cid, rec))
    return adds, skipped


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def import_deferred(path):
    """Parse the survey JSON (five groups by position) into (record_id, payload) pairs with stable ids."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if len(data) != len(DEFERRED_GROUPS):
        raise SystemExit("survey must hold %d groups, found %d" % (len(DEFERRED_GROUPS), len(data)))
    out, seen = [], set()
    for group, obj in zip(DEFERRED_GROUPS, data):
        for it in obj["v"]["items"]:
            if it.get("status") is None:
                raise SystemExit("unknown status %r for %s" % (it.get("status"), it.get("id")))
            rid = "dfr-%s-%s" % (group, slug(it["id"]))
            if rid in seen:
                raise SystemExit("duplicate record id %s" % rid)
            seen.add(rid)
            p = {k: v for k, v in it.items() if k != "id" and v is not None}
            p.update(item=it["id"], group=group, surveyed_at=DEFERRED_SURVEYED_AT, date=DEFERRED_SURVEYED_AT,
                     project="project-a")
            try:
                p, _ = canonical_fields("deferred", "add", p)
            except SystemExit as e:
                raise SystemExit("%s (survey item %s)" % (e, it.get("id")))
            out.append((rid, p))
    return out, []


def run_import(con, source, args):
    updates = []
    skipped = []
    if source == "acceptance":
        adds, updates = import_acceptance(pathlib.Path(args.path) if args.path else LEDGER_MD,
                                          pathlib.Path(args.reconcile) if args.reconcile else RECONCILE_MD)
    elif source == "rulings":
        adds = import_rulings(pathlib.Path(args.path) if args.path else MEMORY_DIR)
    elif source == "copy":
        comments = json.loads(pathlib.Path(args.path).read_text(encoding="utf-8")) if args.path else fetch_issue_comments(*COPY_ISSUE)
        adds, skipped = import_copy(comments)
    elif source == "deferred-survey":
        if not args.path:
            raise SystemExit("deferred-survey needs --path")
        adds, _ = import_deferred(args.path)
        updates = adds
    else:
        raise SystemExit("unknown source %s" % source)
    kind = {"acceptance": "acceptance", "rulings": "ruling", "copy": "copy", "deferred-survey": "deferred"}[source]
    existing = {r["record_id"]: json.loads(r["data"]) for r in con.execute("SELECT record_id, data FROM records WHERE kind=?", (kind,))}
    new_adds = [(rid, p) for rid, p in adds if rid not in existing]
    new_updates = []
    for rid, p in updates:
        cur = existing.get(rid) or dict(next((pp for r, pp in adds if r == rid), {}))
        if rid in existing or any(r == rid for r, _ in adds):
            if any(cur.get(k) != v for k, v in p.items()):
                new_updates.append((rid, p))
    report = {"source": source, "kind": kind, "parsed": len(adds), "new_adds": len(new_adds),
              "updates": len(new_updates), "already_present": len(adds) - len(new_adds), "skipped": skipped,
              "sample": [dict(record_id=rid, **{k: (str(v)[:120]) for k, v in p.items()}) for rid, p in new_adds[:2]]}
    if args.dry_run:
        return report
    actor = args.actor or default_actor()
    for _, p in new_adds + new_updates:
        check_secrets(p)
    touched = []
    for rid, p in new_adds:
        write_change(con, kind, rid, "add", p, actor, args.reason or "import:%s" % source)
        touched.append(rid)
    for rid, p in new_updates:
        write_change(con, kind, rid, "update", p, actor, args.reason or "import:%s-reconcile" % source)
        touched.append(rid)
    for rid in dict.fromkeys(touched):
        render_one(con, rid)
    render_kind_index(con, kind)
    report["written"] = len(new_adds) + len(new_updates)
    return report


# ---------------------------------------------------------------- CLI

def parse_sets(items, raw_json):
    payload = json.loads(raw_json) if raw_json else {}
    for it in items or []:
        if "=" not in it:
            raise SystemExit("--set needs key=value: %s" % it)
        k, v = it.split("=", 1)
        payload[k] = None if v == "" else v
    return payload


def out_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=None if isinstance(obj, list) and len(obj) > 5 else 2))


def closure_pending_note(status):
    if status == "closure-pending":
        print("note: closure-pending is not closed. Close with status=done plus closed_file_line and closed_test, "
              "or status=superseded|obsolete plus closed_reason.", file=sys.stderr)


def cmd_add(con, a):
    refuse_generic(a.kind)
    payload = parse_sets(a.set, a.json)
    payload = {k: v for k, v in payload.items() if v is not None}
    rid = a.id or auto_id(a.kind)
    if not rid.startswith(PREFIX[a.kind] + "-"):
        raise SystemExit("id for %s must start with %s-" % (a.kind, PREFIX[a.kind]))
    canon, notes = canonical_fields(a.kind, "add", payload)
    cid = write_change(con, a.kind, rid, "add", payload, a.actor or default_actor(), a.reason)
    render_after_write(con, rid)
    out = {"record_id": rid, "change_id": cid, "file": str(record_path(a.kind, rid))}
    if notes:
        out["canonicalised"] = notes
    out_json(out)
    if a.kind == "deferred":
        closure_pending_note(canon.get("status"))


def cmd_update(con, a):
    rec = get_record(con, a.id)
    if rec is None:
        raise SystemExit("no record %s" % a.id)
    refuse_generic(rec["kind"])
    payload = parse_sets(a.set, a.json)
    if not payload:
        raise SystemExit("nothing to update")
    _, notes = canonical_fields(rec["kind"], "update", payload)
    cid = write_change(con, rec["kind"], a.id, "update", payload, a.actor or default_actor(), a.reason)
    render_after_write(con, a.id)
    out = {"record_id": a.id, "change_id": cid}
    if notes:
        out["canonicalised"] = notes
    out_json(out)
    if rec["kind"] == "deferred":
        closure_pending_note(get_record(con, a.id)["status"])


def cmd_decide(con, a):
    rec = get_record(con, a.id)
    if rec is None:
        raise SystemExit("no record %s" % a.id)
    refuse_generic(rec["kind"])
    cid = write_change(con, rec["kind"], a.id, "decide", {"decision": a.decision, "comment": a.comment or ""},
                       a.actor or default_actor(), a.reason or "owner decision via chat")
    render_after_write(con, a.id)
    out_json({"record_id": a.id, "change_id": cid, "decision": a.decision, "file": str(record_path(rec["kind"], a.id))})


def cmd_get(con, a):
    if a.at is not None:
        last = None
        for ch, _, state in record_versions(con, a.id, a.at):
            last = (ch, state)
        if last is None:
            raise SystemExit("no change of %s at or before %d" % (a.id, a.at))
        out_json({"record_id": a.id, "kind": last[0]["kind"], "change_id": last[0]["id"], "at": last[0]["at"], "data": last[1]})
        return
    rec = get_record(con, a.id)
    if rec is None:
        raise SystemExit("no record %s" % a.id)
    out_json(rec)


def cmd_query(con, a):
    if a.kind == "deferred" and a.status:
        f = a.status.strip().lower()
        if f in DEFERRED_STATUSES or f in DEFERRED_STATUS_ALIASES:
            new = DEFERRED_STATUS_ALIASES.get(f, f)
            if new != a.status:
                print("note: status %r is an alias of %r" % (a.status, new), file=sys.stderr)
            a.status = new
        else:
            raise SystemExit("refused: status %r is not a deferred status; allowed: %s." % (a.status, DEFERRED_ALLOWED))
    sql, params = "SELECT * FROM records WHERE 1=1", []
    for col in ("kind", "project", "status", "decision"):
        v = getattr(a, col)
        if v:
            sql += " AND %s = ?" % col
            params.append(v)
    if a.since:
        sql += " AND date >= ?"
        params.append(a.since)
    if a.until:
        sql += " AND date <= ?"
        params.append(a.until)
    if a.text:
        sql += " AND (data LIKE ? OR record_id LIKE ?)"
        params += ["%" + a.text + "%"] * 2
    sql += " ORDER BY date DESC, record_id LIMIT ?"
    params.append(a.limit)
    rows = con.execute(sql, params).fetchall()
    fields = a.fields.split(",") if a.fields else None
    if a.json_out:
        out = []
        for r in rows:
            d = json.loads(r["data"])
            out.append({"record_id": r["record_id"], "kind": r["kind"],
                        **({k: d.get(k) for k in fields} if fields else d)})
        out_json(out)
        return
    for r in rows:
        d = json.loads(r["data"])
        label_fields = fields or [LABEL_FIELD[r["kind"]]]
        lab = " | ".join(str(d.get(f, "")).replace("\n", " ")[:a.width] for f in label_fields)
        print("%s\t%s\t%s\t%s\t%s\t%s" % (r["record_id"], r["date"] or "", r["project"] or "", r["status"] or "",
                                          r["decision"], lab))
    print("-- %d row(s), limit %d" % (len(rows), a.limit), file=sys.stderr)


def cmd_history(con, a):
    rows = [dict(ch, payload=payload) for ch, payload, _ in record_versions(con, a.id)]
    if not rows:
        raise SystemExit("no changes for %s" % a.id)
    out_json(rows)


def cmd_render(con, a):
    if a.id:
        try:
            if render_one(con, a.id) is None:
                raise SystemExit("no record %s" % a.id)
        except FileGuard as e:
            raise SystemExit(str(e))
        render_kind_index(con, get_record(con, a.id)["kind"])
        n = 1
    else:
        n = render_all(con, a.kind)
    out_json({"rendered": n, "root": str(HOME)})


def deferred_set_notes(con):
    """Count deferred records whose status or priority lies outside the closed sets."""
    bad_s = bad_p = 0
    for r in con.execute("SELECT data FROM records WHERE kind='deferred'"):
        d = json.loads(r["data"])
        bad_s += d.get("status") not in DEFERRED_STATUSES
        bad_p += "priority" in d and d["priority"] not in PRIORITIES
    if not (bad_s or bad_p):
        return []
    return ["deferred: %d status and %d priority values outside the closed sets (records.py normalise --dry-run lists them)" % (bad_s, bad_p)]


def cmd_check(con, a):
    problems = check(con)
    counts = {r["kind"]: r["n"] for r in con.execute("SELECT kind, count(*) AS n FROM records GROUP BY kind")}
    out_json({"ok": not problems, "records": counts,
              "changes": con.execute("SELECT count(*) FROM changes").fetchone()[0], "problems": problems,
              "notes": memory_notes(con) + deferred_set_notes(con)})
    if problems:
        sys.exit(1)


def plan_status(old):
    """Return (new, error) for a stored deferred status; new is None when it stays."""
    if old is None or (isinstance(old, str) and not old.strip()):
        return "open", False
    if not isinstance(old, str):
        return None, True
    if old in DEFERRED_STATUSES:
        return None, False
    f = old.strip().lower()
    new = DEFERRED_STATUS_ALIASES.get(f) or DEFERRED_STATUS_MIGRATION.get(f)
    if new is None and f in DEFERRED_STATUSES and f not in DEFERRED_CLOSED:
        new = f
    return (new, False) if new else (None, True)


def plan_priority(old):
    """Return (new, note, error) for a stored deferred priority; changed is signalled by new != old."""
    if not isinstance(old, str):
        return old, False, True
    if old in PRIORITY_MIGRATION:
        return PRIORITY_MIGRATION[old], True, False
    if old in PRIORITIES:
        return old, False, False
    f = old.strip().lower()
    if not f or f in PRIORITY_ALIASES:
        return PRIORITY_ALIASES.get(f), False, False
    return old, False, True


def cmd_normalise(con, a):
    wanted = set(a.project or [])
    actor = a.actor or default_actor()
    base = a.reason or "normalise closed sets"
    if not a.dry_run:
        con.execute("BEGIN IMMEDIATE")
    try:
        rows = con.execute("SELECT record_id, project, data FROM records WHERE kind='deferred' ORDER BY record_id").fetchall()
        status_changes, priority_changes, changes, check_list, unmapped, after_s, after_p = {}, {}, [], [], [], {}, {}
        not_closed_p0_p1_unset, changed_ids = 0, []
        for r in rows:
            d = json.loads(r["data"])
            proj = r["project"] or None
            in_scope = not wanted or (proj or "none") in wanted
            payload, notes, new_s, new_p = {}, [], d.get("status"), d.get("priority")
            if in_scope:
                ns, err = plan_status(d.get("status"))
                if err:
                    unmapped.append({"record_id": r["record_id"], "field": "status", "value": d.get("status")})
                elif ns is not None:
                    payload["status"], new_s = ns, ns
                    label = "(missing)" if d.get("status") is None else repr(d.get("status"))
                    key = "%s -> %r" % (label, ns)
                    status_changes[key] = status_changes.get(key, 0) + 1
                    notes.append("status " + key)
                if "priority" in d:
                    np_, with_note, err = plan_priority(d["priority"])
                    if err:
                        unmapped.append({"record_id": r["record_id"], "field": "priority", "value": d["priority"]})
                    elif np_ != d["priority"]:
                        payload["priority"], new_p = np_, np_
                        if with_note:
                            payload["priority_note"] = d["priority"] if not d.get("priority_note") else "%s | %s" % (d["priority_note"], d["priority"])
                        key = "%r -> %s" % (d["priority"], "(unset)" if np_ is None else repr(np_))
                        priority_changes[key] = priority_changes.get(key, 0) + 1
                        notes.append("priority " + key)
            if in_scope and (d.get("status") in CHECK_LIST_STATUSES or d.get("status") == "closure-pending"):
                check_list.append({"record_id": r["record_id"], "project": proj, "status_was": d.get("status"), "status_now": new_s,
                                   **{k: d.get(k) for k in ("priority", "closed_file_line", "closed_test", "closed_reason",
                                                            "resolution", "closed_by", "pr", "remains")}})
            if payload:
                ch = {"record_id": r["record_id"], "project": proj,
                      "status": [d.get("status"), new_s] if "status" in payload else None,
                      "priority": [d.get("priority"), new_p] if "priority" in payload else None,
                      "priority_note": payload.get("priority_note"), "change_id": None}
                if not a.dry_run:
                    ch["change_id"] = insert_change(con, "deferred", r["record_id"], "update", payload, actor, "%s: %s" % (base, "; ".join(notes)))
                    changed_ids.append(r["record_id"])
                changes.append(ch)
            after_s[str(new_s)] = after_s.get(str(new_s), 0) + 1
            pk = "unset" if new_p is None else str(new_p)
            after_p[pk] = after_p.get(pk, 0) + 1
            if new_s not in DEFERRED_CLOSED and (new_p is None or new_p == "P1" or new_p == "P0"):
                not_closed_p0_p1_unset += 1
        if not a.dry_run:
            con.execute("COMMIT")
    except BaseException:
        if not a.dry_run:
            con.execute("ROLLBACK")
        raise
    for rid in changed_ids:
        render_one(con, rid)
    if changed_ids:
        render_kind_index(con, "deferred")
    out_json({"dry_run": a.dry_run, "records_seen": len(rows), "records_changed": len(changes),
              "status_changes": status_changes, "priority_changes": priority_changes, "changes": changes,
              "check_list": check_list, "unmapped": unmapped,
              "after": {"status": after_s, "priority": after_p, "not_closed_p0_p1_unset": not_closed_p0_p1_unset}})
    if unmapped:
        sys.exit(3)


def cmd_rebuild(con, a):
    rebuild(con)
    n = render_all(con)
    out_json({"rebuilt": con.execute("SELECT count(*) FROM records").fetchone()[0], "rendered": n})


def cmd_import(con, a):
    out_json(run_import(con, a.source, a))


def refuse_generic(kind):
    if kind in ("memory", "task"):
        raise SystemExit("refused: %s records change only through records.py %s-* commands" % (kind, "memory" if kind == "memory" else "task"))


def entry_for(lines, name):
    """Return the position of the index entry that links name, or None."""
    for i, e in enumerate(lines):
        if name in entry_files(e):
            return i
    return None


def with_priority(lines, name, priority):
    """Return index lines with the priority of the entry linking name set; refuse when no entry links it."""
    i = entry_for(lines, name)
    if i is None:
        raise SystemExit("refused: no MEMORY.md entry links %s; --priority applies to index entries" % name)
    out = list(lines)
    out[i] = dict(out[i], priority=priority)
    return out


def check_label(label):
    """Refuse an index link label that would not stay one valid link."""
    if re.search(r"[\[\]\r\n]|(?<!\\)(?:\\\\)*\\$", label):
        raise SystemExit("refused: a label cannot contain [, ], a line break, or end in a backslash: %r. Nothing was written." % label)


def check_summary(description):
    """Refuse a blank one-line summary, which MEMORY.md would show as no hook."""
    if not (description or "").strip():
        raise SystemExit("refused: the description (one-line summary shown in MEMORY.md) is blank. Nothing was written.")


def cmd_memory_add(con, a):
    slug = slug_of(a.slug)
    rid = mem_rid(slug, a.file)
    if a.file.casefold() == "memory.md":
        raise SystemExit("refused: MEMORY.md is the generated index; change it with records.py memory-index. Nothing was written.")
    source = check_source(a.source)
    idx = get_record(con, mem_rid(slug, "MEMORY.md"))
    label = a.label or a.name or a.file[:-3]
    if not a.no_index:
        if idx is None or idx["data"].get("status") not in LIVE:
            raise SystemExit("refused: %s has no live MEMORY.md index; next: records.py memory-add --no-index, "
                             "or import-memory. Nothing was written." % slug)
        check_summary(a.description)
        check_label(label)
    body = read_body(a.body_file)
    check_injection((("body", body), ("description", a.description), ("hook", a.hook)), source)
    body = ("" if body.startswith("\n") else "\n") + body + ("" if body.endswith("\n") else "\n")
    fm = "---\nname: %s\ndescription: %s\nmetadata:\n  type: %s\n  modified: %s\n---\n" % (
        a.name or a.file[:-3], json.dumps(a.description, ensure_ascii=False), a.type,
        datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    p = note_payload(slug, a.file, fm + body, "unlisted" if a.no_index else "active")
    p.update(source=source, last_confirmed=today())
    items = [("memory", rid, "add", p)]
    if not a.no_index:
        lines = list(idx["data"]["lines"])
        if a.hook:
            print(HOOK_IGNORED, file=sys.stderr)
        line = "- [%s](%s)" % (label, a.file)
        pos = (a.line - 1) if a.line else (len(lines) - 1 if lines and lines[-1] == {"raw": ""} else len(lines))
        entry = index_entry(line)
        if a.priority is not None:
            entry["priority"] = a.priority
        lines.insert(max(0, min(pos, len(lines))), entry)
        items.append(("memory", idx["record_id"], "update", {"lines": lines}))
    mem_write(con, items, a.actor or default_actor(), a.reason,
              {idx["record_id"]: idx["last_change_id"]} if idx and not a.no_index else {})
    out_json({"record_id": rid, "file": str(memory_path(slug, a.file)), "indexed": not a.no_index})


def cmd_memory_update(con, a):
    slug = slug_of(a.slug)
    rec = mem_get(con, slug, a.file)
    s = rec["data"]
    if s.get("role") != "note":
        raise SystemExit("refused: edit MEMORY.md with records.py memory-index")
    source = check_source(a.source) if a.source is not None else s.get("source")
    if a.body_file and a.description is None and not a.keep_description:
        raise SystemExit("refused: a new body needs --description with its one-line summary (MEMORY.md shows it), "
                         "or --keep-description when the current one still holds: %s. Nothing was written."
                         % json.dumps(s.get("description") or "", ensure_ascii=False))
    if a.description is not None or a.body_file:
        check_summary(a.description if a.description is not None else s.get("description"))
    if a.label is not None:
        check_label(a.label)
    fm, body = s["frontmatter"], s["body"]
    for key, val in (("name", a.name), ("description", a.description), ("type", a.type)):
        if val is not None:
            fm = fm_set(fm, key, val)
    if a.body_file:
        body = read_body(a.body_file)
        check_injection((("body", body),), source)
        body = ("" if body.startswith("\n") else "\n") + body + ("" if body.endswith("\n") else "\n")
    if a.description is not None:
        check_injection((("description", a.description),), source)
    items, seen = [], {rec["record_id"]: rec["last_change_id"]}
    if (fm, body) != (s["frontmatter"], s["body"]):
        if re.search(r"^[ \t]+modified:", fm, re.M):
            fm = re.sub(r"^([ \t]+)modified:.*$", lambda m: m.group(1) + "modified: " +
                        datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"), fm, count=1, flags=re.M)
        p = note_payload(slug, a.file, fm + body, s["status"])
        p = {k: v for k, v in p.items() if k in ("frontmatter", "body", "name", "description", "type", "date")}
        p["last_confirmed"] = today()
        items.append(("memory", rec["record_id"], "update", p))
    if a.source is not None and source != s.get("source"):
        if items:
            items[0][3]["source"] = source
        else:
            items.append(("memory", rec["record_id"], "update", {"source": source}))
    idx = get_record(con, mem_rid(slug, "MEMORY.md")) or {"data": {"lines": []}}
    lines = idx["data"]["lines"]
    if a.priority is not None:
        lines = with_priority(lines, a.file, a.priority)
    if a.label is not None:
        if entry_for(lines, a.file) is None:
            raise SystemExit("refused: no MEMORY.md entry links %s; --label applies to index entries" % a.file)
        lines = [dict(e, segs=[dict(g, label=a.label) if g["file"] == a.file else g for g in e["segs"]]) if "segs" in e else e
                 for e in lines]
    if lines != idx["data"]["lines"]:
        items.append(("memory", idx["record_id"], "update", {"lines": lines}))
        seen[idx["record_id"]] = idx["last_change_id"]
    if not items:
        raise SystemExit("nothing to update")
    labels = [g["label"] for e in lines if "segs" in e for g in e["segs"] if g["file"] == a.file]
    if labels and a.label is None and (a.description is not None or a.body_file):
        print("note: the MEMORY.md label of %s is %s; change it with --label if it no longer fits"
              % (a.file, json.dumps(labels[0], ensure_ascii=False)), file=sys.stderr)
    mem_write(con, items, a.actor or default_actor(), a.reason, seen)
    out_json({"record_id": rec["record_id"], "file": str(memory_path(slug, a.file))})


def cmd_memory_confirm(con, a):
    """Re-confirm a memory as still true without changing its content."""
    slug = slug_of(a.slug)
    rec = mem_get(con, slug, a.file)
    if rec["data"].get("role") != "note" or rec["data"].get("status") not in LIVE:
        raise SystemExit("refused: %s is not a live memory note" % a.file)
    if rec["data"].get("last_confirmed") == today():
        out_json({"record_id": rec["record_id"], "last_confirmed": today(), "unchanged": True})
        return
    mem_write(con, [("memory", rec["record_id"], "update", {"last_confirmed": today()})],
              a.actor or default_actor(), a.reason or "memory-confirm", {rec["record_id"]: rec["last_change_id"]})
    out_json({"record_id": rec["record_id"], "last_confirmed": today()})


def stale_notes(con, slug, days):
    """Return active notes whose last_confirmed is missing or older than days, oldest first."""
    cutoff = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=days)).isoformat()
    out = [{"file": f, "last_confirmed": r["data"].get("last_confirmed") or ""}
           for f, r in memory_records(con, slug).items()
           if r["data"].get("role") == "note" and r["data"].get("status") == "active"
           and (r["data"].get("last_confirmed") or "") < cutoff]
    return sorted(out, key=lambda x: (x["last_confirmed"], x["file"])), cutoff


def cmd_memory_stale(con, a):
    slug = slug_of(a.slug)
    rows, cutoff = stale_notes(con, slug, a.days)
    out_json({"slug": slug, "days": a.days, "cutoff": cutoff, "count": len(rows), "entries": rows})


def drop_links(lines, name):
    """Remove every segment linking name; refuse when a raw line links it."""
    out = []
    for i, e in enumerate(lines, 1):
        if "raw" in e:
            if name in RAW_LINK_RE.findall(e["raw"]):
                raise SystemExit("refused: index line %d links %s but is not structured; next: records.py memory-index --set %d" % (i, name, i))
            out.append(e)
            continue
        segs = [g for g in e["segs"] if g["file"] != name]
        if segs:
            out.append(dict(e, segs=segs))
    return out


def retire_index(con, a, slug, rec):
    """Mark a slug's MEMORY.md deleted so nothing renders for the slug; refused while it has live notes."""
    live = sorted(f for f, r in memory_records(con, slug).items() if r["data"].get("role") == "note" and r["data"].get("status") in LIVE)
    if live:
        raise SystemExit("refused: %s still has live memories: %s; delete or move them first" % (slug, ", ".join(live)))
    if rec["data"].get("status") not in LIVE:
        raise SystemExit("refused: MEMORY.md of %s is already %s" % (slug, rec["data"].get("status")))
    mem_write(con, [("memory", rec["record_id"], "update", {"status": "deleted"})], a.actor or default_actor(),
              a.reason, {rec["record_id"]: rec["last_change_id"]})
    out_json({"record_id": rec["record_id"], "status": "deleted", "file_removed": not memory_path(slug, "MEMORY.md").exists()})


def cmd_memory_delete(con, a):
    slug = slug_of(a.slug)
    rec = mem_get(con, slug, a.file)
    if rec["data"].get("role") == "index":
        return retire_index(con, a, slug, rec)
    if rec["data"].get("status") not in LIVE:
        raise SystemExit("refused: %s is already %s" % (a.file, rec["data"].get("status")))
    idx = get_record(con, mem_rid(slug, "MEMORY.md"))
    lines = drop_links(idx["data"]["lines"], a.file) if idx else []
    items = [("memory", rec["record_id"], "update", {"status": "archived" if a.archive else "deleted"})]
    if idx and lines != idx["data"]["lines"]:
        items.append(("memory", idx["record_id"], "update", {"lines": lines}))
    mem_write(con, items, a.actor or default_actor(), a.reason,
              {rec["record_id"]: rec["last_change_id"], **({idx["record_id"]: idx["last_change_id"]} if idx else {})})
    out_json({"record_id": rec["record_id"], "status": items[0][3]["status"], "index_changed": len(items) > 1})


def cmd_memory_restore(con, a):
    """Bring an archived or deleted memory back as unlisted, or active when MEMORY.md still links it."""
    slug = slug_of(a.slug)
    rec = mem_get(con, slug, a.file)
    if rec["data"].get("role") != "note" or rec["data"].get("status") in LIVE:
        raise SystemExit("refused: %s is not an archived or deleted memory note" % a.file)
    s = rec["data"]
    check_injection((("body", s.get("body")), ("description", s.get("description"))), s.get("source"))
    check_secrets(s)
    idx = get_record(con, mem_rid(slug, "MEMORY.md"))
    status = "active" if idx and idx["data"].get("status") in LIVE and a.file in index_links(idx["data"]["lines"]) else "unlisted"
    mem_write(con, [("memory", rec["record_id"], "update", {"status": status})], a.actor or default_actor(),
              a.reason, {rec["record_id"]: rec["last_change_id"]})
    out_json({"record_id": rec["record_id"], "status": status})


def cmd_memory_index(con, a):
    slug = slug_of(a.slug)
    idx = mem_get(con, slug, "MEMORY.md")
    lines = list(idx["data"]["lines"])
    if a.check:
        g = generate_memory_index(con, slug)
        if g is None:
            print("MEMORY.md for %s is retired; no file is rendered" % slug)
            return
        print(budget_message(g))
        if g["bytes"] > INDEX_WARN_SHARE * INDEX_MAX_BYTES or g["lines"] > INDEX_WARN_SHARE * INDEX_MAX_LINES:
            print("WARNING: MEMORY.md for %s is past %d%% of its budget (%d%% of bytes, %d%% of lines); "
                  "move entries out with records.py memory-index --remove N" % (
                      slug, INDEX_WARN_SHARE * 100, 100 * g["bytes"] // INDEX_MAX_BYTES, 100 * g["lines"] // INDEX_MAX_LINES))
        if g["omitted"] or g["over"]:
            sys.exit(1)
        return
    if a.list:
        for i, e in enumerate(lines, 1):
            print("%d\t%s\t%s\t%s" % (i, "raw" if "raw" in e else "links", entry_priority(e), render_index_line(e)))
        return
    n = a.set or a.insert or a.remove
    if n is None and not (a.append or a.normalize):
        raise SystemExit("give one of --list, --check, --set N, --insert N, --append, --remove N, --normalize")
    if n is not None and not 1 <= n <= len(lines) + (1 if a.insert else 0):
        raise SystemExit("line %d out of range 1..%d" % (n, len(lines)))
    if not (a.remove or a.normalize):
        text = a.text if a.text is not None else (read_body(a.text_file).rstrip("\n") if a.text_file else None)
        if text is None or "\n" in text:
            raise SystemExit("give exactly one line with --text or --text-file")
        check_injection((("index line", text),), None)
        entry = index_entry(text)
        if "segs" in entry and any(g["after"] for g in entry["segs"]):
            print(HOOK_IGNORED, file=sys.stderr)
        prio = a.priority if a.priority is not None else (lines[n - 1].get("priority") if a.set else None)
        if prio is not None:
            entry["priority"] = prio
        new = one_link_entries(entry)
    if a.normalize:
        lines = [one for e in lines for one in one_link_entries(e)]
        if lines == idx["data"]["lines"]:
            out_json({"record_id": idx["record_id"], "lines": len(lines), "unchanged": True})
            return
    elif a.set:
        lines[n - 1:n] = new
    elif a.insert:
        lines[n - 1:n - 1] = new
    elif a.append:
        at = len(lines) - 1 if lines and lines[-1] == {"raw": ""} else len(lines)
        lines[at:at] = new
    else:
        del lines[n - 1]
    items = [("memory", idx["record_id"], "update", {"lines": lines})]
    items += index_with_statuses(con, slug, lines)
    mem_write(con, items, a.actor or default_actor(), a.reason, {idx["record_id"]: idx["last_change_id"]})
    out_json({"record_id": idx["record_id"], "lines": len(lines),
              "status_changes": {it[1]: it[3]["status"] for it in items[1:]}})


def mapped_priority(name, type_):
    """Priority from the one-time mapping: hubs and dated project snapshots 80, Owner rulings and feedback 10, else 50."""
    if HUB_FILE_RE.match(name):
        return 80
    if type_ == "feedback" or OWNER_FILE_RE.match(name):
        return 10
    if type_ == "project" and DATED_FILE_RE.search(name):
        return 80
    return DEFAULT_PRIORITY


def cmd_memory_backfill(con, a):
    """One-time migration: legacy source and last_confirmed on notes, mapped priority on index entries."""
    items, levels, guards, seen = [], {}, [], {}
    for r in con.execute("SELECT * FROM records WHERE kind='memory' ORDER BY record_id").fetchall():
        s = json.loads(r["data"])
        seen[r["record_id"]] = r["last_change_id"]
        if s.get("role") == "note":
            p = {}
            if not s.get("source"):
                p["source"] = LEGACY_SOURCE
            if not s.get("last_confirmed"):
                p["last_confirmed"] = r["updated_at"][:10]
            if p:
                items.append(("memory", r["record_id"], "update", p))
                if s.get("status") in LIVE:
                    path = memory_target(s["project"], s["file"])
                    if read_text(path) != memory_text(s):
                        guards.append(str(path))
            continue
        notes = {f: x["data"] for f, x in memory_records(con, s["project"]).items()}
        lines, changed = [], False
        for e in s["lines"]:
            files = entry_files(e)
            if files and "priority" not in e:
                e = dict(e, priority=min(mapped_priority(f, (notes.get(f) or {}).get("type")) for f in files))
                changed = True
                levels[e["priority"]] = levels.get(e["priority"], 0) + 1
            lines.append(e)
        if changed:
            items.append(("memory", r["record_id"], "update", {"lines": lines}))
    if guards:
        raise SystemExit("refused: %d memory files differ from the store (edited by hand?): %s. Nothing was written."
                         % (len(guards), ", ".join(guards[:10])))
    report = {"changes": len(items), "priority_levels": {str(k): v for k, v in sorted(levels.items())}, "dry_run": a.dry_run}
    if a.dry_run or not items:
        out_json(report)
        return
    olds = {rid: (get_record(con, rid) or {}).get("data") for _, rid, _, _ in items}
    expected = {slug: check_index_file(con, slug) for slug in memory_projects(con)}

    def unmoved():
        for _, rid, _, _ in items:
            if con.execute("SELECT last_change_id FROM records WHERE record_id=?", (rid,)).fetchone()[0] != seen[rid]:
                raise SystemExit("refused: %s changed while memory-backfill ran; next: run it again" % rid)

    write_changes(con, items, a.actor or default_actor(), a.reason or "memory-backfill", precheck=unmoved)
    for rid, old in olds.items():
        render_memory(get_record(con, rid), old)
    publish_indexes(con, list(expected), expected)
    out_json(report)


def cmd_memory_adopt(con, a):
    """Take a memory file's disk content into the store, for files written outside the commands."""
    slug = slug_of(a.slug)
    p = memory_target(slug, a.file)
    text = read_text(p)
    if text is None:
        raise SystemExit("no file %s" % p)
    disk = text.encode("utf-8")
    expected = text
    note = a.file != "MEMORY.md"
    text = unmark(text, note) if unmark(text) is not None else text.replace(MEM_SUFFIX, "", 1)
    rid = mem_rid(slug, a.file)
    rec = get_record(con, rid)
    if a.file == "MEMORY.md":
        if rec is not None:
            raise SystemExit("refused: MEMORY.md is generated from the store; change entries with records.py memory-index")
        new = index_payload(slug, text)
        items = [("memory", rid, "add", new)] + index_with_statuses(con, slug, new["lines"])
    else:
        source = check_source(a.source) if a.source is not None or rec is None else rec["data"].get("source")
        idx = get_record(con, mem_rid(slug, "MEMORY.md"))
        linked = bool(idx) and a.file in index_links(idx["data"]["lines"])
        new = note_payload(slug, a.file, text, "active" if linked else "unlisted")
        check_injection((("body", new["body"]), ("description", new["description"])), source)
        expected = check_index_file(con, slug)
        if rec is not None:
            keep = ("frontmatter", "body", "name", "description", "type", "date")
            new = dict({k: new[k] for k in keep}, status=new["status"] if rec["data"].get("status") not in LIVE else rec["data"]["status"])
        if rec is None or memory_content(rec["data"]) != text:
            new["last_confirmed"] = today()
        if source and (rec is None or source != rec["data"].get("source")):
            new["source"] = source
        items = [("memory", rid, "update" if rec else "add", new)]
    olds = {it[1]: (get_record(con, it[1]) or {}).get("data") for it in items}
    write_changes(con, items, a.actor or default_actor(), a.reason or "memory-adopt")
    if memory_content(get_record(con, rid)["data"]) != text:
        raise SystemExit("store holds %s but it does not round-trip; next: records.py history %s" % (rid, rid))
    kept = None
    if a.file != "MEMORY.md":
        try:
            switch_to_generated(p, disk, memory_text(get_record(con, rid)["data"]))
        except FileGuard as e:
            kept = str(e)
    for other in items[1:]:
        render_memory(get_record(con, other[1]), olds[other[1]])
    try:
        write_memory_index(con, slug, force=a.file == "MEMORY.md", expected=expected)
    except FileGuard as e:
        kept = "%s; %s" % (kept, e) if kept else str(e)
    if kept:
        raise SystemExit("stored %s but %s; next: %s" % (rid, kept, "records.py memory-adopt " + a.file if note and "MEMORY.md" not in kept
                         else "compare the kept file with MEMORY.md and apply its changes with records.py memory-index"))
    out_json({"record_id": rid, "op": items[0][2], "status_changes": len(items) - 1})


def import_memory_dir(con, slug, actor, dry_run):
    """Import one memory directory, verify the byte round trip, then switch its files to rendered output."""
    d = MEMORY_ROOT / slug / "memory"
    rep = {"slug": slug, "files": 0, "new": 0, "present": 0, "differs": [], "mismatch": [], "switched": 0,
           "roundtrip_ok": 0, "aborted": None, "untracked_after": [], "displaced": []}
    names = sorted(f for f in os.listdir(str(d)) if f.endswith(".md") and not f.startswith("."))
    if "MEMORY.md" not in names:
        rep["aborted"] = "no MEMORY.md"
        return rep
    for f in names:
        try:
            memory_target(slug, f)
        except FileGuard as e:
            rep["mismatch"].append("%s: %s" % (f, e))
    if rep["mismatch"]:
        rep["aborted"] = "memory folder boundary check failed; nothing read or written"
        return rep
    raw = {f: (d / f).read_bytes() for f in names}
    digest = {f: hashlib.sha256(b).hexdigest() for f, b in raw.items()}
    existing = memory_records(con, slug)
    texts, items = {}, []
    for f in names:
        if not MEMFILE_RE.match(f):
            rep["mismatch"].append("%s: unsupported file name" % f)
            continue
        try:
            t = raw[f].decode("utf-8")
        except UnicodeDecodeError:
            rep["mismatch"].append("%s: not UTF-8" % f)
            continue
        texts[f] = t
    idx_text = texts.get("MEMORY.md")
    if idx_text is not None and unmark(idx_text) is not None:
        idx_text = unmark(idx_text, False)
    links = set(index_links(index_payload(slug, idx_text)["lines"])) if idx_text is not None else set()
    source = check_source(None)
    for f, t in texts.items():
        rep["files"] += 1
        if f in existing:
            cur = existing[f]["data"]
            plain = unmark(t) if unmark(t) is not None else t
            g = generate_memory_index(con, slug) if f == "MEMORY.md" else None
            if (g["text"] == t if g else memory_content(cur) == plain) and cur.get("status") in LIVE:
                rep["present"] += 1
            else:
                rep["differs"].append(f)
            continue
        plain = unmark(t, f != "MEMORY.md") if unmark(t) is not None else t
        p = index_payload(slug, plain) if f == "MEMORY.md" else note_payload(slug, f, plain, "active" if f in links else "unlisted")
        if f != "MEMORY.md" and plain is not t:
            m = CONFIRMED_RE.search(t[:-len(MEM_SUFFIX)])
            if m:
                p["last_confirmed"] = m.group(0).strip()[len("(confirmed "):-1]
        if memory_content(p) != plain or (plain is not t and f != "MEMORY.md" and memory_text(p) != t):
            rep["mismatch"].append("%s: render differs from file" % f)
            continue
        try:
            check_secrets(p)
            if f == "MEMORY.md":
                check_injection((("index line", plain),), None)
            else:
                check_injection((("body", p["body"]), ("description", p["description"])), source)
        except SystemExit as e:
            rep["mismatch"].append("%s: %s" % (f, e))
            continue
        items.append(("memory", mem_rid(slug, f), "add", p))
    rep["new"] = len(items)
    if rep["mismatch"]:
        rep["aborted"] = "round trip or validation failed; nothing written"
        return rep
    if dry_run:
        return rep

    def unchanged():
        for f in names:
            b = read_text(d / f)
            if b is None or hashlib.sha256(b.encode("utf-8")).hexdigest() != digest[f]:
                raise FileGuard("%s changed during import" % (d / f))

    try:
        if items:
            write_changes(con, items, actor, "import-memory", before_commit=unchanged)
        else:
            unchanged()
    except FileGuard as e:
        rep["aborted"] = "%s; store rolled back, no file switched" % e
        return rep
    for f in names:
        if f in rep["differs"] or f not in texts:
            continue
        cur = read_text(d / f)
        if cur is None or hashlib.sha256(cur.encode("utf-8")).hexdigest() != digest[f]:
            rep["aborted"] = "%s changed before its switch; stopped, later files untouched" % (d / f)
            break
        rec = get_record(con, mem_rid(slug, f))
        if f == "MEMORY.md":
            try:
                rep["switched"] += write_memory_index(con, slug, force=True, expected=texts[f], kept=rep["displaced"])
                rep["roundtrip_ok"] += 1
            except FileGuard as e:
                rep["mismatch"].append(str(e))
            continue
        want = memory_text(rec["data"])
        if cur != want or os.stat(str(d / f)).st_mode & 0o222:
            write_readonly(d / f, want)
            rep["switched"] += 1
        else:
            keep_private(d / f, want)
        plain = unmark(texts[f]) if unmark(texts[f]) is not None else texts[f]
        if unmark((d / f).read_bytes().decode("utf-8")) == plain:
            rep["roundtrip_ok"] += 1
        else:
            rep["mismatch"].append("%s: rendered file does not round-trip" % f)
    rep["untracked_after"] = sorted(f for f in os.listdir(str(d)) if f.endswith(".md") and not f.startswith(".")
                                    and f not in memory_records(con, slug))
    return rep


def cmd_import_memory(con, a):
    if a.slug:
        slugs = [slug_of(x) for x in a.slug]
        for x in slugs:
            if not own_folder(x):
                raise SystemExit("refused: %s is not the main memory folder of %s; nothing was read or written"
                                 % (memory_path(x, "MEMORY.md").parent, x))
    else:
        slugs = sorted(x for x in os.listdir(str(MEMORY_ROOT)) if (MEMORY_ROOT / x / "memory").is_dir() and own_folder(x)
                       and any(f.endswith(".md") for f in os.listdir(str(MEMORY_ROOT / x / "memory"))))
        slugs = [x for x in slugs if x != DEFAULT_SLUG] + ([DEFAULT_SLUG] if DEFAULT_SLUG in slugs else [])
    reps = [import_memory_dir(con, s, a.actor or default_actor(), a.dry_run) for s in slugs]
    total = {k: sum(r[k] for r in reps) for k in ("files", "new", "present", "switched", "roundtrip_ok")}
    total["dirs"] = len(reps)
    total["mismatches"] = sum(len(r["mismatch"]) for r in reps)
    total["aborted"] = [r["slug"] for r in reps if r["aborted"]]
    out_json({"total": total, "dirs": [r for r in reps if r["mismatch"] or r["differs"] or r["aborted"] or r["untracked_after"]],
              "dry_run": a.dry_run})
    if total["mismatches"] or total["aborted"]:
        sys.exit(1)


def task_rid(a):
    if a.id:
        if not a.id.startswith("task-"):
            raise SystemExit("task id must start with task-")
        return a.id
    if a.repo and a.task:
        return "task-%s-%s" % (a.repo, a.task)
    return auto_id("task")


def task_payload(body, path, repo=None, task=None, project=None):
    p = {"body": body, "title": task_title(body), "status": "open", "date": now()[:10]}
    for k, v in (("path", path), ("repo", repo), ("task", task), ("project", project)):
        if v:
            p[k] = v
    return p


def task_put(con, rid, body, actor, reason, path=None, repo=None, task=None, project=None):
    """Add a task record and render it; refuses when its target file already exists."""
    p = task_payload(body, os.path.realpath(path) if path else None, repo, task, project)
    try:
        tp = task_path({"record_id": rid, "data": p})
    except FileGuard as e:
        raise SystemExit("refused: %s" % e)
    if tp.exists():
        raise SystemExit("refused: %s exists; next: records.py import-task %s" % (tp, tp))
    check_queue_ids(rid, body)
    for w in task_warnings(body):
        print("warn: " + w, file=sys.stderr)
    cid = write_change(con, "task", rid, "add", p, actor, reason)
    render_task(get_record(con, rid))
    render_kind_index(con, "task")
    return cid, tp


def cmd_task_add(con, a):
    rid = task_rid(a)
    cid, tp = task_put(con, rid, read_body(a.body_file), a.actor or default_actor(), a.reason, a.path, a.repo, a.task, a.project)
    out_json({"record_id": rid, "change_id": cid, "file": str(tp)})


def cmd_task_update(con, a):
    rec = get_record(con, a.id)
    if rec is None or rec["kind"] != "task":
        raise SystemExit("no task record %s" % a.id)
    old = rec["data"]["body"]
    body = read_body(a.body_file) if a.body_file else old
    for o, n in a.replace or []:
        if o not in body:
            raise SystemExit("refused: %r not found in the body" % o)
        body = body.replace(o, n, 1)
    if body == old:
        raise SystemExit("nothing to update")
    cur = read_text(task_path(rec))
    if cur is not None and cur != old and not a.body_file:
        raise SystemExit("refused: %s differs from the store; next: task-update %s --body-file %s to take it"
                         % (task_path(rec), a.id, task_path(rec)))
    check_queue_ids(a.id, body)
    for w in task_warnings(body):
        print("warn: " + w, file=sys.stderr)
    cid = write_change(con, "task", a.id, "update", {"body": body, "title": task_title(body)},
                       a.actor or default_actor(), a.reason)
    render_task(get_record(con, a.id), cur)
    render_kind_index(con, "task")
    out_json({"record_id": a.id, "change_id": cid, "file": str(task_path(rec)), "placeholders": body.count(FILL_MARK)})


def import_task(con, path, rid, actor, repo=None, task=None, project=None):
    """Store an existing task file and switch it to rendered output once the bytes round-trip."""
    path = pathlib.Path(os.path.realpath(path))
    with open(path, "rb") as f:
        ident = os.fstat(f.fileno())
        raw = f.read()
    body = raw.decode("utf-8")
    if get_record(con, rid):
        raise SystemExit("refused: record %s already exists" % rid)
    p = task_payload(body, str(path), repo, task, project)

    def unchanged():
        try:
            fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            raise FileGuard("%s changed during import" % path)
        with os.fdopen(fd, "rb") as f:
            now_id = os.fstat(f.fileno())
            if (now_id.st_dev, now_id.st_ino) != (ident.st_dev, ident.st_ino) or f.read() != raw:
                raise FileGuard("%s changed during import" % path)

    try:
        write_changes(con, [("task", rid, "add", p)], actor, "import-task", before_commit=unchanged)
    except FileGuard as e:
        raise SystemExit("refused: %s; store rolled back" % e)
    kept = None
    try:
        switch_to_generated(path, raw, get_record(con, rid)["data"]["body"])
    except FileGuard as e:
        kept = e
    render_kind_index(con, "task")
    if kept:
        raise SystemExit("stored %s but %s; next: records.py task-update --body-file" % (rid, kept))
    if path.read_bytes() != raw:
        raise SystemExit("round trip failed for %s" % path)
    return {"record_id": rid, "file": str(path), "bytes": len(raw), "identical": True, "warnings": task_warnings(body)}


def cmd_import_task(con, a):
    rid = task_rid(a)
    out_json(import_task(con, a.path, rid, a.actor or default_actor(), a.repo, a.task, a.project))


# ---------------------------------------------------------------- closing what code can prove

TASK_CLOSED = ("done",)
LIVING_TASKS = tuple(t for t in os.environ.get("RECORDS_LIVING_TASKS", "").split(",") if t)
LIVING_PREFIXES = tuple(t for t in os.environ.get("RECORDS_LIVING_PREFIXES", "task-workspace-").split(",") if t)
REPOS_JSON = os.environ.get("RECORDS_REPOS_JSON") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "local-agents-run.repos.json")
GH = os.environ.get("RECORDS_GH") or "gh"
FOLLOWUPS_TSV = os.environ.get("RECORDS_FOLLOWUPS") or os.path.expanduser("~/.claude/tools/merge-train/followups.tsv")
NO_REF_REPOS = tuple(t for t in os.environ.get("RECORDS_NO_REF_REPOS", "").split(",") if t)  # plain configuration: Codex repo keys where a run whose branch is gone may close
CMD_TIMEOUT = 120  # plain configuration: seconds one git or gh call may take before the record stays as it is
NOTE_STAMP = re.compile(r"(\d\d)-(\d\d) (\d\d):(\d)(\d|x)Z")
NOTE_SPLIT = re.compile(r" \| (?=\d\d-\d\d \d\d:\d[\dx]Z)")
DONE_ITEM = re.compile(r"^((\S+)\. \[done\] (?:\{[^}]*\} )?)(.*)$")
COMMENT_ID = re.compile(r"(?<!\d)\d{10}(?!\d)")
FILE_LINE = re.compile(r"^\s*`?([\w./-]+\.\w+):(\d+)")
QUEUE_REF = re.compile(r"(?<![\w&/])#(\d{2,6})(?!\w)")  # same PR reference form as the queue watcher
DIGIT_RUN = re.compile(r"\d+")  # train_followups.py DIGITS: comment ids matched with the line's mark
QUEUE_REFS_TAIL = " | refs: "


def run_out(args, cwd=None):
    """Return (exit code, stdout) of a command; exit code None when it cannot start or times out."""
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=CMD_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return r.returncode, r.stdout


def repo_configs(homes_only=False):
    """Codex repos with a GitHub name and a local clone, from local-agents-run.repos.json; homes_only keeps every repo with a run home."""
    with open(REPOS_JSON, encoding="utf-8") as f:
        cfg = json.load(f)
    if homes_only:
        return {k: v for k, v in cfg.items() if isinstance(v, dict) and v.get("home")}
    return {k: v for k, v in cfg.items() if isinstance(v, dict) and v.get("repo") and v.get("home")
            and "<" not in (v.get("gh") or "<")}


def living_task(rid):
    return rid in LIVING_TASKS or rid.startswith(LIVING_PREFIXES)


def task_run(rid, d, repos):
    """Return (repo key, run-meta dict, run directory) for a task record with a Codex run directory, else None."""
    key, task = d.get("repo"), d.get("task")
    if key not in repos or not task:
        key = next((k for k in repos if rid.startswith("task-%s-" % k)), None)
        task = rid[len("task-%s-" % key):] if key else None
    if not key:
        return None
    meta = os.path.join(repos[key]["home"], task, "run-meta.json")
    try:
        with open(meta, encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    return (key, m, os.path.dirname(meta)) if isinstance(m, dict) else None


def gh_prs(gh_repo, numbers=None):
    """PRs of a repository as dicts with number, state, mergedAt, head ref and commit, merge commit, fork flag and base; None when gh fails."""
    fields = "number,state,mergedAt,headRefName,headRefOid,isCrossRepository,baseRefName,mergeCommit"
    if numbers is None:
        rc, out = run_out([GH, "pr", "list", "--repo", gh_repo, "--state", "all", "--limit", "100000", "--json", fields])
        return json.loads(out) if rc == 0 else None
    prs = []
    for n in numbers:
        rc, out = run_out([GH, "pr", "view", str(n), "--repo", gh_repo, "--json", fields])
        if rc != 0:
            return None
        prs.append(json.loads(out))
    return prs


def branch_landed(clone, branch, main, head_oid=None):
    """Classify a run branch against the fetched main commit or the merged PR head commit: landed, plus, no-ref or git-error."""
    refs = [c for c in ("refs/heads/" + branch, "refs/remotes/origin/" + branch)
            if run_out(["git", "-C", clone, "rev-parse", "-q", "--verify", c + "^{commit}"])[0] == 0]
    if not refs:
        return "no-ref"
    for ref in refs:
        rc, _ = run_out(["git", "-C", clone, "merge-base", "--is-ancestor", ref, main])
        if rc == 0:
            continue
        if rc != 1:
            return "git-error"
        if head_oid and run_out(["git", "-C", clone, "merge-base", "--is-ancestor", ref, head_oid])[0] == 0:
            continue
        rc, out = run_out(["git", "-C", clone, "cherry", main, ref])
        if rc != 0:
            return "git-error"
        if any(l.startswith("+") for l in out.splitlines()):
            return "plus"
    return "landed"


def run_end(tdir, task):
    """ISO time from end=<epoch> in the run directory's last exit line, else None."""
    try:
        with open(os.path.join(tdir, "launch.log"), encoding="utf-8", errors="replace") as f:
            hits = re.findall(r"^local codex %s exit=\d+ [^\n]*?\bend=(\d+)\s*$" % re.escape(task), f.read(), re.M)
    except OSError:
        return None
    if not hits:
        return None
    return datetime.datetime.fromtimestamp(int(hits[-1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def patch_unapplied(tdir, meta):
    try:
        with open(os.path.join(tdir, "node.patch"), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return bool(raw.strip()) and hashlib.sha256(raw).hexdigest() != meta.get("patch_applied")


def repo_refs(clone):
    """(remote branch names, worktree paths, worktree branch names) of a clone; None for a part git could not read."""
    rc, out = run_out(["git", "-C", clone, "ls-remote", "--heads", "origin"])
    heads = {l.split("refs/heads/", 1)[1] for l in out.splitlines() if "\trefs/heads/" in l} if rc == 0 else None
    rc, out = run_out(["git", "-C", clone, "worktree", "list", "--porcelain"])
    if rc != 0:
        return heads, None, None
    paths = {os.path.realpath(l[9:]) for l in out.splitlines() if l.startswith("worktree ")}
    branches = {l[len("branch refs/heads/"):] for l in out.splitlines() if l.startswith("branch refs/heads/")}
    return heads, paths, branches


def reached_main(clone, pr, main):
    """True when the PR is merged and its merge commit is an ancestor of the fetched main commit."""
    oid = (pr.get("mergeCommit") or {}).get("oid")
    return pr.get("state") == "MERGED" and bool(oid) and run_out(["git", "-C", clone, "merge-base", "--is-ancestor", oid, main])[0] == 0


def no_ref_close(prs, meta, tdir, clone, refs, main):
    """Return (class, PR) for a run whose branch has no local ref: close only when every condition holds."""
    end = run_end(tdir, meta.get("task") or os.path.basename(tdir))
    if end is None:
        return "no-ref-no-end", None
    after = sorted((p for p in prs if p.get("state") == "MERGED" and (p.get("mergedAt") or "") > end and reached_main(clone, p, main)), key=lambda p: p["mergedAt"])
    if not after:
        return "no-ref-end-after-merge", None
    heads, paths, branches = refs
    branch, wt = meta["branch"], meta.get("wt")
    if heads is None or any(run_out(["git", "-C", clone, "rev-parse", "-q", "--verify", r + "^{commit}"])[0] != 1
                            for r in ("refs/heads/" + branch, "refs/remotes/origin/" + branch)):
        return "no-ref-git-unknown", None
    if branch in heads:
        return "no-ref-branch-on-origin", None
    if paths is None or branch in branches or (wt and (os.path.lexists(wt) or os.path.realpath(wt) in paths)):
        return "no-ref-worktree", None
    if patch_unapplied(tdir, meta):
        return "no-ref-unapplied-patch", None
    return "close-no-ref", after[0]


def classify_task(prs, started, landed):
    """Return (class, PR dict or None) for one run; landed(PR) runs the git check only for a merged PR."""
    after = sorted((p for p in prs if p.get("state") == "MERGED" and (p.get("mergedAt") or "") > started),
                   key=lambda p: p["mergedAt"])
    first = None
    for p in after:
        cls = landed(p)
        if cls == "landed":
            return cls, p
        first = first or (cls, p)
    if first:
        return first
    states = {p.get("state") for p in prs}
    for st, cls in (("MERGED", "merged-before-run"), ("CLOSED", "pr-closed"), ("OPEN", "pr-open")):
        if st in states:
            return cls, next(p for p in prs if p.get("state") == st)
    return "no-pr", None


def task_close_merged(con, apply=False, since_days=None, pr_numbers=None, repo_key=None, actor="records"):
    """Close open task records whose Codex run branch landed through a merged PR; returns the report dict."""
    repos = repo_configs()
    if repo_key:
        if repo_key not in repos:
            raise SystemExit("refused: repo %s is not a Codex repo with a GitHub name and a clone" % repo_key)
        repos = {repo_key: repos[repo_key]}
    floor = (datetime.date.today() - datetime.timedelta(days=since_days)).isoformat() if since_days is not None else None
    counts, runs = {}, []
    for r in con.execute("SELECT record_id, date, data FROM records WHERE kind='task' AND status='open'").fetchall():
        rid = r["record_id"]
        if floor and (r["date"] or "") < floor:
            continue
        if living_task(rid):
            counts["living"] = counts.get("living", 0) + 1
            continue
        run = task_run(rid, json.loads(r["data"]), repos)
        if run is None or not run[1].get("branch") or not run[1].get("started"):
            counts["no-run-dir"] = counts.get("no-run-dir", 0) + 1
            continue
        runs.append((rid, run[0], run[1], run[2]))
    by_branch, fetched, mains = {}, {}, {}
    for key in sorted({k for _, k, _, _ in runs}):
        prs = gh_prs(repos[key]["gh"], pr_numbers)
        if prs is None:
            raise SystemExit("gh could not list pull requests of %s; nothing was written" % repos[key]["gh"])
        for p in (p for p in prs if not p.get("isCrossRepository")):
            by_branch.setdefault((key, p.get("headRefName")), []).append(p)
        rc, _ = run_out(["git", "-C", repos[key]["repo"], "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main"])
        rc2, out = run_out(["git", "-C", repos[key]["repo"], "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]) if rc == 0 else (1, "")
        fetched[key] = rc == 0 and rc2 == 0
        mains[key] = out.strip()
    close, listed, memo, refs = [], [], {}, {}
    for rid, key, meta, tdir in runs:
        prs = by_branch.get((key, meta["branch"]), [])
        if pr_numbers is not None and not prs:
            continue
        clone = repos[key]["repo"]
        if not fetched[key]:
            counts["fetch-failed"] = counts.get("fetch-failed", 0) + 1
            continue
        def landed(p, clone=clone, branch=meta["branch"]):
            head = p.get("headRefOid") if reached_main(clone, p, mains[key]) else None  # an unlanded PR proves nothing about its head
            return memo.setdefault((key, branch, head), branch_landed(clone, branch, mains[key], head))
        cls, pr = classify_task(prs, meta["started"], landed)
        cls = "close" if cls == "landed" else cls
        if cls == "no-ref" and key in NO_REF_REPOS:
            if key not in refs:
                refs[key] = repo_refs(clone)
            cls, pr = no_ref_close(prs, meta, tdir, clone, refs[key], mains[key])
        counts[cls] = counts.get(cls, 0) + 1
        if cls == "close":
            close.append((rid, pr, "PR #%d merged %s" % (pr["number"], pr["mergedAt"][:10])))
        elif cls == "close-no-ref":
            close.append((rid, pr, "PR #%d merged; no branch left" % pr["number"]))
        elif cls == "pr-closed":
            listed.append({"record_id": rid, "pr": pr["number"], "branch": meta["branch"]})
    closed = []
    if apply and close:
        con.execute("BEGIN IMMEDIATE")
        try:
            for rid, pr, why in close:
                cur = con.execute("SELECT status FROM records WHERE record_id=?", (rid,)).fetchone()
                if cur is None or cur["status"] != "open":
                    continue
                insert_change(con, "task", rid, "update", {"status": TASK_CLOSED[0], "closed_reason": why}, actor, "task-close-merged")
                closed.append(rid)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        if closed:
            render_kind_index(con, "task")
    return {"dry_run": not apply, "counts": counts, "would_close": len(close), "closed": len(closed),
            "fetched_origin_main": fetched, "pr_closed_listed_only": listed}


def cmd_task_close_merged(con, a):
    out_json(task_close_merged(con, a.apply, a.since, a.pr, a.repo, a.actor or default_actor()))


STALE_TASK_PR = re.compile(r"(?:\bpr=#?\d+\b|\bPR\s*#?\d+\b|/pull/\d+|#\d{4,5}\b)", re.I)


def task_archive_stale(con, older_than=14, apply=False, actor="records"):
    """Archive open task records older than N days that are not living, have no Codex run and name no PR."""
    repos = repo_configs(homes_only=True)
    floor = (datetime.date.today() - datetime.timedelta(days=older_than)).isoformat()
    counts, ids = {"young": 0, "living": 0, "has_run": 0, "mentions_pr": 0}, []
    for r in con.execute("SELECT record_id, date, data FROM records WHERE kind='task' AND status='open' ORDER BY record_id").fetchall():
        rid, data = r["record_id"], json.loads(r["data"])
        if (r["date"] or "") >= floor:
            counts["young"] += 1
        elif living_task(rid):
            counts["living"] += 1
        elif (run := task_run(rid, data, repos)) is not None and run[1].get("started"):
            counts["has_run"] += 1
        elif STALE_TASK_PR.search(json.dumps(data, ensure_ascii=False)):
            counts["mentions_pr"] += 1
        else:
            ids.append(rid)
    why = "archive stale tasks: >%d days, no run dir, no PR" % older_than
    archived = []
    if apply and ids:
        con.execute("BEGIN IMMEDIATE")
        try:
            for rid in ids:
                cur = con.execute("SELECT status FROM records WHERE record_id=?", (rid,)).fetchone()
                if cur is None or cur["status"] != "open":
                    continue
                insert_change(con, "task", rid, "update", {"status": "archived", "closed_reason": why}, actor, "task-archive-stale")
                archived.append(rid)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        if archived:
            render_kind_index(con, "task")
    return {"dry_run": not apply, "counts": counts, "candidates": len(ids), "archived": len(archived), "record_ids": ids}


def cmd_task_archive_stale(con, a):
    out_json(task_archive_stale(con, a.older_than, a.apply, a.actor or default_actor()))


def note_stamp(chunk):
    m = NOTE_STAMP.match(chunk)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)) * 10 + (0 if m.group(5) == "x" else int(m.group(5)))) if m else None


def reader_tokens(moved, kept):
    """References readers take from moved notes that kept lacks: #N for the watch, digit runs for train_followups.

    Callers strip each moved note's leading time stamp first; it is not a reference."""
    refs = [n for n in dict.fromkeys(QUEUE_REF.findall(moved)) if n not in set(QUEUE_REF.findall(kept))]
    have = set(DIGIT_RUN.findall(kept)) | set(refs)
    return ["#" + n for n in refs] + [n for n in dict.fromkeys(DIGIT_RUN.findall(moved)) if n not in have]


def compact_body(body):
    """Return (body with each [done] line cut to its newest timed note plus the references only older notes held, [(item id, moved notes)])."""
    lines, moved = body.split("\n"), []
    for i, line in enumerate(lines):
        m = DONE_ITEM.match(line)
        if not m:
            continue
        chunks = NOTE_SPLIT.split(m.group(3))
        timed = [(note_stamp(c), -j) for j, c in enumerate(chunks) if note_stamp(c)]
        if len(chunks) < 2 or not timed:
            continue
        months = [t[0][0] for t in timed]
        if max(months) - min(months) > 6:  # stamps carry no year, so a wide span has no reliable order
            continue
        keep = -max(timed)[1]
        gone = [c for j, c in enumerate(chunks) if j != keep]
        kept = m.group(1) + chunks[keep]
        tokens = reader_tokens(" | ".join(NOTE_STAMP.sub("", c, count=1) for c in gone), kept)
        lines[i] = kept + (QUEUE_REFS_TAIL + " ".join(tokens) if tokens else "")
        moved.append((m.group(2), gone))
    return "\n".join(lines), moved


def history_text(hid, old, moved, at):
    head = old if old is not None else "# %s: older notes of [done] queue items, moved verbatim by queue-compact\n" % hid
    return head + "\n## %s\n\n" % at + "".join("%s | %s\n" % (iid, c) for iid, cs in moved for c in cs)


def queue_compact(con, rid, apply=False, before_lock=None, actor="records"):
    """Plan, and with apply write, the compaction of a queue task record and its -history record in one transaction."""
    rec = get_record(con, rid)
    if rec is None or rec["kind"] != "task":
        raise SystemExit("no task record %s" % rid)
    hid = rid + "-history"
    new, moved = compact_body(rec["data"]["body"])
    plan = {"record_id": rid, "history_id": hid, "dry_run": not apply, "lines_compacted": len(moved),
            "notes_moved": sum(len(cs) for _, cs in moved), "bytes_before": len(rec["data"]["body"].encode()),
            "bytes_after": len(new.encode())}
    plan["bytes_saved"] = plan["bytes_before"] - plan["bytes_after"]
    if not apply or not moved:
        return plan
    if before_lock:
        before_lock()
    con.execute("BEGIN IMMEDIATE")
    published = None
    try:
        rec = get_record(con, rid)
        old_body = rec["data"]["body"]
        new, moved = compact_body(old_body)
        hrec = get_record(con, hid)
        htext = history_text(hid, hrec["data"]["body"] if hrec else None, moved, now())
        hpath = task_path(hrec or {"record_id": hid, "data": {}})
        if hrec is None and read_text(hpath) is not None:
            raise FileGuard("%s exists but the store has no %s record; next: delete it or task-add it first" % (hpath, hid))
        guard_overwrite(task_path(rec), old_body, new, False)
        if hrec:
            guard_overwrite(hpath, hrec["data"]["body"], htext, False)
        insert_change(con, "task", rid, "update", {"body": new, "title": task_title(new)}, actor, "queue-compact")
        if hrec:
            insert_change(con, "task", hid, "update", {"body": htext, "title": task_title(htext)}, actor, "queue-compact")
        else:
            insert_change(con, "task", hid, "add", task_payload(htext, None), actor, "queue-compact")
            try:
                write_readonly(hpath, htext, exclusive=True)
            except FileExistsError:
                raise FileGuard("%s appeared during the compaction and is kept; nothing was changed" % hpath)
            made = os.lstat(str(hpath))
            published = (hpath, made.st_dev, made.st_ino)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        if published:
            try:
                now_st = os.lstat(str(published[0]))
                if (now_st.st_dev, now_st.st_ino) == published[1:]:
                    os.unlink(str(published[0]))
            except OSError:
                pass
        raise
    render_task(get_record(con, rid), old_body)
    if hrec:
        render_task(get_record(con, hid), hrec["data"]["body"])
    render_kind_index(con, "task")
    plan.update(lines_compacted=len(moved), notes_moved=sum(len(cs) for _, cs in moved),
                bytes_before=len(old_body.encode()), bytes_after=len(new.encode()))
    plan["bytes_saved"] = plan["bytes_before"] - plan["bytes_after"]
    return plan


def cmd_queue_compact(con, a):
    out_json(queue_compact(con, a.id, a.apply, actor=a.actor or default_actor()))


ARCHIVE_AGE_HOURS = 24  # plain configuration: hours a [done] queue line stays unchanged before queue-archive moves it
ARCHIVE_ITEM = re.compile(r"^\s*-?\s*(\S+)\. \[done\] ")
WAIT_ITEM = re.compile(r"^\s*-?\s*\S+\. \[wait ([^\]]+)\]")
QUEUE_ID_OF = QUEUE_ITEM_RE


def waited_ids(body, ids):
    """Subset of ids that a [wait] line of body targets, by exact id, dotted prefix or a-b range."""
    targets = [t for line in body.split("\n") for m in [WAIT_ITEM.match(line)] if m for t in re.split(r"[,\s]+", m.group(1)) if t]
    hit = set()
    for iid in ids:
        lm = re.match(r"\d+", iid)
        for t in targets:
            r = re.fullmatch(r"(\d+)-(\d+)", t)
            if t == iid or iid.startswith(t + ".") or (r and lm and int(r.group(1)) <= int(lm.group(0)) <= int(r.group(2))):
                hit.add(iid)
    return hit


def unchanged_since(con, rid, lines, cutoff):
    """Subset of lines present verbatim in every stored version of rid from the newest one at or before cutoff (ISO UTC) to the latest."""
    keep, started = set(lines), False
    if not keep:
        return set()
    for ch, _, state in record_versions(con, rid):
        body = state.get("body")
        if not isinstance(body, str):
            continue
        if ch["at"] <= cutoff:
            keep, started = set(lines) & set(body.split("\n")), True
        elif started:
            keep &= set(body.split("\n"))
    return keep if started else set()


def archive_plan(con, body, abody, rid, hours):
    """Return (new active body, appended archive lines, ids moved, ids already archived, moved line texts)."""
    lines = body.split("\n")
    done = {}
    for i, line in enumerate(lines):
        m = ARCHIVE_ITEM.match(line)
        if m:
            done.setdefault(m.group(1), []).append(i)
    ids = {i for i, ix in done.items() if len(ix) == 1}
    ids -= waited_ids(body, ids)
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cand = {lines[done[i][0]] for i in ids}
    old = unchanged_since(con, rid, cand, cutoff)
    have = {m.group(1): line for line in (abody or "").split("\n") for m in [QUEUE_ID_OF.match(line)] if m}
    move = sorted((i for i in ids if lines[done[i][0]] in old), key=lambda i: done[i][0])
    clash = [i for i in move if i in have and have[i] != lines[done[i][0]]]
    if clash:
        raise SystemExit("refused: archive already holds a different line for %s; nothing was moved" % ", ".join(clash))
    drop = {done[i][0] for i in move}
    new = "\n".join(l for k, l in enumerate(lines) if k not in drop)
    fresh = [lines[done[i][0]] for i in move if i not in have]
    return new, fresh, move, [i for i in move if i in have], {lines[done[i][0]] for i in move}


def archive_text(aid, old, fresh, at):
    head = old if old is not None else "# %s: [done] queue items moved verbatim by queue-archive\n" % aid
    return head + ("\n## %s\n\n" % at + "".join(l + "\n" for l in fresh) if fresh else "")


def queue_archive(con, rid, apply=False, hours=ARCHIVE_AGE_HOURS, actor="records"):
    """Plan, and with apply write, the move of old unwaited [done] lines of a queue record to its -archive record in one transaction."""
    rec = get_record(con, rid)
    if rec is None or rec["kind"] != "task":
        raise SystemExit("no task record %s" % rid)
    aid = rid + "-archive"
    arec = get_record(con, aid)
    abody = arec["data"]["body"] if arec else None
    new, fresh, move, dup, texts = archive_plan(con, rec["data"]["body"], abody, rid, hours)
    atext = archive_text(aid, abody, fresh, now())
    plan = {"record_id": rid, "archive_id": aid, "dry_run": not apply, "age_hours": hours, "lines_moved": len(move),
            "already_archived": len(dup), "active_bytes_before": len(rec["data"]["body"].encode()), "active_bytes_after": len(new.encode()),
            "archive_bytes_before": len((abody or "").encode()), "archive_bytes_after": len(atext.encode())}
    if not apply or not move:
        return plan
    con.execute("BEGIN IMMEDIATE")
    try:
        rec = get_record(con, rid)
        old_body = rec["data"]["body"]
        arec = get_record(con, aid)
        abody = arec["data"]["body"] if arec else None
        new, fresh, move, dup, texts = archive_plan(con, old_body, abody, rid, hours)
        if not move:
            con.execute("ROLLBACK")
            plan.update(dry_run=False, lines_moved=0, already_archived=0, active_bytes_after=plan["active_bytes_before"],
                        archive_bytes_after=plan["archive_bytes_before"])
            return plan
        atext = archive_text(aid, abody, fresh, now())
        apath = task_path(arec or {"record_id": aid, "data": {}})
        if arec is None and read_text(apath) is not None:
            raise FileGuard("%s exists but the store has no %s record; next: delete it or task-add it first" % (apath, aid))
        guard_overwrite(task_path(rec), old_body, new, False)
        if arec:
            guard_overwrite(apath, abody, atext, False)
        else:
            write_readonly(apath, atext, exclusive=True)  # a failure here rolls back; an exclusive create never overwrites
        insert_change(con, "task", rid, "update", {"body": new, "title": task_title(new)}, actor, "queue-archive")
        if arec:
            insert_change(con, "task", aid, "update", {"body": atext, "title": task_title(atext)}, actor, "queue-archive")
        else:
            insert_change(con, "task", aid, "add", task_payload(atext, None), actor, "queue-archive")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    render_task(get_record(con, rid), old_body)
    render_task(get_record(con, aid), abody)
    render_kind_index(con, "task")
    plan.update(lines_moved=len(move), already_archived=len(dup), active_bytes_after=len(new.encode()), archive_bytes_after=len(atext.encode()))
    return plan


def cmd_queue_archive(con, a):
    out_json(queue_archive(con, a.id, a.apply, a.age_hours, actor=a.actor or default_actor()))


def record_comment_ids(rid, d):
    """Review comment ids that identify a deferred record: thread_comment_ids, its id, and 'comment N' in source."""
    ids = {str(x) for x in d.get("thread_comment_ids") or [] if COMMENT_ID.fullmatch(str(x))}
    ids.update(COMMENT_ID.findall(rid))
    ids.update(re.findall(r"comment (\d{10})(?!\d)", str(d.get("source") or "")))
    return ids


def followup_anchors(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for row in f:
                c = row.rstrip("\n").split("\t")
                m = FILE_LINE.match(c[5]) if len(c) > 5 else None
                if m and COMMENT_ID.fullmatch(c[3]):
                    out[c[3]] = (m.group(1), int(m.group(2)))
    except OSError:
        pass
    return out


def anchor_gone(clone, path, line):
    """Evidence text when path is missing on origin/main or line is past its end, else None."""
    if run_out(["git", "-C", clone, "rev-parse", "-q", "--verify", "origin/main^{commit}"])[0] != 0:
        return None
    rc, out = run_out(["git", "-C", clone, "ls-tree", "--name-only", "origin/main", "--", path])
    if rc != 0:
        return None
    if not out.strip():
        return "%s:%d: file not on origin/main" % (path, line)
    rc, out = run_out(["git", "-C", clone, "cat-file", "-p", "origin/main:" + path])
    if rc != 0:
        return None
    n = len(out.splitlines())
    return "%s:%d: origin/main has %d lines" % (path, line, n) if line > n else None


def same_repo_name(a, b):
    return bool(a) and bool(b) and str(a).casefold() == str(b).casefold()


def deferred_candidates(con):
    """Flag open deferred records a code check suggests are finished; changes nothing."""
    repos = repo_configs()
    rows = [(r["record_id"], r["status"], json.loads(r["data"]))
            for r in con.execute("SELECT record_id, status, data FROM records WHERE kind='deferred'").fetchall()]
    open_ids, done_ids = {}, {}
    for rid, st, d in rows:
        for c in record_comment_ids(rid, d):
            (done_ids if st in DEFERRED_CLOSED else open_ids).setdefault(c, []).append(rid)
    anchors, out, pr_state = followup_anchors(FOLLOWUPS_TSV), [], {}
    for rid, st, d in rows:
        if st in DEFERRED_CLOSED:
            continue
        key = next((k for k, v in repos.items() if same_repo_name(v["gh"], d.get("repo"))), None) or \
            next((k for k, v in repos.items() if os.path.basename(v["repo"]) == d.get("project")), None)
        ids = sorted(record_comment_ids(rid, d))
        for c in ids:
            if len(open_ids.get(c, [])) > 1:
                out.append({"record_id": rid, "signal": "duplicate", "evidence": "comment %s also in %s" % (c, ", ".join(x for x in open_ids[c] if x != rid))})
            if done_ids.get(c):
                out.append({"record_id": rid, "signal": "done-twin", "evidence": "comment %s closed in %s" % (c, ", ".join(done_ids[c]))})
        if key:
            anchor = next(((c, anchors[c]) for c in ids if c in anchors), None)
            m = FILE_LINE.match(str(d.get("file_line") or "")) if anchor is None else None
            src = ("followups.tsv comment %s" % anchor[0], anchor[1]) if anchor else ("file_line", (m.group(1), int(m.group(2)))) if m else None
            gone = anchor_gone(repos[key]["repo"], *src[1]) if src else None
            if gone:
                out.append({"record_id": rid, "signal": "anchor-gone", "evidence": "%s: %s" % (src[0], gone)})
            pr = re.fullmatch(r"#?(\d{1,6})", str(d.get("pr") or "").strip())
            if st in ("in-pr", "closure-pending") and pr:
                n = int(pr.group(1))
                if (key, n) not in pr_state:
                    got = gh_prs(repos[key]["gh"], [n])
                    pr_state[key, n] = got[0] if got else None
                p = pr_state[key, n]
                if p and p.get("state") == "MERGED":
                    out.append({"record_id": rid, "signal": "pr-merged", "evidence": "status %s, PR #%d merged %s" % (st, n, p.get("mergedAt"))})
    counts = {}
    for c in out:
        counts[c["signal"]] = counts.get(c["signal"], 0) + 1
    return {"generated": now(), "counts": counts, "candidates": out}


def cmd_deferred_candidates(con, a):
    res = deferred_candidates(con)
    pathlib.Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    out_json({"out": a.out, "counts": res["counts"], "candidates": len(res["candidates"])})


# ---------------------------------------------------------------- archive files

ARCHIVE_EXT = (".txt", ".md")
LIVE_RECORDS = pathlib.Path.home() / "records-store"
BRIEFS_ALIAS = str(pathlib.Path.home() / 'briefs')
CITE_KEEP = ("owner_words", "quote", "quotes", "path", "source_path", "body", "decision", "decision_comment",
             "decided_by", "decided_at")
PATH_TAIL = re.compile(r"[A-Za-z0-9_/\-]|\.[A-Za-z0-9]")


def archive_rid(rel, real):
    """Derive a stable task id from the relative path plus a hash of the real path."""
    s = re.sub(r"[^a-z0-9]+", "-", rel.lower()).strip("-")[:60].strip("-")
    return "task-arc-%s-%s" % (s, hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:8])


def archive_excluded(rel, excludes, is_dir=False):
    import fnmatch
    return any(fnmatch.fnmatchcase(rel + "/" if is_dir else rel, pat) for pat in excludes)


def archive_scan(root, excludes):
    """Walk root without following links; return (candidate files, skipped, excluded count by folder)."""
    root_abs = pathlib.Path(os.path.abspath(root))
    root_real = pathlib.Path(os.path.realpath(root))
    guards = {LIVE_RECORDS, pathlib.Path(os.path.realpath(str(HOME)))}
    if any(root_real == g or g in root_real.parents for g in guards):
        raise SystemExit("refused: %s is inside the records store directory" % root)
    files, skipped, excluded = [], [], {}
    for d, dirs, names in os.walk(str(root_real), followlinks=False):
        drel = os.path.relpath(d, str(root_real))
        keep = []
        for x in sorted(dirs):
            full = pathlib.Path(d) / x
            rel = x if drel == "." else drel + "/" + x
            if x.startswith(".") and full not in guards:
                n = sum(1 for _, _, fs in os.walk(str(full)) for y in fs if y.lower().endswith(ARCHIVE_EXT))
                skipped.append({"path": str(root_abs / rel), "top": rel.split("/")[0], "reason": "hidden directory", "files": n})
            elif full in guards or archive_excluded(rel, excludes, True):
                n = sum(1 for _, _, fs in os.walk(str(full)) for y in fs if y.lower().endswith(ARCHIVE_EXT))
                excluded[rel.split("/")[0]] = excluded.get(rel.split("/")[0], 0) + n
            else:
                keep.append(x)
        dirs[:] = keep
        for n in sorted(names):
            if not n.lower().endswith(ARCHIVE_EXT):
                continue
            rel = n if drel == "." else drel + "/" + n
            top = rel.split("/")[0] if "/" in rel else "."
            if archive_excluded(rel, excludes):
                excluded[top] = excluded.get(top, 0) + 1
                continue
            real = pathlib.Path(d) / n
            st = os.lstat(str(real))
            reason = None
            if n.startswith("."):
                reason = "hidden"
            elif not (st.st_mode & 0o170000 == 0o100000):
                reason = "symlink" if os.path.islink(str(real)) else "not a regular file"
            raw = b"" if reason else real.read_bytes()
            text = None
            if not reason:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    reason = "not UTF-8"
            if not reason and not text.strip():
                reason = "empty"
            if not reason and SECRET_RE.search(text):
                reason = "looks like a secret"
            if reason:
                skipped.append({"path": str(root_abs / rel), "top": top, "reason": reason})
                continue
            files.append({"rel": rel, "top": top, "src": str(root_abs / rel), "real": real, "raw": raw, "text": text,
                          "sha": hashlib.sha256(raw).hexdigest(), "mtime": st.st_mtime})
    return files, skipped, excluded


def archive_classify(con, files):
    """Mark each file A (stored), B (new) or conflict, with its record id and reason."""
    by_path, by_sha = {}, {}
    for r in con.execute("SELECT record_id, data FROM records WHERE kind='task' ORDER BY record_id"):
        s = json.loads(r["data"])
        body = s.get("body")
        if not isinstance(body, str):
            continue
        if s.get("path"):
            by_path[os.path.realpath(s["path"])] = (r["record_id"], body)
        by_sha.setdefault(hashlib.sha256(body.encode("utf-8")).hexdigest(), (r["record_id"], body))
    for f in files:
        hit = by_path.get(str(f["real"]))
        if hit:
            f.update(rid=hit[0], cls="A" if hit[1] == f["text"] else "conflict", inplace=True,
                     why=None if hit[1] == f["text"] else "render target of %s holds other bytes" % hit[0])
            continue
        f["inplace"] = False
        hit = by_sha.get(f["sha"])
        if hit and hit[1] == f["text"]:
            f.update(rid=hit[0], cls="A", why=None)
            continue
        rid = archive_rid(f["rel"], f["real"])
        if get_record(con, rid):
            f.update(rid=rid, cls="conflict", why="record %s exists with other bytes" % rid)
        else:
            f.update(rid=rid, cls="B", why=None)
    return files


def archive_payload(f):
    day = datetime.datetime.fromtimestamp(f["mtime"], datetime.timezone.utc).strftime("%Y-%m-%d")
    return {"body": f["text"], "title": task_title(f["text"]) or f["rel"], "status": "archived", "date": day,
            "source_path": f["src"]}


def archive_render_ok(con, rid, raw):
    """Render a task to its store path and confirm the file holds raw bytes read-only."""
    rec = get_record(con, rid)
    p = task_path(rec)
    if not str(os.path.realpath(str(p))).startswith(os.path.realpath(str(HOME)) + os.sep):
        return "renders outside the store: %s" % p
    try:
        render_task(rec)
    except FileGuard as e:
        return str(e)
    if p.read_bytes() != raw or rec["data"]["body"].encode("utf-8") != raw:
        return "rendered bytes differ"
    if os.stat(str(p)).st_mode & 0o222:
        return "rendered file is writable"
    return None


def archive_store(con, f, actor):
    """Store or re-point one file's record and verify its render; returns an error string or None."""
    def unchanged():
        if f["real"].read_bytes() != f["raw"]:
            raise FileGuard("%s changed during the run" % f["src"])
    try:
        if f["cls"] == "B":
            p = archive_payload(f)
            if json.loads(json.dumps(p, ensure_ascii=False))["body"].encode("utf-8") != f["raw"]:
                return "body does not round-trip"
            write_changes(con, [("task", f["rid"], "add", p)], actor, "archive-files", before_commit=unchanged)
        elif f["inplace"]:
            rec = get_record(con, f["rid"])
            lid = rec["last_change_id"]

            def same():
                row = con.execute("SELECT last_change_id FROM records WHERE record_id=?", (f["rid"],)).fetchone()
                if row is None or row[0] != lid:
                    raise FileGuard("%s changed during the run" % f["rid"])
                unchanged()
            write_changes(con, [("task", f["rid"], "update", {"path": None, "source_path": rec["data"]["path"]})],
                          actor, "archive-files: render under records/task", precheck=same)
    except FileGuard as e:
        return str(e)
    rec = get_record(con, f["rid"])
    if not rec["data"].get("path"):
        return archive_render_ok(con, f["rid"], f["raw"])
    return None if rec["data"]["body"].encode("utf-8") == f["raw"] else "stored body differs"


def archive_unlink(f):
    """Delete a source file only if it still holds the stored bytes; returns an error string or None."""
    src = f["real"]
    tmp = src.with_name(".archiving-%d-%s-%s" % (os.getpid(), os.urandom(4).hex(), src.name))
    try:
        os.rename(str(src), str(tmp))
    except FileNotFoundError:
        return "file vanished"
    if tmp.read_bytes() == f["raw"]:
        os.unlink(str(tmp))
        return None
    try:
        os.link(str(tmp), str(src))
    except FileExistsError:
        return "file changed during the run; kept as %s" % tmp
    except OSError as e:
        return "file changed during the run and could not be restored (%s); kept as %s" % (e, tmp)
    os.unlink(str(tmp))
    return "file changed during the run; kept"


def archive_prefixes(root):
    """Return the absolute spellings of root that citations may use, each ending in a slash."""
    out = {os.path.abspath(root), os.path.realpath(root)}
    real_alias = os.path.realpath(BRIEFS_ALIAS)
    rr = os.path.realpath(root)
    if rr.startswith(real_alias + os.sep):
        out.add(BRIEFS_ALIAS + rr[len(real_alias):])
    return sorted(p.rstrip("/") + "/" for p in out)


def repoint_text(s, prefixes, rels, maxlen):
    """Replace each cited mapped file path in s with its record id; returns (text, hits).
    A path inside 「」 is an Owner quote and stays as written."""
    hits, out, i = 0, [], 0
    while True:
        best = None
        for pre in prefixes:
            j = s.find(pre, i)
            if j != -1 and (best is None or j < best[0]):
                best = (j, pre)
        if best is None:
            out.append(s[i:])
            return "".join(out), hits
        j, pre = best
        if s.count("「", 0, j) > s.count("」", 0, j):
            out.append(s[i:j + len(pre)])
            i = j + len(pre)
            continue
        rest = s[j + len(pre):j + len(pre) + maxlen]
        for k in range(len(rest), 0, -1):
            if rest[:k] in rels and not PATH_TAIL.match(s, j + len(pre) + k):
                out.append(s[i:j] + rels[rest[:k]])
                i, hits = j + len(pre) + k, hits + 1
                break
        else:
            out.append(s[i:j + len(pre)])
            i = j + len(pre)


def repoint_value(v, prefixes, rels, maxlen):
    if isinstance(v, str):
        return repoint_text(v, prefixes, rels, maxlen)
    if isinstance(v, list):
        pairs = [repoint_value(x, prefixes, rels, maxlen) for x in v]
        return [p[0] for p in pairs], sum(p[1] for p in pairs)
    if isinstance(v, dict):
        pairs = {k: repoint_value(x, prefixes, rels, maxlen) for k, x in v.items()}
        return {k: p[0] for k, p in pairs.items()}, sum(p[1] for p in pairs.values())
    return v, 0


def archive_citations(con, root, rels):
    """Return (kind, id, last change, fields, hits) updates for table kinds and unpointed hits by field."""
    if not rels:
        return [], {}
    prefixes, maxlen = archive_prefixes(root), max(len(r) for r in rels)
    ups, unpointed = [], {}
    for r in con.execute("SELECT record_id, kind, data, last_change_id FROM records ORDER BY record_id"):
        s = json.loads(r["data"])
        change, hits = {}, 0
        for k, v in s.items():
            nv, n = repoint_value(v, prefixes, rels, maxlen)
            if not n:
                continue
            if r["kind"] in TABLE_KINDS and k not in CITE_KEEP:
                change[k], hits = nv, hits + n
            elif not (r["kind"] == "task" and k in ("path", "source_path")):
                key = "%s.%s" % (r["kind"], k)
                unpointed[key] = unpointed.get(key, 0) + n
        if change:
            ups.append((r["kind"], r["record_id"], r["last_change_id"], change, hits))
    return ups, unpointed


def archive_map_body(con, report_id, root, entries):
    """Merge entries into the map record's {root: {rel: record id}} body; returns (record, body, merged)."""
    rec = get_record(con, report_id)
    allf = json.loads(rec["data"]["body"])["files"] if rec else {}
    merged = dict(allf.get(root, {}), **entries)
    allf[root] = dict(sorted(merged.items()))
    return rec, json.dumps({"files": allf}, ensure_ascii=False, indent=1, sort_keys=True) + "\n", merged


def archive_put_map(con, report_id, root, entries, actor):
    rec, body, merged = archive_map_body(con, report_id, root, entries)
    if rec is None and not entries:
        return merged
    title = "archive-files map: %s" % root
    if rec is None:
        write_changes(con, [("task", report_id, "add", {"body": body, "title": title, "status": "archived",
                                                        "date": now()[:10]})], actor, "archive-files map")
    elif rec["data"]["body"] != body:
        write_changes(con, [("task", report_id, "update", {"body": body, "title": title})], actor, "archive-files map")
    render_task(get_record(con, report_id), rec["data"]["body"] if rec else None)
    return merged


def archive_files(con, root, excludes, apply=False, stored_only=False, report_id=None, actor=None):
    """Classify, store and verify record-like files under root; delete verified files only with apply."""
    if apply and not report_id:
        raise SystemExit("refused: --apply needs --report-id")
    if report_id and not report_id.startswith("task-"):
        raise SystemExit("report id must start with task-")
    actor = actor or default_actor()
    root = os.path.abspath(root)
    files, skipped, excluded = archive_scan(root, excludes)
    archive_classify(con, files)
    by_top, failed, entries, deleted = {}, [], {}, []

    def bump(top, c, n=1):
        t = by_top.setdefault(top, dict.fromkeys(("A", "B", "conflict", "skipped", "excluded"), 0))
        t[c] += n
    for f in files:
        bump(f["top"], f["cls"])
        if f["cls"] == "conflict":
            failed.append({"path": f["src"], "reason": f["why"]})
    for s in skipped:
        bump(s["top"], "skipped", s.get("files", 1))
    for top, n in excluded.items():
        bump(top, "excluded", n)
    work = [f for f in files if f["cls"] == "A" or (f["cls"] == "B" and not stored_only)]
    for f in work:
        if apply:
            err = archive_store(con, f, actor)
        elif f["cls"] == "B":
            p = archive_payload(f)
            ok = json.loads(json.dumps(p, ensure_ascii=False, sort_keys=True))["body"].encode("utf-8") == f["raw"]
            err = None if ok else "body does not round-trip"
        else:
            err = None
        if err:
            failed.append({"path": f["src"], "reason": err})
        else:
            entries[f["rel"]] = f["rid"]
    rels = dict(entries)
    if apply:
        merged = archive_put_map(con, report_id, root, entries, actor)
        for f in work:
            if f["rel"] in entries:
                err = archive_unlink(f)
                if err:
                    failed.append({"path": f["src"], "reason": err})
                else:
                    deleted.append(f["src"])
        rels = {r: i for r, i in merged.items() if not os.path.lexists(os.path.join(root, r))}
    ups, unpointed = archive_citations(con, root, rels)
    if apply:
        kinds = {"task"}
        for kind, rid, lid, change, _ in ups:
            def same(rid=rid, lid=lid):
                row = con.execute("SELECT last_change_id FROM records WHERE record_id=?", (rid,)).fetchone()
                if row is None or row[0] != lid:
                    raise FileGuard("%s changed during the run" % rid)
            try:
                write_changes(con, [(kind, rid, "update", change)], actor, "archive-files: cite record ids", precheck=same)
            except FileGuard as e:
                failed.append({"record": rid, "reason": "%s; next: run again" % e})
                continue
            render_one(con, rid)
            kinds.add(kind)
        for k in sorted(kinds):
            render_kind_index(con, k)
    pick = lambda c: [f["src"] for f in files if f["cls"] == c][:5]
    size = lambda c: sum(len(f["raw"]) for f in files if f["cls"] == c)
    return {"root": root, "apply": apply, "already_stored_only": stored_only, "excludes": list(excludes),
            "totals": {c: sum(t[c] for t in by_top.values()) for c in ("A", "B", "conflict", "skipped", "excluded")},
            "bytes": {"A": size("A"), "B": size("B")}, "by_top": dict(sorted(by_top.items())),
            "samples": {"A": pick("A"), "B": pick("B")}, "verified": len(entries), "deleted": len(deleted),
            "failed": failed, "skipped": skipped,
            "citations": {"records": len(ups), "fields": sum(len(u[3]) for u in ups), "hits": sum(u[4] for u in ups),
                          "by_kind": {k: sum(1 for u in ups if u[0] == k) for k in sorted({u[0] for u in ups})}},
            "citations_not_repointed": unpointed, "report_id": report_id, "map": dict(sorted(entries.items()))}


def cmd_archive_files(con, a):
    rep = archive_files(con, a.root, a.exclude or [], a.apply, a.already_stored_only, a.report_id, a.actor)
    out_json(rep)
    if rep["failed"]:
        sys.exit(1)


def require_integrity(con, phase):
    result = [r[0] for r in con.execute("PRAGMA integrity_check")]
    if result != ["ok"]:
        raise ValueError("%s integrity_check: %s" % (phase, ", ".join(result)))


def check_history_backup(con, dest, report):
    def row_sha(row):
        return hashlib.sha256(repr(tuple(row)).encode("utf-8")).hexdigest()

    paths = [pathlib.Path(dest)] if dest else HOME.glob(db_path().name + ".bak-*")
    problems = []
    initial = report.copy()
    for path in paths:
        with ExitStack() as stack:
            try:
                if not path.is_file():
                    continue
                if path.samefile(db_path()):
                    raise ValueError("backup is the store itself")
                copy = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
                stack.callback(copy.close)
                require_integrity(copy, "backup")
                copy.execute("SELECT last_change_id FROM records LIMIT 1")
                cutoff = copy.execute("SELECT coalesce(max(id), 0) FROM changes").fetchone()[0]
            except (OSError, sqlite3.Error, ValueError) as exc:
                if report["cutoff_id"] is None:
                    report["backup"] = str(path)
                problems.append("%s: %s" % (path, exc))
                continue

            if cutoff != report["cutoff_id"]:
                if report["cutoff_id"] is not None:
                    con.execute("DELETE FROM temp.history_plan")
                report.update(initial, cutoff_id=cutoff, backup=str(path))
                plan_history_compaction(con, report, True)
            report["backup"] = str(path)
            if report["mismatches"]:
                return
            try:
                plan = con.execute("SELECT id FROM temp.history_plan ORDER BY id")
                while batch := plan.fetchmany(256):
                    ids = [row[0] for row in batch]
                    query = "SELECT * FROM changes WHERE id IN (%s) ORDER BY id" % ",".join("?" for _ in ids)
                    saved_rows = copy.execute(query, ids)
                    for original in con.execute(query, ids):
                        saved = saved_rows.fetchone()
                        if saved is None or saved[0] != original["id"]:
                            raise ValueError("backup missing %s change %s" % (original["record_id"], original["id"]))
                        original_sha, saved_sha = row_sha(original), row_sha(saved)
                        if original_sha != saved_sha:
                            raise ValueError("backup mismatch for %s change %s: store %s, backup %s" %
                                             (original["record_id"], original["id"], original_sha, saved_sha))
                return
            except (sqlite3.Error, ValueError) as exc:
                problems.append("%s: %s" % (path, exc))
    raise ValueError("backup covering planned changes required (%s); run records.py backup DEST and pass --backup DEST" %
                     ("; ".join(problems) or "no matching file"))


def version_sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()


def plan_history_compaction(con, report, apply):
    rows = con.execute("SELECT * FROM changes ORDER BY record_id, id")
    for rid, changes in itertools.groupby(rows, key=lambda row: row["record_id"]):
        report["records_scanned"] += 1
        original, candidate, chains = {}, {}, {}
        def length(field):
            last = chains.get(field)
            return last[1] if last and pos - last[0] <= FULL_EVERY else None

        for pos, ch in enumerate(changes):
            raw = ch["payload"]
            stored = json.loads(raw)
            report["whole_copy_fields"] += sum(isinstance(v, str) and len(v) >= DELTA_MIN_CHARS
                                               and bool(DELTA_FIELD.match(k)) for k, v in stored.items())
            previous = original
            original, payload = reconstruct_version(dict(previous), ch)

            encoded, replacement = stored, raw
            if apply and ch["id"] > report["cutoff_id"]:
                report["skipped_newer_rows"] += 1
            else:
                encoded = encode_change(ch["op"], payload, previous, length)
                replacement = raw if encoded == stored else json.dumps(encoded, ensure_ascii=False, sort_keys=True)
                # A legacy row with custom JSON spacing is rendered verbatim in its history table.
                if DELTA_KEY not in stored and replacement != raw and raw != json.dumps(payload, ensure_ascii=False, sort_keys=True):
                    encoded, replacement = stored, raw
            for field in payload:
                chains[field] = (pos, encoded.get(DELTA_KEY, {}).get(field, {}).get("k", 0))

            candidate, logical = reconstruct_version(candidate, dict(ch, payload=replacement))
            expected, actual = version_sha(original), version_sha(candidate)
            if logical != payload:
                expected, actual = version_sha(payload), version_sha(logical)
            report["versions_verified"] += 1
            report["bytes_before"] += len(raw.encode())
            report["bytes_after"] += len(replacement.encode())
            if expected != actual:
                candidate = dict(original)
                report["mismatches"] += 1
                report["details"].append({"record_id": rid, "change_id": ch["id"],
                                          "original_sha256": expected, "candidate_sha256": actual})
            elif raw != replacement:
                if apply:
                    con.execute("INSERT INTO temp.history_plan VALUES(?,?)", (ch["id"], replacement))
                report["planned_rows"] += 1


def cmd_history_compact(con, a):
    report = dict(records_scanned=0, whole_copy_fields=0, bytes_before=0, bytes_after=0,
                  versions_verified=0, mismatches=0, details=[], backup=a.backup, cutoff_id=None,
                  planned_rows=0, skipped_newer_rows=0, outcome="dry-run")
    try:
        con.execute("BEGIN EXCLUSIVE" if a.apply else "BEGIN")
        require_integrity(con, "before compaction")
        if a.apply:
            con.execute("CREATE TEMP TABLE history_plan(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            check_history_backup(con, a.backup, report)
        else:
            plan_history_compaction(con, report, False)
        if report["mismatches"]:
            raise ValueError("version mismatch")
        if a.apply:
            con.execute("UPDATE changes SET payload=(SELECT payload FROM temp.history_plan WHERE id=changes.id) "
                        "WHERE id IN (SELECT id FROM temp.history_plan)")
            require_integrity(con, "before commit")
        con.commit()
        if a.apply:
            report["outcome"] = "applied"
            try:
                con.execute("VACUUM")
                require_integrity(con, "after VACUUM")
            except (ValueError, sqlite3.Error) as exc:
                report["maintenance_error"] = str(exc)
                raise SystemExit(1)
    except (ValueError, sqlite3.Error) as exc:
        report["outcome"] = "refused: %s" % exc
        raise SystemExit(1)
    finally:
        if con.in_transaction:
            con.rollback()
        out_json(report)


def cmd_backup(con, a):
    dest = pathlib.Path(a.dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = tempfile.mkdtemp(dir=str(dest.parent), prefix=".tmp-backup-")
    loose = "refused: the filesystem for %s does not keep files private (group or other bits set)" % dest
    try:
        if os.stat(stage).st_mode & 0o077:
            raise SystemExit(loose)
        tmp = os.path.join(stage, "backup.sqlite3")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        bad = os.fstat(fd).st_mode & 0o077
        os.close(fd)
        if bad:
            raise SystemExit(loose)
        out = sqlite3.connect(tmp)
        try:
            con.backup(out)
            check = out.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            out.close()
        if check != "ok":
            raise SystemExit("backup %s failed integrity_check: %s" % (dest, check))
        try:
            link_no_replace(tmp, str(dest))
        except FileExistsError:
            raise SystemExit("refused: %s exists" % dest)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    out_json({"backup": str(dest), "bytes": dest.stat().st_size, "integrity_check": check})


CLOSURE_RULE = (
    "deferred closure rule (add and update): moving a record into status done needs non-empty closed_file_line and\n"
    "closed_test (on the record or set in the same call; closed_test may be 'n/a: <reason>', reason >= 12 chars);\n"
    "status superseded or obsolete needs closed_reason. Refused writes change nothing. Records already done are not checked.\n"
    "deferred closed sets (add, update, query, import): status is one of the 11 values below and priority is P0-P3 or absent;\n"
    "any other literal is refused. Known aliases are stored canonical: accepted, deferred, in_progress, in-progress,\n"
    "investigating -> open; resolved, closed, implemented, implemented-local, delivered, gone, decided, obsolete-premise ->\n"
    "closure-pending; p0-p3 and priority:p0-p3 -> P0-P3; none, unset or empty removes the priority.\n"
    "  statuses: " + DEFERRED_ALLOWED + "\n"
    "  closure-pending is not closed: close it with status=done (closed_file_line, closed_test) or superseded|obsolete (closed_reason).\n"
    "RECORDS_HOME points the tool at another store directory (smoke tests)."
)


def connect_reader():
    """The store for a command that only reads; read-write without create because a read-only open of a WAL file fails while its -shm file is absent.

    query_only refuses statements that write; closing the last connection can still checkpoint what a writer left in the WAL."""
    if not db_path().exists():
        raise SystemExit("no store at %s; nothing to read" % db_path())
    con = sqlite3.connect(db_path().resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=BUSY_MS / 1000)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=%d" % BUSY_MS)
    con.execute("PRAGMA query_only=ON")
    return con


def search_tool():
    """The search module, loaded only by the commands that need it so that every other command stays independent of it."""
    import records_search
    records_search.R = sys.modules[__name__]
    return records_search


def build_parser():
    p = argparse.ArgumentParser(prog="records.py", description="Local records store (acceptance, ruling, copy, deferred, memory, task).")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--actor", help="defaults to $RECORDS_ACTOR or the login user")
        sp.add_argument("--reason")

    s = sub.add_parser("add", help="add a record (deferred: status done needs closed_file_line and closed_test)",
                       epilog=CLOSURE_RULE, formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("kind", choices=KINDS)
    s.add_argument("--id", help="record id with kind prefix acc-/rul-/copy-/dfr-; generated when omitted")
    s.add_argument("--set", action="append", metavar="KEY=VALUE")
    s.add_argument("--json", help="JSON object of fields")
    common(s)
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("update", help="change fields of a record (KEY= removes the key)", epilog=CLOSURE_RULE,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("id")
    s.add_argument("--set", action="append", metavar="KEY=VALUE")
    s.add_argument("--json")
    common(s)
    s.set_defaults(fn=cmd_update)

    s = sub.add_parser("decide", help="record the Owner's 批准 or 退回")
    s.add_argument("id")
    s.add_argument("decision", choices=DECISIONS)
    s.add_argument("--comment", default="")
    common(s)
    s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("get", help="print one record as JSON")
    s.add_argument("id")
    s.add_argument("--at", type=int, help="the record as it stood after this change id")
    s.set_defaults(fn=cmd_get)

    s = sub.add_parser("query", help="list records (tab table by default)", epilog=CLOSURE_RULE,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--project")
    s.add_argument("--status")
    s.add_argument("--decision")
    s.add_argument("--since", help="date >= YYYY-MM-DD")
    s.add_argument("--until", help="date <= YYYY-MM-DD")
    s.add_argument("--text", help="substring match over all fields")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--fields", help="comma-separated fields to show")
    s.add_argument("--width", type=int, default=100, help="max chars per text column")
    s.add_argument("--json", dest="json_out", action="store_true")
    s.set_defaults(fn=cmd_query)

    s = sub.add_parser("history", help="all changes of a record")
    s.add_argument("id")
    s.set_defaults(fn=cmd_history)

    s = sub.add_parser("render", help="regenerate Markdown files")
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--id")
    s.set_defaults(fn=cmd_render)

    s = sub.add_parser("check", help="integrity: records derive from changes; files match the database")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("normalise", help="rewrite deferred statuses and priorities into the closed sets", epilog=CLOSURE_RULE,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    s.add_argument("--project", action="append", help="repeatable; 'none' selects records without a project; default all")
    common(s)
    s.set_defaults(fn=cmd_normalise)

    s = sub.add_parser("rebuild", help="rebuild the records table from changes and re-render everything")
    s.set_defaults(fn=cmd_rebuild)

    def slug_arg(sp):
        sp.add_argument("--slug", default=os.environ.get("RECORDS_MEMORY_SLUG") or DEFAULT_SLUG,
                        help="project path, or slug with or without its leading - (write --slug=-X…); default $RECORDS_MEMORY_SLUG or the workspace")

    s = sub.add_parser("memory-add", help="add a memory file and its index line")
    s.add_argument("file", help="file name, e.g. feedback-x.md")
    slug_arg(s)
    s.add_argument("--name", help="frontmatter name (default: file stem)")
    s.add_argument("--description", required=True)
    s.add_argument("--type", required=True, help="user, feedback, project or reference")
    s.add_argument("--body-file", required=True, help="body text file, or - for stdin")
    s.add_argument("--label", help="index link label (default: name)")
    s.add_argument("--hook", help="ignored: MEMORY.md shows the description after the link")
    s.add_argument("--line", type=int, help="insert the index line before this 1-based line (default: append)")
    s.add_argument("--no-index", action="store_true", help="store as unlisted, without an index line")
    s.add_argument("--source", help=SOURCE_FORMS + "; default actor:<RECORDS_ACTOR>")
    s.add_argument("--priority", type=int, help="index entry priority, lower first (default %d)" % DEFAULT_PRIORITY)
    common(s)
    s.set_defaults(fn=cmd_memory_add)

    s = sub.add_parser("memory-update", help="change a memory's body, description, name or type")
    s.add_argument("file")
    slug_arg(s)
    s.add_argument("--name")
    s.add_argument("--description")
    s.add_argument("--type")
    s.add_argument("--body-file", help="new body text file, or - for stdin")
    s.add_argument("--source", help=SOURCE_FORMS)
    s.add_argument("--priority", type=int, help="priority of the index entry that links this file")
    s.add_argument("--label", help="link label of the index entry that links this file")
    s.add_argument("--keep-description", action="store_true", help="allow a new body under the current description")
    common(s)
    s.set_defaults(fn=cmd_memory_update)

    s = sub.add_parser("memory-confirm", help="record that a memory is still true today, without changing it")
    s.add_argument("file")
    slug_arg(s)
    common(s)
    s.set_defaults(fn=cmd_memory_confirm)

    s = sub.add_parser("memory-stale", help="list index-linked memories not confirmed within --days, oldest first")
    slug_arg(s)
    s.add_argument("--days", type=int, default=STALE_DAYS)
    s.set_defaults(fn=cmd_memory_stale)

    s = sub.add_parser("memory-backfill", help="one-time: legacy source, last_confirmed and mapped index priorities")
    s.add_argument("--dry-run", action="store_true")
    common(s)
    s.set_defaults(fn=cmd_memory_backfill)

    s = sub.add_parser("memory-delete", help="remove a memory file and its index links (kept in history); "
                       "MEMORY.md retires a slug that has no live memories, so nothing renders for it")
    s.add_argument("file")
    slug_arg(s)
    s.add_argument("--archive", action="store_true", help="mark archived instead of deleted")
    common(s)
    s.set_defaults(fn=cmd_memory_delete)

    s = sub.add_parser("memory-restore", help="bring an archived or deleted memory back (unlisted, or active when indexed)")
    s.add_argument("file")
    slug_arg(s)
    common(s)
    s.set_defaults(fn=cmd_memory_restore)

    s = sub.add_parser("memory-index", help="list, check or edit MEMORY.md entries; N is the stored position from --list, "
                       "the file order is computed by priority then last_confirmed")
    slug_arg(s)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true")
    g.add_argument("--check", action="store_true", help="print lines, bytes and budget; exit 1 when over")
    g.add_argument("--set", type=int, metavar="N", help="replace line N")
    g.add_argument("--insert", type=int, metavar="N", help="insert before line N")
    g.add_argument("--append", action="store_true", help="add after the last line")
    g.add_argument("--remove", type=int, metavar="N", help="delete line N")
    g.add_argument("--normalize", action="store_true", help="store one link per line and drop stored hook text")
    s.add_argument("--text", help="the new line")
    s.add_argument("--text-file", help="file holding the new line, or - for stdin")
    s.add_argument("--priority", type=int, help="entry priority for --set, --insert or --append")
    common(s)
    s.set_defaults(fn=cmd_memory_index)

    s = sub.add_parser("memory-adopt", help="take a memory file written outside these commands into the store")
    s.add_argument("file")
    slug_arg(s)
    s.add_argument("--source", help=SOURCE_FORMS + "; default actor:<RECORDS_ACTOR> for a new note")
    common(s)
    s.set_defaults(fn=cmd_memory_adopt)

    s = sub.add_parser("import-memory", help="import memory directories, verify the round trip, then render them")
    s.add_argument("--slug", action="append", help="limit to these slugs (repeatable); default: every non-empty directory")
    s.add_argument("--dry-run", action="store_true")
    common(s)
    s.set_defaults(fn=cmd_import_memory)

    def task_args(sp):
        sp.add_argument("--id", help="task-… id (default task-<repo>-<task> or generated)")
        sp.add_argument("--repo")
        sp.add_argument("--task")
        sp.add_argument("--project")

    s = sub.add_parser("task-add", help="add a task spec or brief and render it read-only")
    task_args(s)
    s.add_argument("--path", help="render target (default records/task/<id>.md)")
    s.add_argument("--body-file", required=True, help="body text file, or - for stdin")
    common(s)
    s.set_defaults(fn=cmd_task_add)

    s = sub.add_parser("task-update", help="replace a task body, or fill text in it")
    s.add_argument("id")
    s.add_argument("--body-file", help="new body text file, or - for stdin")
    s.add_argument("--replace", nargs=2, action="append", metavar=("OLD", "NEW"), help="replace the first OLD with NEW (repeatable)")
    common(s)
    s.set_defaults(fn=cmd_task_update)

    s = sub.add_parser("import-task", help="store an existing task file and switch it to rendered output")
    s.add_argument("path")
    task_args(s)
    common(s)
    s.set_defaults(fn=cmd_import_task)

    s = sub.add_parser("archive-files", help="store .txt/.md files under ROOT as task records; --apply deletes verified files")
    s.add_argument("root")
    s.add_argument("--exclude", action="append", metavar="GLOB", help="path glob relative to ROOT, e.g. codex-local/** (repeatable)")
    s.add_argument("--already-stored-only", action="store_true", help="process only files a record already holds")
    s.add_argument("--apply", action="store_true", help="write the store and delete verified files; default writes nothing")
    s.add_argument("--report-id", help="task id of the path-to-record map (required with --apply)")
    common(s)
    s.set_defaults(fn=cmd_archive_files)

    s = sub.add_parser("task-close-merged", help="close open task records whose Codex run branch landed through a merged PR; "
                       "default is a dry run")
    s.add_argument("--apply", action="store_true", help="write the closes; default writes nothing")
    s.add_argument("--since", type=int, metavar="DAYS", help="only task records dated within DAYS days")
    s.add_argument("--pr", type=int, action="append", help="only runs whose branch is the head of this PR (repeatable)")
    s.add_argument("--repo", help="Codex repo key from local-agents-run.repos.json (default: all)")
    common(s)
    s.set_defaults(fn=cmd_task_close_merged)

    s = sub.add_parser("task-archive-stale", help="archive open task records older than N days with no Codex run and no PR; default is a dry run")
    s.add_argument("--apply", action="store_true", help="write the archives; default writes nothing")
    s.add_argument("--older-than", type=int, default=14, metavar="DAYS", help="record date older than DAYS days (default 14)")
    common(s)
    s.set_defaults(fn=cmd_task_archive_stale)

    s = sub.add_parser("queue-compact", help="cut [done] queue lines to their newest timed note; older notes move to ID-history")
    s.add_argument("id")
    s.add_argument("--apply", action="store_true", help="write the queue and history records; default writes nothing")
    common(s)
    s.set_defaults(fn=cmd_queue_compact)

    s = sub.add_parser("queue-archive", help="move [done] queue lines unchanged for --age-hours and not waited on to ID-archive, verbatim")
    s.add_argument("id")
    s.add_argument("--apply", action="store_true", help="write the queue and archive records; default writes nothing")
    s.add_argument("--age-hours", type=float, default=ARCHIVE_AGE_HOURS, help="hours a line must stay unchanged (default %d)" % ARCHIVE_AGE_HOURS)
    common(s)
    s.set_defaults(fn=cmd_queue_archive)

    s = sub.add_parser("deferred-candidates", help="flag open deferred records that code evidence suggests are finished; "
                       "writes only the JSON file")
    s.add_argument("--out", required=True, help="JSON file to write")
    s.set_defaults(fn=cmd_deferred_candidates)

    s = sub.add_parser("history-compact", help="verify and estimate historical text compression")
    s.add_argument("--apply", action="store_true", help="rewrite verified history and vacuum the store")
    s.add_argument("--backup", help="records.py backup destination; defaults to records.sqlite3.bak-* beside the store")
    s.set_defaults(fn=cmd_history_compact)

    s = sub.add_parser("backup", help="write a consistent copy of the store with the SQLite backup API")
    s.add_argument("dest")
    s.set_defaults(fn=cmd_backup)

    s = sub.add_parser("import", help="one-time import of existing records")
    s.add_argument("source", choices=("acceptance", "rulings", "copy", "deferred-survey"))
    s.add_argument("--path", help="ledger file, memory dir, or saved comments JSON")
    s.add_argument("--reconcile", help="acceptance only: reconcile ledger path")
    s.add_argument("--dry-run", action="store_true")
    common(s)
    s.set_defaults(fn=cmd_import)
    def search_command(name, help_text, fn):
        s = sub.add_parser(name, help=help_text)
        s.set_defaults(fn=lambda con, a: getattr(search_tool(), fn)(con, a), read_only=True)
        return s

    s = search_command("search", "full-text search over every record, archived ones included, best match first; "
                       "terms are substrings, all must occur in the record", "cmd_search")
    s.add_argument("terms", nargs="+", help="quote a phrase to search it as one term; at least 2 characters each")
    s.add_argument("--kind", choices=KINDS)
    for flag in ("--project", "--status", "--decision"):
        s.add_argument(flag)
    s.add_argument("--since", help="date >= YYYY-MM-DD")
    s.add_argument("--until", help="date <= YYYY-MM-DD")
    s.add_argument("--history", action="store_true", help="also search text that later changes removed; hits show @CHANGE for read --at")
    s.add_argument("--any", action="store_true", help="records that hold any of the terms")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--json", dest="json_out", action="store_true")

    s = search_command("read", "print a window of numbered lines from one field of a record", "cmd_read")
    s.add_argument("id")
    s.add_argument("--field", help="default: body, else the longest field")
    s.add_argument("--line", type=int, default=1)
    s.add_argument("--lines", type=int, default=40)
    s.add_argument("--at", type=int, help="the record as it was after this change id")

    s = search_command("sql", "one read-only SQL statement over the store, its archive and the search indexes; "
                       "without a statement it prints the tables", "cmd_sql")
    s.add_argument("query", nargs="?")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--width", type=int, default=300, help="max chars per text column")
    s.add_argument("--json", dest="json_out", action="store_true")

    s = search_command("log-search", "full-text search over the raw Claude Code session transcripts", "cmd_log_search")
    s.add_argument("terms", nargs="+")
    s.add_argument("--project", help="substring of the project folder name")
    s.add_argument("--session", help="session id or its beginning")
    s.add_argument("--role", choices=("user", "assistant"))
    s.add_argument("--block", choices=("text", "tool_use"))
    s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--until", help="YYYY-MM-DD")
    s.add_argument("--subagents", action="store_true", help="also search subagent transcripts")
    s.add_argument("--any", action="store_true")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--sync-seconds", type=float, default=20, help="longest catch-up before searching")
    s.add_argument("--json", dest="json_out", action="store_true")

    s = search_command("log-read", "print transcript turns around a line, tool results included", "cmd_log_read")
    s.add_argument("session", help="SESSION or SESSION/AGENT as log-search prints it")
    s.add_argument("--line", type=int, required=True)
    s.add_argument("--around", type=int, default=6, help="lines before and after")
    s.add_argument("--width", type=int, default=2000, help="max characters per block")

    s = search_command("index-sync", "bring the search indexes up to date; they are derived and can be deleted", "cmd_index_sync")
    s.add_argument("--records", action="store_true", help="only the records index")
    s.add_argument("--logs", action="store_true", help="only the transcripts index")
    s.add_argument("--rebuild", action="store_true")
    s.add_argument("--jobs", type=int, default=1, help="processes that parse transcripts")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    dry = getattr(a, "dry_run", False) or (hasattr(a, "apply") and not a.apply)
    if a.fn == cmd_history_compact and a.apply:
        if not db_path().exists():
            raise SystemExit("no store at %s; nothing to compact" % db_path())
        private_store(create=False)
        con = sqlite3.connect(db_path().resolve().as_uri() + "?mode=rw", uri=True,
                              isolation_level=None, timeout=BUSY_MS / 1000)
        con.row_factory = sqlite3.Row
    elif getattr(a, "read_only", False):
        con = connect_reader()
    else:
        con = connect(readonly=dry)
    try:
        a.fn(con, a)
    finally:
        con.close()


if __name__ == "__main__":
    main()
