"""records.py task-close-merged, queue-compact and deferred-candidates on a temp store, temp git repos and a fake gh."""
import importlib.machinery
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TOOLS = pathlib.Path(__file__).resolve().parent
RECORDS_PY = os.environ.get("RECORDS_PY") or str(TOOLS / "records.py")
FAKE_GH = """#!/usr/bin/python3
import json, os, sys
prs = json.load(open(os.environ["FAKE_GH_PRS"]))
a = sys.argv[1:]
if a[:2] == ["pr", "list"]:
    print(json.dumps(prs))
elif a[:2] == ["pr", "view"]:
    hit = [p for p in prs if str(p["number"]) == a[2]]
    if not hit:
        sys.exit(1)
    print(json.dumps(hit[0]))
else:
    sys.exit(2)
"""


def load(name, path):
    return importlib.machinery.SourceFileLoader(name, path).load_module()


def git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(cwd), "-c", "commit.gpgsign=false"] + list(args), check=True,
                          capture_output=True, text=True, env=env).stdout


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = pathlib.Path(self.tmp.name)
        self.t = t
        self.home = t / "records"
        self.codex = t / "codex"
        self.origin, self.clone = t / "origin.git", t / "clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True, capture_output=True)
        (self.clone / "a.py").write_text("one\ntwo\nthree\n")
        git(self.clone, "checkout", "-q", "-b", "main")
        git(self.clone, "add", "a.py")
        git(self.clone, "commit", "-q", "-m", "base")
        git(self.clone, "push", "-q", "origin", "main")
        repos = t / "repos.json"
        repos.write_text(json.dumps({"demo": {"home": str(self.codex), "repo": str(self.clone), "gh": "o/r"},
                                     "other": {"home": str(t / "x"), "repo": None, "gh": "your-account/<repo>"}}))
        gh = t / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.prs = []
        self.prs_file = t / "prs.json"
        self.followups = t / "followups.tsv"
        os.environ.update(RECORDS_HOME=str(self.home), RECORDS_ACTOR="test", RECORDS_REPOS_JSON=str(repos),
                          RECORDS_GH=str(gh), FAKE_GH_PRS=str(self.prs_file), RECORDS_FOLLOWUPS=str(self.followups),
                          RECORDS_LIVING_TASKS="task-demo-release-queue", RECORDS_NO_REF_REPOS="demo")
        self.r = load("records", RECORDS_PY)
        self.assertTrue(str(self.r.db_path()).startswith(self.tmp.name))
        self.con = self.r.connect()

    def tearDown(self):
        self.con.close()
        for p in self.home.rglob("*.md"):
            os.chmod(str(p), 0o644)
        self.tmp.cleanup()

    def write_prs(self):
        self.prs_file.write_text(json.dumps(self.prs))

    def branch(self, name, merge=True):
        git(self.clone, "checkout", "-q", "-b", name, "main")
        (self.clone / (name.replace("/", "_") + ".txt")).write_text(name)
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", name)
        git(self.clone, "checkout", "-q", "main")
        if merge:
            git(self.clone, "merge", "-q", "--no-ff", "-m", "merge " + name, name)
            git(self.clone, "push", "-q", "origin", "main")

    def task(self, task, branch, started, rid=None, end=None, **meta):
        rid = rid or "task-demo-" + task
        self.r.write_change(self.con, "task", rid, "add", self.r.task_payload("# %s\n" % task, None, "demo", task), "test", "t")
        d = self.codex / task
        d.mkdir(parents=True)
        (d / "run-meta.json").write_text(json.dumps(dict({"task": task, "branch": branch, "started": started}, **meta)))
        if end is not None:
            (d / "launch.log").write_text("local codex %s exit=0 wt=/x dirty=0%s\n" % (task, " end=%d" % end if end else ""))
        return rid

    def status(self, rid):
        return self.r.get_record(self.con, rid)["data"]["status"]


class TaskCloseMerged(Store):
    def test_only_proven_merged_runs_close_and_a_rerun_is_a_noop(self):
        for b in ("fix/a", "fix/reused", "fix/plus", "fix/pushed"):
            self.branch(b)
        self.branch("fix/closed", merge=False)
        for b, push in (("fix/plus", False), ("fix/pushed", True)):
            git(self.clone, "checkout", "-q", b)
            (self.clone / "later.txt").write_text("later commit on " + b)
            git(self.clone, "add", "-A")
            git(self.clone, "commit", "-q", "-m", "later")
            if push:
                git(self.clone, "push", "-q", "origin", b)
                git(self.clone, "fetch", "-q", "origin")
                git(self.clone, "reset", "-q", "--hard", "HEAD~1")
            git(self.clone, "checkout", "-q", "main")
        self.prs = [{"number": 11, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/a"},
                    {"number": 12, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/reused"},
                    {"number": 13, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/plus"},
                    {"number": 14, "state": "CLOSED", "mergedAt": None, "headRefName": "fix/closed"},
                    {"number": 15, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/pushed"}]
        self.write_prs()
        merged = self.task("a", "fix/a", "2026-11-20T09:00:00Z")
        reused = self.task("reused", "fix/reused", "2026-11-21T09:00:00Z")
        plus = self.task("plus", "fix/plus", "2026-11-20T09:00:00Z")
        pushed = self.task("pushed", "fix/pushed", "2026-11-20T09:00:00Z")
        closed = self.task("closed", "fix/closed", "2026-11-20T09:00:00Z")
        living = self.task("release-queue", "fix/a", "2026-11-20T09:00:00Z", rid="task-demo-release-queue")
        living_before = self.r.get_record(self.con, living)
        res = self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(merged), "done")
        self.assertEqual(self.r.get_record(self.con, merged)["data"]["closed_reason"], "PR #11 merged 2026-11-20")
        self.assertEqual([self.status(x) for x in (reused, plus, pushed, closed)], ["open"] * 4)
        self.assertEqual(self.r.get_record(self.con, living), living_before)
        self.assertEqual(res["counts"], {"living": 1, "close": 1, "merged-before-run": 1, "plus": 2, "pr-closed": 1})
        self.assertEqual(res["pr_closed_listed_only"], [{"record_id": closed, "pr": 14, "branch": "fix/closed"}])
        changes = self.con.execute("SELECT count(*) FROM changes").fetchone()[0]
        again = self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual((again["closed"], again["would_close"]), (0, 0))
        self.assertEqual(self.con.execute("SELECT count(*) FROM changes").fetchone()[0], changes)


class NoRefClose(Store):
    def test_a_gone_branch_closes_only_when_every_condition_holds(self):
        import hashlib
        import datetime
        merged_at = "2026-11-20T10:00:00Z"
        at = lambda h: int(datetime.datetime(2026, 11, 20, h, tzinfo=datetime.timezone.utc).timestamp())
        before, after = at(9), at(11)
        names = ("gone", "wt", "patch", "late", "remote", "noend")
        for n in names:
            self.branch("fix/" + n)
            if n == "remote":
                git(self.clone, "push", "-q", "origin", "fix/remote")
                git(self.clone, "update-ref", "-d", "refs/remotes/origin/fix/remote")
            git(self.clone, "branch", "-q", "-D", "fix/" + n)
        main = git(self.clone, "rev-parse", "main").strip()
        self.prs = [{"number": 20 + i, "state": "MERGED", "mergedAt": merged_at, "headRefName": "fix/" + n, "baseRefName": "main",
                     "mergeCommit": {"oid": main}} for i, n in enumerate(names)]
        self.write_prs()
        wt = self.t / "wt-left"
        wt.mkdir()
        rids = {n: self.task(n, "fix/" + n, "2026-11-20T08:00:00Z", end=after if n == "late" else 0 if n == "noend" else before,
                             wt=str(wt) if n == "wt" else str(self.t / ("wt-" + n)))
                for n in names}
        for n, applied in (("gone", True), ("patch", False)):
            raw = b"diff --git a/x b/x\n"
            (self.codex / n / "node.patch").write_bytes(raw)
            meta = json.loads((self.codex / n / "run-meta.json").read_text())
            meta["patch_applied"] = hashlib.sha256(raw).hexdigest() if applied else "0" * 64
            (self.codex / n / "run-meta.json").write_text(json.dumps(meta))
        res = self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rids["gone"]), "done")
        self.assertEqual(self.r.get_record(self.con, rids["gone"])["data"]["closed_reason"], "PR #20 merged; no branch left")
        self.assertEqual({n: self.status(rids[n]) for n in names[1:]}, {n: "open" for n in names[1:]})
        self.assertEqual(res["counts"], {"close-no-ref": 1, "no-ref-worktree": 1, "no-ref-unapplied-patch": 1,
                                         "no-ref-end-after-merge": 1, "no-ref-branch-on-origin": 1, "no-ref-no-end": 1})


QUEUE = "\n".join([
    "# queue",
    "1. [done] {pr=#101 base=main hold=no head=abcdef1} 11-28 21:2xZ (c): #101 merged. | 11-28 20:5xZ (m): PR #101 opened on fix/x. | 11-28 17:0xZ (c): first note",
    "2. [done] plain line without timed notes",
    "3. [run] 11-29 10:0xZ (c): running. | 11-29 09:0xZ (c): older",
    "4. [done] 11-27 08:1xZ (c): older first | 11-27 09:3xZ (c): newest last",
    "5. [wait #101] waits",
])


class QueueCompactRollback(Store):
    def setUp(self):
        super().setUp()
        self.r.write_change(self.con, "task", "task-q", "add", self.r.task_payload(QUEUE, None), "test", "t")

    def test_failed_commit_keeps_a_history_file_another_process_saved(self):
        con, r = self.con, self.r

        class Proxy:
            def __getattr__(self, name):
                return getattr(con, name)

            def execute(self, sql, *a):
                if sql == "COMMIT":
                    h = r.record_path("task", "task-q-history")
                    os.chmod(str(h), 0o600)
                    h.unlink()
                    h.write_text("another process")
                    raise r.sqlite3.OperationalError("disk I/O error")
                return con.execute(sql, *a)
        with self.assertRaises(r.sqlite3.OperationalError):
            self.r.queue_compact(Proxy(), "task-q", apply=True, actor="test")
        self.assertEqual(r.record_path("task", "task-q-history").read_text(), "another process")


@unittest.skipUnless((TOOLS / "queue-reconcile.py").exists() and (TOOLS / "train_followups.py").exists(),
                     "needs the queue watch tools next to records.py")
class QueueCompact(Store):
    def setUp(self):
        super().setUp()
        self.r.write_change(self.con, "task", "task-q", "add", self.r.task_payload(QUEUE, None), "test", "t")
        self.rc = load("queue_reconcile", str(TOOLS / "queue-reconcile.py"))

    def structure(self, body):
        q = self.rc.parse_queue(body)
        return [{k: v for k, v in it.items() if k != "text"} for it in q["items"]], q["unparsed"]

    def test_done_lines_keep_id_mark_fields_and_newest_note_and_parse_the_same(self):
        dry = self.r.queue_compact(self.con, "task-q")
        self.assertEqual(self.r.get_record(self.con, "task-q")["data"]["body"], QUEUE)
        self.assertIsNone(self.r.get_record(self.con, "task-q-history"))
        res = self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        self.assertEqual(res["bytes_saved"], dry["bytes_saved"])
        body = self.r.get_record(self.con, "task-q")["data"]["body"]
        lines = body.split("\n")
        self.assertEqual(lines[1], "1. [done] {pr=#101 base=main hold=no head=abcdef1} 11-28 21:2xZ (c): #101 merged.")
        self.assertEqual(lines[2:4], QUEUE.split("\n")[2:4])
        self.assertEqual(lines[4], "4. [done] 11-27 09:3xZ (c): newest last")
        self.assertEqual(self.structure(body), self.structure(QUEUE))
        hist = self.r.get_record(self.con, "task-q-history")["data"]["body"]
        for moved in ("1 | 11-28 20:5xZ (m): PR #101 opened on fix/x.", "1 | 11-28 17:0xZ (c): first note",
                      "4 | 11-27 08:1xZ (c): older first"):
            self.assertIn(moved + "\n", hist)
        self.assertEqual(self.r.queue_compact(self.con, "task-q", apply=True)["lines_compacted"], 0)

    def test_an_update_landing_before_the_lock_is_kept(self):
        def concurrent():
            other = self.r.connect()
            body = self.r.get_record(other, "task-q")["data"]["body"].replace("5. [wait #101] waits", "5. [run] edited meanwhile")
            self.r.write_change(other, "task", "task-q", "update", {"body": body}, "other", "t")
            other.close()

        self.r.queue_compact(self.con, "task-q", apply=True, before_lock=concurrent, actor="test")
        body = self.r.get_record(self.con, "task-q")["data"]["body"]
        self.assertIn("5. [run] edited meanwhile", body)
        self.assertIn("4. [done] 11-27 09:3xZ (c): newest last", body)


@unittest.skipUnless((TOOLS / "queue-reconcile.py").exists() and (TOOLS / "train_followups.py").exists(),
                     "needs the queue watch tools next to records.py")
class QueueCompactReaders(Store):
    def test_train_followups_and_the_watch_read_the_same_after_compaction(self):
        qid = "task-demo-release-queue"
        body = "\n".join([
            "# queue",
            "7. [done] {pr=#3599 base=main hold=no head=abc1234} 11-29 10:0xZ (c): merged. | 11-28 09:0xZ (c): followup 4673160526 fixed in place",
            "8. [done] 11-29 11:0xZ (c): landed. | 11-27 08:0xZ (c): board #1600 carried here",
            "9. [run] 11-29 12:0xZ (c): running",
        ])
        self.r.write_change(self.con, "task", qid, "add", self.r.task_payload(body, None), "test", "t")
        self.followups.write_text("2026-11-24T01:10:24Z\t3599\t983cc61\t4673160526\tP1\ta.py:1\tt\n")
        tf = load("train_followups", str(TOOLS / "train_followups.py"))
        rc = load("queue_reconcile", str(TOOLS / "queue-reconcile.py"))
        cmd = ["/usr/bin/python3", RECORDS_PY]

        def readers():
            text = self.r.get_record(self.con, qid)["data"]["body"]
            return tf.row_states(str(self.followups), cmd, 30.0), rc.parse_queue(text)["refs_all"]

        before = readers()
        self.assertEqual(before[0][0]["state"], tf.DONE)
        self.assertIn(1600, before[1])
        self.assertEqual(self.r.queue_compact(self.con, qid, apply=True, actor="test")["lines_compacted"], 2)
        self.assertNotIn("11-27 08:0xZ", self.r.get_record(self.con, qid)["data"]["body"])
        self.assertEqual(readers(), before)
        self.assertEqual(self.r.queue_compact(self.con, qid, apply=True)["lines_compacted"], 0)


class DiffHistory(Store):
    def body(self, i):
        return "# long task\n" + "".join("line %d of the brief, version %s\n" % (j, i if j % 97 == i % 97 else 0) for j in range(400))

    def test_fifty_edits_rebuild_byte_identical_and_new_updates_store_diffs(self):
        rid = "task-workspace-long"
        bodies = [self.body(0)]
        self.r.write_change(self.con, "task", rid, "add", self.r.task_payload(bodies[0], None), "test", "t")
        for i in range(1, 51):
            bodies.append(self.body(i))
            self.r.write_change(self.con, "task", rid, "update", {"body": bodies[i], "title": "long task"}, "test", "t")
            self.assertEqual(self.r.get_record(self.con, rid)["data"]["body"], bodies[i])
        rows = self.con.execute("SELECT id, payload FROM changes WHERE record_id=? ORDER BY id", (rid,)).fetchall()
        stored = [json.loads(r["payload"]) for r in rows]
        self.assertIn("body", stored[0])
        self.assertNotIn("body", stored[1])
        self.assertLess(len(rows[1]["payload"]), len(bodies[1]) // 10)
        self.assertEqual(sum("body" in p for p in stored[1:]), 1)
        env = dict(os.environ)
        out = subprocess.run(["/usr/bin/python3", RECORDS_PY, "history", rid], capture_output=True, text=True, env=env, check=True).stdout
        self.assertEqual([h["payload"]["body"] for h in json.loads(out)], bodies)
        for r, b in zip(rows, bodies):
            got = subprocess.run(["/usr/bin/python3", RECORDS_PY, "get", rid, "--at", str(r["id"])], capture_output=True,
                                 text=True, env=env, check=True).stdout
            self.assertEqual(json.loads(got)["data"]["body"].encode(), b.encode())
        self.r.render_all(self.con)
        subprocess.run(["/usr/bin/python3", RECORDS_PY, "check"], capture_output=True, text=True, env=env, check=True)

    def test_old_full_copy_rows_still_rebuild_and_a_broken_diff_is_reported(self):
        rid = "task-workspace-old"
        old = [self.body(0), self.body(1)]
        self.r.write_change(self.con, "task", rid, "add", self.r.task_payload(old[0], None), "test", "t")
        self.con.execute("INSERT INTO changes(kind,record_id,op,payload,actor,at,reason) VALUES('task',?,'update',?,'old','2026-11-30T00:00:00Z','t')",
                         (rid, json.dumps({"body": old[1]})))
        self.r.rebuild(self.con)
        self.r.write_change(self.con, "task", rid, "update", {"body": self.body(2)}, "test", "t")
        self.assertEqual([p["body"] for _, p, _ in self.r.record_versions(self.con, rid)], old + [self.body(2)])
        self.r.render_all(self.con)
        self.assertEqual(self.r.check(self.con), [])
        last = self.con.execute("SELECT id, payload FROM changes WHERE record_id=? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
        self.con.execute("UPDATE changes SET payload=? WHERE id=?", (last["payload"].replace("version 2", "version 3"), last["id"]))
        self.assertEqual([p[:25] for p in self.r.check(self.con)], ["history does not replay: "])


class TaskHardening(Store):
    def test_task_put_stores_the_canonical_path(self):
        (self.t / "d").mkdir()
        (self.t / "ln").symlink_to(self.t / "d")
        self.r.task_put(self.con, "task-demo-canon", "# x\n", "test", "t", path=str(self.t / "ln" / "x.md"))
        self.assertEqual(self.r.get_record(self.con, "task-demo-canon")["data"]["path"], os.path.realpath(str(self.t / "d" / "x.md")))

    def squash_merge(self, name):
        git(self.clone, "checkout", "-q", "-b", name, "main")
        for i in (1, 2):
            (self.clone / ("%s-%d.txt" % (name.replace("/", "_"), i))).write_text(str(i))
            git(self.clone, "add", "-A")
            git(self.clone, "commit", "-q", "-m", "%s %d" % (name, i))
        tip = git(self.clone, "rev-parse", "HEAD").strip()
        git(self.clone, "checkout", "-q", "main")
        git(self.clone, "merge", "-q", "--squash", name)
        git(self.clone, "commit", "-q", "-m", "squash " + name)
        git(self.clone, "push", "-q", "origin", "main")
        return tip

    def test_a_multi_commit_squash_merge_closes_through_the_pr_head(self):
        tip = self.squash_merge("fix/sq")
        self.prs = [{"number": 31, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/sq", "headRefOid": tip,
                     "baseRefName": "main", "mergeCommit": {"oid": git(self.clone, "rev-parse", "HEAD").strip()}}]
        self.write_prs()
        rid = self.task("sq", "fix/sq", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "done")

    def test_a_pr_merged_into_a_stack_parent_does_not_close_the_run(self):
        tip = self.squash_merge("fix/stacked")
        self.prs = [{"number": 34, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/stacked",
                     "headRefOid": tip, "baseRefName": "feat/parent", "mergeCommit": {"oid": self.off_main()}}]
        self.write_prs()
        rid = self.task("stacked", "fix/stacked", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "open")

    def test_a_fork_pr_with_the_same_branch_name_does_not_close_the_run(self):
        self.branch("fix/fork")
        self.prs = [{"number": 32, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/fork", "isCrossRepository": True}]
        self.write_prs()
        rid = self.task("fork", "fix/fork", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "open")

    def test_a_failed_origin_fetch_skips_closure(self):
        self.branch("fix/nofetch")
        self.prs = [{"number": 33, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/nofetch"}]
        self.write_prs()
        rid = self.task("nofetch", "fix/nofetch", "2026-11-20T09:00:00Z")
        git(self.clone, "remote", "set-url", "origin", str(self.t / "missing.git"))
        res = self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual((self.status(rid), res["closed"]), ("open", 0))
    def test_a_pr_head_does_not_close_the_run_when_the_pr_merge_commit_is_not_on_main(self):
        tip = self.squash_merge("fix/off")
        git(self.clone, "push", "-q", "origin", "main")
        git(self.clone, "checkout", "-q", "-b", "side", "main~1")
        (self.clone / "side.txt").write_text("s")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", "side")
        side = git(self.clone, "rev-parse", "HEAD").strip()
        git(self.clone, "checkout", "-q", "main")
        git(self.clone, "reset", "-q", "--hard", "main~1")
        git(self.clone, "push", "-q", "-f", "origin", "main")
        self.prs = [{"number": 35, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/off", "headRefOid": tip,
                     "baseRefName": "main", "mergeCommit": {"oid": side}}]
        self.write_prs()
        rid = self.task("off", "fix/off", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "open")

    def test_a_stacked_pr_does_not_close_a_run_whose_branch_is_gone(self):
        import datetime
        self.branch("fix/stk")
        git(self.clone, "branch", "-q", "-D", "fix/stk")
        self.prs = [{"number": 36, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/stk",
                     "baseRefName": "feat/parent", "mergeCommit": {"oid": self.off_main()}}]
        self.write_prs()
        end = int(datetime.datetime(2026, 11, 20, 9, tzinfo=datetime.timezone.utc).timestamp())
        rid = self.task("stk", "fix/stk", "2026-11-20T08:00:00Z", end=end, wt=str(self.t / "wt-stk"))
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "open")

    def test_the_fetch_refreshes_origin_main_even_when_the_clone_refspec_excludes_main(self):
        self.branch("fix/e", merge=False)
        git(self.clone, "push", "-q", "origin", "fix/e")
        other = self.t / "clone2"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)], check=True, capture_output=True)
        git(other, "merge", "-q", "--no-ff", "-m", "merge e", "origin/fix/e")
        git(other, "push", "-q", "origin", "main")
        git(self.clone, "config", "remote.origin.fetch", "+refs/heads/fix/*:refs/remotes/origin/fix/*")
        self.prs = [{"number": 37, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/e",
                     "baseRefName": "main"}]
        self.write_prs()
        rid = self.task("e", "fix/e", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "done")

    def old_task(self, rid, body, repo=None, task=None):
        p = self.r.task_payload(body, None, repo, task)
        p["date"] = "2026-01-01"
        self.r.write_change(self.con, "task", rid, "add", p, "test", "t")

    def test_a_short_pr_number_protects_a_stale_task(self):
        self.old_task("task-demo-shortpr", "# x\nwaits on PR #42\n")
        self.assertNotIn("task-demo-shortpr", self.r.task_archive_stale(self.con)["record_ids"])

    def test_a_branchless_run_without_a_clone_protects_a_stale_task(self):
        self.old_task("task-other-triage", "# triage\n", "other", "triage")
        d = self.t / "x" / "triage"
        d.mkdir(parents=True)
        (d / "run-meta.json").write_text(json.dumps({"task": "triage", "started": "2026-11-20T09:00:00Z"}))
        self.assertNotIn("task-other-triage", self.r.task_archive_stale(self.con)["record_ids"])

    def test_deferred_pr_lookups_are_keyed_by_repository(self):
        cfg = json.loads(pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).read_text())
        cfg["demo2"] = dict(cfg["demo"], gh="o/r2")
        pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).write_text(json.dumps(cfg))
        self.r.gh_prs = lambda gh, nums: [{"number": nums[0], "state": "MERGED" if gh == "o/r" else "OPEN", "mergedAt": "2026-11-30T00:00:00Z"}]
        for rid, repo in (("dfr-r2", "o/r2"), ("dfr-r1", "o/r")):
            self.r.write_change(self.con, "deferred", rid, "add", {"status": "in-pr", "repo": repo, "pr": "#7"}, "test", "t")
        got = [(c["record_id"], c["signal"]) for c in self.r.deferred_candidates(self.con)["candidates"]]
        self.assertEqual(got, [("dfr-r1", "pr-merged")])
    def test_an_explicit_repository_wins_over_a_clone_with_the_same_basename(self):
        cfg = json.loads(pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).read_text())
        cfg["demo2"] = dict(cfg["demo"], gh="o/r2", repo=str(self.t / "z" / os.path.basename(cfg["demo"]["repo"])))
        pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).write_text(json.dumps(cfg))
        self.r.gh_prs = lambda gh, nums: [{"number": nums[0], "state": "MERGED" if gh == "o/r2" else "OPEN", "mergedAt": "2026-11-30T00:00:00Z"}]
        self.r.write_change(self.con, "deferred", "dfr-x", "add", {"status": "in-pr", "repo": "o/r2", "pr": "#7",
                            "project": os.path.basename(cfg["demo"]["repo"])}, "test", "t")
        got = [(c["record_id"], c["signal"]) for c in self.r.deferred_candidates(self.con)["candidates"]]
        self.assertEqual(got, [("dfr-x", "pr-merged")])

    def test_a_missing_clone_is_not_anchor_gone_evidence(self):
        self.assertIsNone(self.r.anchor_gone(str(self.t / "no-clone"), "a.py", 1))
        self.assertIn("file not on origin/main", self.r.anchor_gone(str(self.clone), "gone.py", 1))

    def test_a_hand_edited_queue_file_is_refused_before_the_database_changes(self):
        self.r.write_change(self.con, "task", "task-q", "add", self.r.task_payload(QUEUE, None), "test", "t")
        path = self.r.task_path(self.r.get_record(self.con, "task-q"))
        self.r.render_task(self.r.get_record(self.con, "task-q"))
        os.chmod(str(path), 0o644)
        path.write_text(QUEUE + "\nhand edit\n")
        with self.assertRaises(self.r.FileGuard):
            self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        self.assertEqual(self.r.get_record(self.con, "task-q")["data"]["body"], QUEUE)
        self.assertIsNone(self.r.get_record(self.con, "task-q-history"))
    def test_read_only_edits_of_the_queue_or_its_history_file_are_refused_and_a_clean_render_compacts(self):
        self.r.write_change(self.con, "task", "task-q", "add", self.r.task_payload(QUEUE, None), "test", "t")
        qpath = self.r.task_path(self.r.get_record(self.con, "task-q"))
        self.r.render_task(self.r.get_record(self.con, "task-q"))
        hpath = self.r.task_path({"record_id": "task-q-history", "data": {}})
        hpath.write_text("unrelated\n")
        os.chmod(str(hpath), 0o444)
        with self.assertRaises(self.r.FileGuard):
            self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        os.chmod(str(hpath), 0o644)
        hpath.unlink()
        os.chmod(str(qpath), 0o644)
        qpath.write_text(QUEUE + "\nhand edit\n")
        os.chmod(str(qpath), 0o444)
        with self.assertRaises(self.r.FileGuard):
            self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        self.assertEqual(self.r.get_record(self.con, "task-q")["data"]["body"], QUEUE)
        os.chmod(str(qpath), 0o644)
        qpath.write_text(QUEUE)
        os.chmod(str(qpath), 0o444)
        self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        self.assertEqual(qpath.read_text(), self.r.get_record(self.con, "task-q")["data"]["body"])
        self.assertIn("task-q-history", {r["record_id"] for r in self.con.execute("SELECT record_id FROM records")})

    def test_an_item_whose_notes_span_more_than_six_months_is_left_uncompacted(self):
        body = "# q\n1. [done] 12-30 10:0xZ (c): december | 01-02 09:0xZ (c): january\n2. [done] 03-02 10:0xZ (c): new | 03-01 10:0xZ (c): old"
        new, moved = self.r.compact_body(body)
        self.assertEqual(new.split("\n")[1], "1. [done] 12-30 10:0xZ (c): december | 01-02 09:0xZ (c): january")
        self.assertEqual([i for i, _ in moved], ["2"])

    def test_copy_import_skips_the_source_issue_number_taken_from_the_comment_url(self):
        c = {"url": "https://github.com/o/r/issues/3000#issuecomment-4700000001", "createdAt": "2026-12-01T00:00:00Z",
             "body": "文案记录\nSee #3000 for the thread; changed in #3001.\n修改前: a / 修改后: b"}
        adds, _ = self.r.import_copy([c])
        self.assertEqual(adds[0][1]["pr"], "#3001")

    def test_import_task_registers_the_file_it_read_through_a_symlinked_dotdot_path(self):
        real = self.t / "real"
        (real / "sub").mkdir(parents=True)
        (real / "x.md").write_text("# imported\n")
        (self.t / "link").symlink_to(real / "sub")
        self.r.import_task(self.con, str(self.t / "link" / ".." / "x.md"), "task-demo-sym", "test")
        self.assertEqual(self.r.get_record(self.con, "task-demo-sym")["data"]["path"], os.path.realpath(str(real / "x.md")))

    def test_copy_import_skips_the_source_issue_number_in_the_title_line_too(self):
        c = {"url": "https://github.com/o/r/issues/3000#issuecomment-4700000002", "createdAt": "2026-12-01T00:00:00Z",
             "body": "文案记录 #3000\nchanged in #3001.\n修改前: a / 修改后: b"}
        adds, _ = self.r.import_copy([c])
        self.assertEqual(adds[0][1]["pr"], "#3001")

    def off_main(self):
        return git(self.clone, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "off main").strip()

    def test_queue_history_published_without_replacing_a_file_that_arrived_late(self):
        self.r.write_change(self.con, "task", "task-q", "add", self.r.task_payload(QUEUE, None), "test", "t")
        hpath = self.r.task_path({"record_id": "task-q-history", "data": {}})
        real = self.r.insert_change

        def late(con, kind, rid, op, data, *a):
            if rid == "task-q-history":
                hpath.parent.mkdir(parents=True, exist_ok=True)
                hpath.write_text("late arrival\n")
                os.chmod(str(hpath), 0o444)
            return real(con, kind, rid, op, data, *a)
        self.r.insert_change = late
        with self.assertRaises(self.r.FileGuard):
            self.r.queue_compact(self.con, "task-q", apply=True, actor="test")
        self.assertEqual(hpath.read_text(), "late arrival\n")
        self.assertEqual(self.r.get_record(self.con, "task-q")["data"]["body"], QUEUE)
        self.assertIsNone(self.r.get_record(self.con, "task-q-history"))

    def test_import_task_refuses_a_source_swapped_to_another_file_after_it_was_read(self):
        src = self.t / "x.md"
        src.write_text("# imported\n")
        copy = self.t / "copy.md"
        copy.write_text("# imported\n")
        real = self.r.task_payload

        def swap(body, path, *a, **k):
            src.rename(self.t / "moved.md")
            src.symlink_to(copy)
            return real(body, path, *a, **k)
        self.r.task_payload = swap
        with self.assertRaises(SystemExit):
            self.r.import_task(self.con, str(src), "task-demo-swap", "test")
        self.assertIsNone(self.r.get_record(self.con, "task-demo-swap"))

    def test_copy_import_matches_the_whole_digit_run_before_picking_a_pr(self):
        c = {"url": "https://github.com/o/r/issues/3000#issuecomment-4700000003", "createdAt": "2026-12-01T00:00:00Z",
             "body": "文案记录\nsee #123456; changed in #3001.\n修改前: a / 修改后: b"}
        adds, _ = self.r.import_copy([c])
        self.assertEqual(adds[0][1]["pr"], "#3001")

    def test_landing_is_checked_against_the_fetched_main_even_when_a_local_branch_has_the_same_name(self):
        self.branch("fix/ambig")
        git(self.clone, "branch", "origin/main", "main~1")
        self.prs = [{"number": 38, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/ambig",
                     "baseRefName": "main"}]
        self.write_prs()
        rid = self.task("ambig", "fix/ambig", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "done")

    def test_a_stacked_pr_whose_merge_commit_is_on_main_closes_a_run_whose_branch_is_gone(self):
        import datetime
        self.branch("fix/stk2")
        git(self.clone, "branch", "-q", "-D", "fix/stk2")
        main = git(self.clone, "rev-parse", "HEAD").strip()
        self.prs = [{"number": 39, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/stk2",
                     "baseRefName": "feat/parent", "mergeCommit": {"oid": main}}]
        self.write_prs()
        end = int(datetime.datetime(2026, 11, 20, 9, tzinfo=datetime.timezone.utc).timestamp())
        rid = self.task("stk2", "fix/stk2", "2026-11-20T08:00:00Z", end=end, wt=str(self.t / "wt-stk2"))
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "done")

    def test_a_later_merged_pr_of_the_branch_closes_the_run_when_the_first_does_not_prove_landing(self):
        tip = self.squash_merge("fix/twice")
        main = git(self.clone, "rev-parse", "HEAD").strip()
        self.prs = [{"number": 40, "state": "MERGED", "mergedAt": "2026-11-20T10:00:00Z", "headRefName": "fix/twice",
                     "headRefOid": tip, "baseRefName": "main", "mergeCommit": {"oid": self.off_main()}},
                    {"number": 41, "state": "MERGED", "mergedAt": "2026-11-21T10:00:00Z", "headRefName": "fix/twice",
                     "headRefOid": tip, "baseRefName": "main", "mergeCommit": {"oid": main}}]
        self.write_prs()
        rid = self.task("twice", "fix/twice", "2026-11-20T09:00:00Z")
        self.r.task_close_merged(self.con, apply=True, actor="test")
        self.assertEqual(self.status(rid), "done")
        self.assertEqual(self.r.get_record(self.con, rid)["data"]["closed_reason"], "PR #41 merged 2026-11-21")

    def test_an_explicit_deferred_repository_matches_the_clone_name_ignoring_case(self):
        cfg = json.loads(pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).read_text())
        cfg["demo2"] = dict(cfg["demo"], gh="o/r2")
        pathlib.Path(os.environ["RECORDS_REPOS_JSON"]).write_text(json.dumps(cfg))
        self.r.gh_prs = lambda gh, nums: [{"number": nums[0], "state": "MERGED" if gh == "o/r2" else "OPEN", "mergedAt": "2026-11-30T00:00:00Z"}]
        self.r.write_change(self.con, "deferred", "dfr-case", "add", {"status": "in-pr", "repo": "O/R2", "pr": "#7"}, "test", "t")
        got = [(c["record_id"], c["signal"]) for c in self.r.deferred_candidates(self.con)["candidates"]]
        self.assertEqual(got, [("dfr-case", "pr-merged")])


class DeferredCandidates(Store):
    def add(self, rid, **d):
        d.setdefault("status", "open")
        d.setdefault("repo", "o/r")
        self.r.write_change(self.con, "deferred", rid, "add", d, "test", "t")

    def test_one_record_per_signal_is_flagged_and_an_unrelated_one_is_not(self):
        self.followups.write_text("2026-11-24T01:10:24Z\t3599\t983cc61\t4700000003\tP2\tgone.py:5\ttitle\n")
        self.prs = [{"number": 7, "state": "MERGED", "mergedAt": "2026-11-30T00:00:00Z", "headRefName": "fix/p"}]
        self.write_prs()
        self.add("dfr-dup-a", thread_comment_ids=["4700000001"])
        self.add("dfr-dup-b", thread_comment_ids=["4700000001"])
        self.add("dfr-20261201-fu-4700000002")
        self.add("dfr-20261201-4700000002-closed", status="done", closed_file_line="a.py:1", closed_test="t::x")
        self.add("dfr-anchor", thread_comment_ids=["4700000003"])
        self.add("dfr-line", file_line="a.py:9")
        self.add("dfr-inpr", status="in-pr", pr="#7")
        self.add("dfr-unrelated", thread_comment_ids=["4700000009"], file_line="a.py:2", pr="#7")
        res = self.r.deferred_candidates(self.con)
        got = sorted((c["record_id"], c["signal"]) for c in res["candidates"])
        self.assertEqual(got, [("dfr-20261201-fu-4700000002", "done-twin"), ("dfr-anchor", "anchor-gone"),
                               ("dfr-dup-a", "duplicate"), ("dfr-dup-b", "duplicate"), ("dfr-inpr", "pr-merged"),
                               ("dfr-line", "anchor-gone")])
        self.assertEqual(self.status("dfr-dup-a"), "open")


if __name__ == "__main__":
    unittest.main()
