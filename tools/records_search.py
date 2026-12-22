"""Derived, disposable search indexes over the records store and the Claude Code session transcripts.

The sources stay the only truth: the `changes` tables (live and archive store) and the transcript .jsonl files.
Both index files can be deleted at any time; the next search or `records.py index-sync` builds them again.
Entry point: records.py search | read | sql | log-search | log-read | index-sync."""
import collections
import hashlib
import json
import os
import pathlib
import re
import signal
import sqlite3
import sys
import time

R = None  # the records.py module, set by its search_tool()

RECORDS_INDEX = "records-index.sqlite3"
LOGS_INDEX = "transcripts-index.sqlite3"
# Raise a version when a table or the indexed text changes; an index with another version is built again.
VERSIONS = {RECORDS_INDEX: "2", LOGS_INDEX: "1"}
# Plain configuration, none of it decides behaviour beyond output size and speed.
PASSAGE_CHARS = 1500   # a passage closes at the first line end after this many characters
PASSAGE_OVERLAP = 80   # characters repeated when one long line is cut into several passages
CONTEXT_CHARS = 200    # characters of the same line kept on each side of a changed place in the history
TOOL_VALUE_CHARS = 2000  # characters of each tool input value that are indexed
SNIPPET_CHARS = 160
SQL_SECONDS = float(os.environ.get("RECORDS_SQL_SECONDS") or 20)
VARIANTS_PER_QUERY = 200
FTS_BUFFER_BYTES = 32 << 20  # new index entries held in memory before they are written
INLINE_BUILD_CHANGES = 5000  # a search builds an absent index itself only for a store up to this many changes
MARK_BYTES = 1024      # bytes hashed at the head and at the indexed end of a transcript to notice that it was rewritten
END = "\n\n"  # closes every indexed text, so a two-character word at its end still starts a trigram

RECORDS_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE record(record_id TEXT PRIMARY KEY, kind TEXT, project TEXT, status TEXT, decision TEXT, date TEXT,
                    label TEXT, updated_at TEXT, last_change_id INTEGER, state TEXT NOT NULL);
CREATE TABLE passage(id INTEGER PRIMARY KEY, record_id TEXT NOT NULL, change_id INTEGER, at TEXT, field TEXT,
                     line INTEGER, text TEXT NOT NULL);
CREATE TABLE missing(change_id INTEGER PRIMARY KEY);
CREATE INDEX passage_record ON passage(record_id, change_id);
CREATE VIRTUAL TABLE passage_fts USING fts5(text, content='', contentless_delete=1, tokenize='trigram');
CREATE VIRTUAL TABLE passage_vocab USING fts5vocab(passage_fts, 'row');
"""
LOGS_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE file(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, project TEXT, session_id TEXT, agent TEXT,
                  offset INTEGER NOT NULL DEFAULT 0, lines INTEGER NOT NULL DEFAULT 0, first_at TEXT, last_at TEXT,
                  size INTEGER, mtime_ns INTEGER, marks TEXT);
CREATE INDEX file_session ON file(session_id);
CREATE TABLE turn(id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, line INTEGER NOT NULL, offset INTEGER NOT NULL,
                  length INTEGER NOT NULL, at TEXT, role TEXT, block TEXT);
CREATE INDEX turn_file ON turn(file_id, line);
CREATE VIRTUAL TABLE turn_fts USING fts5(text, content='', contentless_delete=1, tokenize='trigram');
CREATE VIRTUAL TABLE turn_vocab USING fts5vocab(turn_fts, 'row');
"""


# ---------------------------------------------------------------- index files

def open_index(name, schema):
    """Open an index file read-write, owner-only, creating it, or emptying it when its version differs.

    A file that is not one of these indexes, or a link to another file, is refused: emptying it could destroy a source."""
    path = R.HOME / name
    if path.is_symlink():
        raise SystemExit("refused: %s is a link; an index must be a file of its own" % path)
    R.HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    private_files(name)
    con = sqlite3.connect(str(path), timeout=R.BUSY_MS / 1000, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=%d" % R.BUSY_MS)
    check_identity(con, path, schema)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA cache_size=-131072")
    if stored_version(con) != VERSIONS[name]:
        con.execute("BEGIN IMMEDIATE")
        try:
            if stored_version(con) != VERSIONS[name]:
                reset(con, schema)
                set_meta(con, "version", VERSIONS[name])
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    private_files(name)
    return con


def private_files(name):
    """Make the store directory and an index owner-only; exit when a mode stays open, as private_store does for the store."""
    for p in (R.HOME, *(pathlib.Path(str(R.HOME / name) + x) for x in ("", "-wal", "-shm"))):
        R.drop_group_other(p)
        try:
            mode = os.stat(str(p)).st_mode
        except FileNotFoundError:
            continue
        if mode & 0o077:
            raise SystemExit("%s is readable by group or other and cannot be made private; fix its owner or mode" % p)


def check_identity(con, path, schema):
    """Refuse a database that holds tables but is not this index."""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    own = set(re.findall(r"CREATE (?:VIRTUAL )?TABLE (\w+)", schema))
    foreign = {t for t in tables if t not in own and not re.match(r"(?:passage|turn)_fts_", t)}
    if tables and (foreign or stored_version(con) is None):
        raise SystemExit("refused: %s is not a search index; move it away" % path)


def stored_version(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
        return None
    row = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
    return row[0] if row else None


def reset(con, schema):
    """Drop every table of an index and create it empty but for its version, inside the caller's transaction."""
    version = stored_version(con)
    for pattern in ("%_vocab", "%_fts", "%"):
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE ? AND name NOT LIKE 'sqlite_%'",
                             (pattern,)).fetchall():
            con.execute('DROP TABLE IF EXISTS "%s"' % r[0])
    for stmt in schema.split(";\n"):
        if stmt.strip():
            con.execute(stmt)
    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%_fts'").fetchall():
        con.execute('INSERT INTO "%s"("%s", rank) VALUES(\'hashsize\', %d)' % (r[0], r[0], FTS_BUFFER_BYTES))
    if version is not None:
        set_meta(con, "version", version)


def meta_int(con, key):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else 0


def set_meta(con, key, value):
    con.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


# ---------------------------------------------------------------- text

def flatten(value, name=""):
    """Yield (field, text) for every scalar of a record state or payload; nested keys join with dots."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from flatten(v, "%s.%s" % (name, k) if name else str(k))
    elif isinstance(value, list):
        if all(not isinstance(x, (dict, list)) for x in value):
            yield name, "\n".join(str(x) for x in value if x is not None)
        else:
            for x in value:
                yield from flatten(x, name)
    elif value is not None and not isinstance(value, bool):
        yield name, str(value)


def fields_of(value):
    """{field: text} of a record state or payload; the entries of a list of objects join into one text per field."""
    out = {}
    for k, v in flatten(value):
        out.setdefault(k, []).append(v)
    return {k: "\n".join(v) for k, v in out.items()}


def passages(text):
    """Yield (first line number, text) pieces of about PASSAGE_CHARS, cut at line ends where lines allow it."""
    buf, size, start = [], 0, 1
    for n, line in enumerate(text.split("\n"), 1):
        if len(line) > 2 * PASSAGE_CHARS:
            if buf:
                yield start, "\n".join(buf)
                buf, size = [], 0
            for i in range(0, len(line), PASSAGE_CHARS):
                yield n, line[max(0, i - PASSAGE_OVERLAP):i + PASSAGE_CHARS]
            start = n + 1
            continue
        if not buf:
            start = n
        buf.append(line)
        size += len(line) + 1
        if size >= PASSAGE_CHARS:
            yield start, "\n".join(buf)
            buf, size = [], 0
    if any(buf):
        yield start, "\n".join(buf)


def added_text(old, new):
    """[(line number in new, text)] for every place where new differs from old, with up to CONTEXT_CHARS of its line on both sides."""
    if old is None:
        return [(1, new)]
    spans, at = [], 0
    for op in R.text_delta(old, new):
        if isinstance(op, int) and op > 0:
            at += op
            continue
        end = at + (len(op) if isinstance(op, str) else 0)  # a removal joins the text around it, which can form a new word
        lo = max(new.rfind("\n", 0, at) + 1, at - CONTEXT_CHARS)
        eol = new.find("\n", end)
        hi = min(len(new) if eol < 0 else eol, end + CONTEXT_CHARS)
        if spans and lo <= spans[-1][1]:
            spans[-1][1] = max(hi, spans[-1][1])
        else:
            spans.append([lo, hi])
        at = end
    out, line, pos = [], 1, 0
    for lo, hi in spans:
        line += new.count("\n", pos, lo)
        pos = lo
        out.append((line, new[lo:hi]))
    return out


def clean(text):
    """Text that SQLite and the terminal accept: half a surrogate pair becomes a question mark."""
    return text.encode("utf-8", "replace").decode("utf-8")


def masked(value):
    """A JSON value with every string and key masked."""
    if isinstance(value, dict):
        return {redact(str(k)): masked(v) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(v) for v in value]
    return redact(value) if isinstance(value, str) else value


def say(text, file=None):
    """Print one line or block, masked; every line this module prints goes through here or through masked()."""
    print(redact(text), file=file or sys.stdout)


def redact(text):
    """Mask credentials. Without the lookbehind of SECRET_RE, whose left edge is lost in escaped text such as \\nghp_…"""
    return re.sub(R.SECRET_RE.pattern.replace("(?<![A-Za-z0-9])", "", 1), "[redacted]", clean(text))


# ---------------------------------------------------------------- records index

class NeedsBuild(SystemExit):
    """The records index is absent and too long to build while a command waits."""


class RecordsIndex:
    def __init__(self, con):
        self.live, self.con = con, open_index(RECORDS_INDEX, RECORDS_SCHEMA)

    def put_passages(self, rid, change_id, at, field, text, first=1):
        """Index one field; the keys below the top level are content too (interface strings, record ids) and lead its text."""
        keys = field.partition(".")[2]
        for line, piece in passages(redact(keys + ": " + text if keys else text)):
            if not piece.strip():
                continue
            c = self.con.execute("INSERT INTO passage(record_id,change_id,at,field,line,text) VALUES(?,?,?,?,?,?)",
                                 (rid, change_id, at, clean(field), first + line - 1, piece))
            self.con.execute("INSERT INTO passage_fts(rowid,text) VALUES(?,?)", (c.lastrowid, piece + END))

    def put_history(self, rid, ch, payload, before):
        old = fields_of(before)
        for field, text in fields_of(payload).items():
            if text != old.get(field):
                for line, piece in added_text(old.get(field), text):
                    self.put_passages(rid, ch["id"], ch["at"], field, piece, line)

    def put_current(self, rid, kind, state, ch):
        """Replace the passages of the record's present state; they carry a NULL change_id."""
        old = [r[0] for r in self.con.execute("SELECT id FROM passage WHERE record_id=? AND change_id IS NULL", (rid,))]
        self.con.executemany("DELETE FROM passage_fts WHERE rowid=?", ((i,) for i in old))
        self.con.execute("DELETE FROM passage WHERE record_id=? AND change_id IS NULL", (rid,))
        self.put_passages(rid, None, ch["at"], "record_id", rid)
        for field, text in fields_of(state).items():
            self.put_passages(rid, None, ch["at"], field, text)
        label = str(state.get(R.LABEL_FIELD[kind]) or state.get("title") or state.get("summary") or "")
        self.con.execute("INSERT OR REPLACE INTO record VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (rid, kind, state.get("project"), state.get("status"), state.get("decision", "pending"),
                          state.get("date"), clean(" ".join(label.split())[:300]), ch["at"], ch["id"],
                          json.dumps(state, ensure_ascii=False, sort_keys=True)))

    def look_up(self, ids):
        """{change id: row} for the ids found in either store."""
        out = {}
        for i in ids:
            for con in (R_archive(), self.live):
                row = con.execute("SELECT * FROM changes WHERE id=?", (i,)).fetchall() if con else []
                if row:
                    out[i] = row[0]
                    break
        return out

    def new_changes(self, since):
        """(changes after `since` grouped by record, the newest change id given out by the live store)."""
        self.live.execute("BEGIN")
        try:
            row = self.live.execute("SELECT seq FROM sqlite_sequence WHERE name='changes'").fetchone()
            top = row[0] if row else 0
            rows = {r["id"]: r for r in self.live.execute("SELECT * FROM changes WHERE id>? AND id<=?", (since, top))} if since else {}
            rids = [] if since else [r[0] for r in self.live.execute("SELECT DISTINCT record_id FROM changes")]
        finally:
            self.live.execute("COMMIT")
        arch = R_archive()
        if arch and since:
            rows.update((r["id"], r) for r in arch.execute("SELECT * FROM changes WHERE id>? AND id<=?", (since, top)).fetchall())
        elif arch:
            rids += [r[0] for r in arch.execute("SELECT DISTINCT record_id FROM changes").fetchall()]
        groups = collections.OrderedDict((rid, []) for rid in dict.fromkeys(rids))
        for i in sorted(rows):
            groups.setdefault(rows[i]["record_id"], []).append(rows[i])
        return groups, top

    def versions(self, rid, rows):
        """[(change, payload, state)] for new rows on top of the indexed state, or for the whole record when that cannot be done."""
        cur = self.con.execute("SELECT state, last_change_id FROM record WHERE record_id=?", (rid,)).fetchone()
        done, state, out = (cur["last_change_id"], json.loads(cur["state"]), []) if cur else (0, {}, [])
        if rows and (cur or rows[0]["op"] == "add"):
            try:
                for ch in rows:
                    if ch["id"] > done:
                        state, payload = R.reconstruct_version(dict(state), ch)
                        out.append((ch, payload, state))
                return out
            except ValueError:
                pass  # a diff on a base this index does not hold
        self.forget(rid)
        return list(R.record_versions(self.live, rid))

    def forget(self, rid):
        self.con.execute("DELETE FROM passage_fts WHERE rowid IN (SELECT id FROM passage WHERE record_id=?)", (rid,))
        self.con.execute("DELETE FROM passage WHERE record_id=?", (rid,))
        self.con.execute("DELETE FROM record WHERE record_id=?", (rid,))

    def index_record(self, rid, rows, top):
        """Index the new changes of one record; returns the ids that were read."""
        old = self.con.execute("SELECT state FROM record WHERE record_id=?", (rid,)).fetchone()
        try:
            versions = self.versions(rid, rows)
        except ValueError as e:  # the store's own `check` reports it too; the present state is still searchable
            say("note: history of %s is not searchable: %s" % (rid, e), file=sys.stderr)
            self.forget(rid)
            rec = R.get_record(self.live, rid)
            if rec:
                self.put_current(rid, rec["kind"], rec["data"], {"at": rec["updated_at"], "id": rec["last_change_id"]})
            return {r[0] for con in (R_archive(), self.live) if con
                    for r in con.execute("SELECT id FROM changes WHERE record_id=?", (rid,)).fetchall()}
        kept = self.con.execute("SELECT 1 FROM record WHERE record_id=?", (rid,)).fetchone()
        before, last, seen = json.loads(old[0]) if old and kept else {}, None, set()
        for ch, payload, state in versions:
            if ch["id"] > top:
                break
            if ch["op"] == "decide":
                payload = {k: state.get(k) for k in ("decision", "decision_comment")}
            self.put_history(rid, ch, payload, before)
            before, last = state, ch
            seen.add(ch["id"])
        if last is not None:
            self.put_current(rid, last["kind"], before, last)
        return seen

    def same_store(self, since):
        """Whether the newest indexed change is still the one the store holds; false after an older copy was put back."""
        row = self.con.execute("SELECT value FROM meta WHERE key='anchor'").fetchone()
        if not since or row is None:
            return not since
        i, rid, at = json.loads(row[0])
        ch = self.look_up([i]).get(i)
        return ch is not None and [ch["record_id"], ch["at"]] == [rid, at]

    def sync(self, rebuild=False, inline=False):
        """Bring the index up to the store's newest change; returns counts. inline: a search is waiting for it.

        Change ids have no gaps, so an id that was not read (its change was moving between the two stores) is kept in
        `missing` and looked up again on every later sync; its record is then indexed anew."""
        t = time.monotonic()
        self.con.execute("BEGIN IMMEDIATE")
        try:
            since = meta_int(self.con, "change_id")
            anew = rebuild or not self.same_store(since)
            # A search stopped by its caller's time limit would roll the long build back and start over on every call.
            if inline and (anew or not since) and self.live.execute("SELECT count(*) FROM changes").fetchone()[0] > INLINE_BUILD_CHANGES:
                raise NeedsBuild("the records index must be built first, which takes minutes: records.py index-sync --records")
            if anew:
                reset(self.con, RECORDS_SCHEMA)
                since = 0
            groups, top = self.new_changes(since)
            owed = self.look_up(r[0] for r in self.con.execute("SELECT change_id FROM missing"))
            for ch in owed.values():
                self.forget(ch["record_id"])
                groups[ch["record_id"]] = []
            self.con.executemany("DELETE FROM missing WHERE change_id=?", ((i,) for i in owed))
            seen = set()
            for rid, rows in groups.items():
                seen |= self.index_record(rid, rows, top)
            self.con.executemany("INSERT OR IGNORE INTO missing VALUES(?)", ((i,) for i in range(since + 1, top + 1) if i not in seen))
            newest = max((i for i in seen if since < i <= top), default=None)
            if newest is not None:
                ch = self.look_up([newest]).get(newest)
                if ch is not None:
                    set_meta(self.con, "anchor", json.dumps([newest, ch["record_id"], ch["at"]]))
            set_meta(self.con, "change_id", top)
            missing = self.con.execute("SELECT count(*) FROM missing").fetchone()[0]
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        return {"changes": len(seen), "records": len(groups), "change_id": top, "missing": missing, "seconds": round(time.monotonic() - t, 2)}


def R_archive():
    """The archive store's reader, or None where this records.py or this store has no archive."""
    f = getattr(R, "archive_reader", None)
    return f() if f else None


# ---------------------------------------------------------------- transcripts index

def log_blocks(d):
    """Yield (role, block type, text) for the parts of a transcript line that are indexed.

    Tool results, thinking, attachments and request logs are left out; log-read shows tool results."""
    m = d.get("message")
    if d.get("type") not in ("user", "assistant") or not isinstance(m, dict) or d.get("isMeta"):
        return
    content = m.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    for b in content if isinstance(content, list) else ():
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            yield d["type"], "text", redact(str(b.get("text") or ""))
        elif b.get("type") in ("tool_use", "server_tool_use"):
            yield d["type"], "tool_use", "\n".join([str(b.get("name"))] + [redact(v)[:TOOL_VALUE_CHARS] for _, v in flatten(b.get("input") or {})])


def file_marks(f, offset):
    """Hash of the first and of the last indexed bytes: equal while the file only grows.

    Claude Code only appends. A file that grew and was also changed in its middle is not noticed; --rebuild reads all again."""
    f.seek(0)
    h = hashlib.sha256(f.read(min(offset, MARK_BYTES)))
    f.seek(max(0, offset - MARK_BYTES))
    h.update(f.read(min(offset, MARK_BYTES)))
    return h.hexdigest()[:32]


TURN_TYPE = re.compile(rb'"type"\s*:\s*"(?:user|assistant)"')


def scan_file(path, offset, line, marks):
    """Parse the complete lines of a transcript after offset, or all of them when the indexed part was rewritten.

    Returns (turns, new offset, new line count, first and last time, marks, whether it started over)."""
    turns, first, last = [], None, None
    with open(path, "rb") as f:
        restart = bool(offset) and file_marks(f, offset) != marks
        if restart:
            offset = line = 0
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # the session is still writing this line
            line += 1
            start, offset = offset, offset + len(raw)
            if b'"message"' not in raw or not TURN_TYPE.search(raw):
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            at = d.get("timestamp")
            for role, block, text in log_blocks(d):
                if text.strip():
                    turns.append((line, start, len(raw), at, role, block, text))
                    first, last = first or at, at or last
        return turns, offset, line, first, last, file_marks(f, offset), restart


class LogsIndex:
    def __init__(self):
        self.con = open_index(LOGS_INDEX, LOGS_SCHEMA)

    def check_root(self, rebuild):
        """The index belongs to one transcript folder; another RECORDS_MEMORY_ROOT needs its own store or a rebuild."""
        root = str(R.MEMORY_ROOT.resolve())
        row = self.con.execute("SELECT value FROM meta WHERE key='root'").fetchone()
        if row and row[0] != root and not rebuild:
            raise SystemExit(redact("the transcripts index was built for %s; run records.py index-sync --logs --rebuild to index %s" % (row[0], root)))
        if row is None or row[0] != root:
            set_meta(self.con, "root", root)

    def pending(self):
        """(path, stat, known row) of every transcript that appeared or changed since the last sync."""
        known = {r["path"]: r for r in self.con.execute("SELECT * FROM file")}
        out = []
        for base, _, names in os.walk(str(R.MEMORY_ROOT)):
            for n in names:
                if n.endswith(".jsonl"):
                    p = os.path.join(base, n)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if p not in known or (st.st_size, st.st_mtime_ns) != (known[p]["size"], known[p]["mtime_ns"]):
                        out.append((p, st, known.get(p)))
        return out

    def sync(self, rebuild=False, seconds=None, jobs=1):
        """Index new transcript lines, one commit per file, newest files first; `seconds` bounds the work of one call."""
        t = time.monotonic()
        if rebuild:
            self.con.execute("BEGIN IMMEDIATE")
            reset(self.con, LOGS_SCHEMA)
            self.con.execute("COMMIT")
        self.check_root(rebuild)
        todo = sorted(self.pending(), key=lambda x: -x[1].st_mtime_ns)
        done, turns, failed = 0, 0, []
        # The same size with a new time is a rewrite, never growth: marks that cannot match make scan_file start over.
        args = [(p, row["offset"], row["lines"], None if st.st_size == row["size"] else row["marks"]) if row else (p, 0, 0, None)
                for p, st, row in todo]
        for (p, st, row), res in zip(todo, scan_all(args, jobs)):
            done += 1
            if isinstance(res, Exception):
                failed.append("%s: %s" % (p, res))
                continue
            turns += self.store(p, st, row, res)
            if seconds and time.monotonic() - t > seconds:
                break
        for line in failed:
            say("note: transcript not indexed: " + line, file=sys.stderr)
        return {"files": done, "files_left": len(todo) - done, "failed": len(failed), "turns": turns, "seconds": round(time.monotonic() - t, 2)}

    def store(self, path, st, row, res):
        new, offset, lines, first, last, marks, restart = res
        self.con.execute("BEGIN IMMEDIATE")
        try:
            cur = self.con.execute("SELECT * FROM file WHERE path=?", (path,)).fetchone()
            if ((cur["offset"], cur["marks"]) if cur else None) != ((row["offset"], row["marks"]) if row else None):
                self.con.execute("ROLLBACK")  # another process indexed these lines first
                return 0
            if cur is None:
                rel = os.path.relpath(path, str(R.MEMORY_ROOT)).split(os.sep)
                stem = rel[-1][:-len(".jsonl")]
                sub = len(rel) > 2
                fid = self.con.execute("INSERT INTO file(path,project,session_id,agent) VALUES(?,?,?,?)",
                                       (path, rel[0], rel[1] if sub else stem, stem if sub else None)).lastrowid
            else:
                fid = cur["id"]
                if restart:  # the old turns no longer point at the right bytes
                    self.con.execute("DELETE FROM turn_fts WHERE rowid IN (SELECT id FROM turn WHERE file_id=?)", (fid,))
                    self.con.execute("DELETE FROM turn WHERE file_id=?", (fid,))
                    self.con.execute("UPDATE file SET first_at=NULL WHERE id=?", (fid,))
            for line, start, length, at, role, block, text in new:
                tid = self.con.execute("INSERT INTO turn(file_id,line,offset,length,at,role,block) VALUES(?,?,?,?,?,?,?)",
                                       (fid, line, start, length, at, role, block)).lastrowid
                self.con.execute("INSERT INTO turn_fts(rowid,text) VALUES(?,?)", (tid, text + END))
            self.con.execute("UPDATE file SET offset=?, lines=?, first_at=coalesce(first_at,?), last_at=coalesce(?,last_at), "
                             "size=?, mtime_ns=?, marks=? WHERE id=?",
                             (offset, lines, first, last, st.st_size, st.st_mtime_ns, marks, fid))
            self.con.execute("COMMIT")
        except BaseException:
            if self.con.in_transaction:
                self.con.execute("ROLLBACK")
            raise
        return len(new)


def scan_one(args):
    try:
        return scan_file(*args)
    except Exception as e:  # one unreadable transcript must not stop the others; sync() reports it
        return e


def scan_all(args, jobs):
    if jobs < 2 or len(args) < 20:
        yield from map(scan_one, args)
        return
    import multiprocessing
    with multiprocessing.get_context("fork").Pool(jobs) as pool:
        yield from pool.imap(scan_one, args)


def turn_line(row):
    """Parsed transcript line of a turn row joined with its file path, or None when the transcript is gone."""
    try:
        with open(row["path"], "rb") as f:
            f.seek(row["offset"])
            return json.loads(f.read(row["length"]))
    except (OSError, ValueError):
        return None


def turn_text(row):
    d = turn_line(row)
    if d is None:
        return None
    return "\n".join(t for _, b, t in log_blocks(d) if b == row["block"])


# ---------------------------------------------------------------- matching and ranking

def quote_match(s):
    return '"%s"' % s.replace('"', '""')


def term_hits(con, fts, vocab, term):
    """{rowid: bm25} of the texts holding term as a substring, ignoring case.

    The trigram index cannot look up two characters, so such a term is expanded to the indexed trigrams it starts."""
    if len(term) >= 3:
        return dict(con.execute("SELECT rowid, bm25(%s) FROM %s WHERE %s MATCH ?" % (fts, fts, fts), (quote_match(term),)).fetchall())
    low = term.lower()
    variants = [r[0] for r in con.execute("SELECT term FROM %s WHERE term >= ? AND term < ?" % vocab, (low, low + "\U0010ffff"))]
    hits = {}
    for i in range(0, len(variants), VARIANTS_PER_QUERY):
        q = " OR ".join(quote_match(v) for v in variants[i:i + VARIANTS_PER_QUERY])
        for rowid, s in con.execute("SELECT rowid, bm25(%s) FROM %s WHERE %s MATCH ?" % (fts, fts, fts), (q,)):
            hits[rowid] = min(s, hits.get(rowid, 0))
    return hits


def clean_terms(terms):
    out = [t for t in (" ".join(x.split()) for x in terms) if t]
    bad = [t for t in out if len(t) < 2]
    if bad or not out:
        raise SystemExit("refused: a search term needs at least 2 characters: %s" % " ".join(bad))
    return out


def rank_key(hit, terms):
    """Sort key of a record hit, smallest first: more terms in the label, then the better bm25 sum, then the newer date."""
    label = (hit["label"] + " " + hit["record_id"]).lower()
    in_label = sum(t.lower() in label for t in terms)
    return (-in_label, hit["score"], [-ord(c) for c in hit["date"] or ""])


def snippet(text, terms, width=SNIPPET_CHARS):
    low = text.lower()
    at = [i for i in (low.find(t.lower()) for t in terms) if i >= 0]
    start = max(0, min(at) - width // 3) if at else 0
    return ("…" if start else "") + " ".join(redact(text)[start:start + width].split()) + ("…" if start + width < len(text) else "")


def group_hits(per_term, owner):
    """{owner: {term: (score, rowid)}} with the best row of each term."""
    out = {}
    for term, hits in per_term.items():
        for rowid, s in hits.items():
            o = owner(rowid)
            if o is not None:
                best = out.setdefault(o, {})
                if term not in best or s < best[term][0]:
                    best[term] = (s, rowid)
    return out


def keep_matching(groups, terms, any_term):
    """(owners that hold every term, or any term when asked, and a note for an empty result that --any would fill)."""
    full = groups if any_term else {o: g for o, g in groups.items() if len(g) == len(terms)}
    note = "no result holds all %d terms; %d hold some of them: repeat with --any" % (len(terms), len(groups)) if groups and not full else None
    return full, note


class Snapshot:
    """One read transaction, so that a sync by another process cannot change rows between two reads."""

    def __init__(self, con):
        self.con = con

    def __enter__(self):
        self.con.execute("BEGIN")

    def __exit__(self, *exc):
        self.con.execute("COMMIT")


def try_sync(index, **kw):
    """Sync before a search; a busy index is searched as it is, with a note."""
    try:
        return index.sync(**kw)
    except sqlite3.OperationalError as e:
        if "locked" not in str(e) and "busy" not in str(e):
            raise
        say("note: another process is updating the index; the newest changes may be missing", file=sys.stderr)


def cmd_search(con, a):
    terms = clean_terms(a.terms)
    ix = RecordsIndex(con)
    try_sync(ix, inline=True)
    with Snapshot(ix.con):
        search_records(con, a, terms, ix.con)


def search_records(con, a, terms, c):
    where, params = ["1=1"], []
    for col in ("kind", "project", "status", "decision"):
        if getattr(a, col):
            where.append("%s=?" % col)
            params.append(getattr(a, col))
    for op, v in ((">=", a.since), ("<=", a.until)):
        if v:
            where.append("date %s ?" % op)
            params.append(v)
    allowed = {r["record_id"]: r for r in c.execute("SELECT record_id,kind,project,status,decision,date,label FROM record WHERE "
                                                    + " AND ".join(where), params)}
    owners = {r[0]: r[1] for r in c.execute("SELECT id, record_id FROM passage%s" % ("" if a.history else " WHERE change_id IS NULL"))
              if r[1] in allowed}
    groups, note = keep_matching(group_hits({t: term_hits(c, "passage_fts", "passage_vocab", t) for t in terms}, owners.get), terms, a.any)
    hits = [dict(allowed[rid], score=sum(s for s, _ in g.values()) * len(g) / len(terms), rows=[i for _, i in g.values()])
            for rid, g in groups.items()]
    hits.sort(key=lambda h: rank_key(h, terms))
    shown = hits[:a.limit]
    live = {r[0] for h in shown for r in con.execute("SELECT record_id FROM records WHERE record_id=?", (h["record_id"],))}
    for h in shown:
        h["archived"] = h["record_id"] not in live
        h["passages"] = []
        for i in dict.fromkeys(h.pop("rows")):
            p = c.execute("SELECT * FROM passage WHERE id=?", (i,)).fetchone()
            found = [i for i in (p["text"].lower().find(t.lower()) for t in terms) if i >= 0]
            line = p["line"] + p["text"].count("\n", 0, min(found, default=0))
            h["passages"].append({"field": p["field"], "line": line, "change_id": p["change_id"], "at": p["at"],
                                  "text": snippet(p["text"], terms)})
        h["label"], h["score"] = redact(h["label"]), round(h["score"], 2)
    if a.json_out:
        R.out_json(masked(shown))
    else:
        for h in shown:
            say("%s\t%s\t%s\t%s%s\t%s" % (h["record_id"], h["date"] or "", h["project"] or "", h["status"] or "",
                                            " (archived)" if h["archived"] else "", h["label"][:160]))
            for p in h["passages"]:
                say("    %s:%s%s  %s" % (p["field"], p["line"], " @%s" % p["change_id"] if p["change_id"] else "", p["text"]))
    if note:
        say("-- " + note, file=sys.stderr)
    say("-- %d of %d record(s); read one with: records.py read ID --field F --line N" % (len(shown), len(hits)), file=sys.stderr)


def cmd_read(con, a):
    """Print a window of one field of a record, now or as it was after a change."""
    if a.at is None:
        rec = R.get_record(con, a.id)
        state = rec["data"] if rec else None
    else:
        state = None
        for _, _, state in R.record_versions(con, a.id, a.at):
            pass
    if state is None:
        raise SystemExit("no record %s%s" % (a.id, "" if a.at is None else " at change %d" % a.at))
    fields = fields_of(state)
    if a.field is None:
        a.field = "body" if "body" in fields else max(fields, key=lambda k: len(fields[k]))
    if a.field not in fields:
        raise SystemExit("no field %s; fields: %s" % (a.field, ", ".join("%s(%d)" % (k, len(v)) for k, v in fields.items())))
    lines = fields[a.field].split("\n")
    first = max(1, a.line)
    for n, line in enumerate(lines[first - 1:first - 1 + a.lines], first):
        say("%d\t%s" % (n, redact(line)))
    say("-- %s %s lines %d-%d of %d; fields: %s" % (a.id, a.field, first, min(len(lines), first + a.lines - 1), len(lines),
                                                     ", ".join(fields)), file=sys.stderr)


def synced_logs(seconds=20):
    ix = LogsIndex()
    res = try_sync(ix, seconds=seconds)
    if res and res["files_left"]:
        say("note: %d transcript(s) are not indexed yet; run records.py index-sync --logs" % res["files_left"], file=sys.stderr)
    return ix


def cmd_log_search(con, a):
    terms = clean_terms(a.terms)
    ix = synced_logs(a.sync_seconds)
    with Snapshot(ix.con):
        search_logs(a, terms, ix.con)


def search_logs(a, terms, c):
    where, params = ["1=1"], []
    for sql, v in (("f.project LIKE ?", a.project and "%" + a.project + "%"), ("t.role=?", a.role), ("t.block=?", a.block),
                   ("t.at>=?", a.since), ("t.at<?", a.until and a.until + "T99"), ("f.session_id LIKE ?", a.session and a.session + "%")):
        if v:
            where.append(sql)
            params.append(v)
    if not a.subagents:
        where.append("f.agent IS NULL")
    owners = {r[0]: r[1] for r in c.execute("SELECT t.id, t.file_id FROM turn t JOIN file f ON f.id=t.file_id WHERE " + " AND ".join(where), params)}
    groups, note = keep_matching(group_hits({t: term_hits(c, "turn_fts", "turn_vocab", t) for t in terms}, owners.get), terms, a.any)
    order = sorted(groups, key=lambda o: sum(s for s, _ in groups[o].values()))
    out = []
    for o in order[:a.limit]:
        rows = []
        for i in sorted(dict.fromkeys(i for _, i in groups[o].values())):
            r = c.execute("SELECT t.*, f.path, f.project, f.session_id, f.agent FROM turn t JOIN file f ON f.id=t.file_id WHERE t.id=?", (i,)).fetchone()
            text = turn_text(r)
            rows.append({"line": r["line"], "at": r["at"], "role": r["role"], "block": r["block"],
                         "text": "[transcript deleted]" if text is None else snippet(text, terms)})
        out.append({"session": r["session_id"], "agent": r["agent"], "project": r["project"], "turns": rows})
    if a.json_out:
        R.out_json(masked(out))
    else:
        for h in out:
            say("%s%s\t%s" % (h["session"], "/" + h["agent"] if h["agent"] else "", h["project"]))
            for t in h["turns"]:
                say("    line %d  %s  %s/%s  %s" % (t["line"], (t["at"] or "")[:16], t["role"], t["block"], t["text"]))
    if note:
        say("-- " + note, file=sys.stderr)
    say("-- %d of %d transcript(s); read around a line with: records.py log-read SESSION[/AGENT] --line N" % (len(out), len(order)), file=sys.stderr)


def cmd_log_read(con, a):
    """Print transcript turns around a line verbatim, tool results included, secrets masked."""
    session, _, agent = a.session.partition("/")
    rows = synced_logs().con.execute("SELECT * FROM file WHERE session_id LIKE ? AND %s" % ("agent=?" if agent else "agent IS NULL"),
                                   (session + "%", agent) if agent else (session + "%",)).fetchall()
    if len(rows) != 1:
        raise SystemExit("%d transcripts match %s; give the full session id" % (len(rows), a.session))
    if not os.path.exists(rows[0]["path"]):
        raise SystemExit(redact("the transcript was deleted: %s" % rows[0]["path"]))
    shown = []
    with open(rows[0]["path"], "rb") as f:
        for n, raw in enumerate(f, 1):
            if n > a.line + a.around:
                break
            if n < a.line - a.around:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            m = d.get("message") if isinstance(d, dict) else None
            if not isinstance(m, dict) or d.get("type") not in ("user", "assistant"):
                continue
            content = m.get("content")
            for b in [{"type": "text", "text": content}] if isinstance(content, str) else content or ():
                if isinstance(b, dict) and b.get("type") != "thinking":
                    body = b.get("text") or b.get("input") or b.get("content") or ""
                    body = redact(body if isinstance(body, str) else "\n".join(v for _, v in flatten(body)))
                    shown.append("line %d  %s  %s/%s\n%s" % (n, (d.get("timestamp") or "")[:19], d["type"], b.get("type"),
                                                             body[:a.width] + ("… (+%d characters)" % (len(body) - a.width) if len(body) > a.width else "")))
    say("\n\n".join(shown))


# ---------------------------------------------------------------- read-only SQL

READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, 33}  # 33 is SQLITE_RECURSIVE, unnamed in Python 3.9
SQL_HELP = """main     records store: records(record_id, kind, project, status, decision, date, data JSON, …), changes(id, record_id, op, payload, actor, at, reason),
         views acceptance_v ruling_v copy_v deferred_v memory_v task_v. Long texts in changes are stored as diffs; use idx.passage for their words.
archive  the same tables for archived records and old history
idx      record(record_id, …, label, state JSON); passage(id, record_id, change_id, at, field, line, text), change_id NULL = present text;
         full text: SELECT … FROM idx.passage p JOIN idx.passage_fts f ON f.rowid=p.id WHERE f.passage_fts MATCH '"three or more characters"'
log      file(id, path, project, session_id, agent, lines, first_at, last_at); turn(id, file_id, line, at, role, block);
         turn_fts holds no text: use turn_text(turn.id)"""


def cmd_sql(con, a):
    """Run one read-only statement over both stores and both indexes.

    Masking guards against printing a credential by accident; a query can still take one apart, as any file read could."""
    if not a.query:
        say(SQL_HELP)
        return
    try:
        try_sync(RecordsIndex(con), inline=True)
    except NeedsBuild as e:
        if re.search(r"\bidx\b", a.query, re.I):
            raise
        say("note: %s" % e, file=sys.stderr)
    synced_logs()
    db = sqlite3.connect(R.db_path().resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=R.BUSY_MS / 1000)
    for name, file in (("archive", getattr(R, "ARCHIVE_NAME", "records-archive.sqlite3")), ("idx", RECORDS_INDEX), ("log", LOGS_INDEX)):
        if (R.HOME / file).exists():
            db.execute("ATTACH ? AS %s" % name, ((R.HOME / file).resolve().as_uri() + "?mode=rw",))
    db.execute("PRAGMA query_only=ON")
    reader = sqlite3.connect((R.HOME / LOGS_INDEX).resolve().as_uri() + "?mode=rw", uri=True)
    reader.row_factory = sqlite3.Row

    def text_of(turn):
        r = reader.execute("SELECT t.*, f.path FROM turn t JOIN file f ON f.id=t.file_id WHERE t.id=?", (turn,)).fetchone()
        return turn_text(r) if r else None

    def allow(action, arg1, arg2, dbname, trigger):
        ok = (action in READ_ACTIONS or (action == sqlite3.SQLITE_FUNCTION and arg2 != "load_extension")
              or (action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" and arg2 is None))  # FTS5 reads it on every query
        return sqlite3.SQLITE_OK if ok else sqlite3.SQLITE_DENY

    db.create_function("turn_text", 1, text_of)
    for t in ("idx.passage_fts", "idx.passage_vocab", "log.turn_fts", "log.turn_vocab"):
        db.execute("SELECT * FROM %s LIMIT 0" % t)  # connects the virtual tables before the authorizer refuses their setup
    end = time.monotonic() + SQL_SECONDS
    db.set_authorizer(allow)
    db.set_progress_handler(lambda: time.monotonic() > end, 100000)
    # The handler runs between SQLite's steps only; one long function call is ended by the system, which harms no reader.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(int(SQL_SECONDS) + 5)
    try:
        cur = db.execute(a.query)
        rows = cur.fetchmany(a.limit + 1)
    except sqlite3.Warning as e:
        raise SystemExit("refused: %s" % e)
    except sqlite3.DatabaseError as e:
        why = "stopped after %g s; narrow the query" % SQL_SECONDS if "interrupted" in str(e) else str(e)
        raise SystemExit("sql: %s%s" % (why, "\n" + SQL_HELP if "no such" in why else ""))
    signal.alarm(0)
    names = []
    for d in cur.description or ():
        base = name = redact(d[0])
        n = 1
        while name in names:
            n += 1
            name = "%s_%d" % (base, n)
        names.append(name)

    def cell(v):
        v = v.decode("utf-8", "replace") if isinstance(v, bytes) else v
        return redact(v) if isinstance(v, str) else v

    if a.json_out:
        R.out_json([{k: cell(v) for k, v in zip(names, r)} for r in rows[:a.limit]])
    else:
        say("\t".join(names))
        for r in rows[:a.limit]:
            say("\t".join("" if v is None else " ".join(str(cell(v)).split())[:a.width] for v in r))
    if len(rows) > a.limit:
        say("-- LIMIT REACHED: more rows exist; rerun with a higher --limit", file=sys.stderr)


def cmd_index_sync(con, a):
    out = {}
    if a.records or not a.logs:
        out["records"] = RecordsIndex(con).sync(rebuild=a.rebuild)
    if a.logs or not a.records:
        out["logs"] = LogsIndex().sync(rebuild=a.rebuild, jobs=a.jobs)
    for name in (RECORDS_INDEX, LOGS_INDEX):
        p = R.HOME / name
        out.setdefault("bytes", {})[name] = p.stat().st_size if p.exists() else 0
    R.out_json(out)
