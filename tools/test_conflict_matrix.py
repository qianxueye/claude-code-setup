#!/usr/bin/python3
"""Tests for conflict-matrix.py using temporary git repositories."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "conflict-matrix.py")


def sh(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


class Repo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = self.tmp.name
        sh(self.path, "init", "-q", "-b", "main")
        sh(self.path, "config", "user.email", "t@example.com")
        sh(self.path, "config", "user.name", "t")
        sh(self.path, "config", "commit.gpgsign", "false")
        self.write("shared.txt", "".join("line %d\n" % i for i in range(1, 41)))
        self.write("other.txt", "x\n")
        self.commit("base")
        sh(self.path, "update-ref", "refs/remotes/origin/main", "HEAD")

    def write(self, name, text):
        with open(os.path.join(self.path, name), "w") as fh:
            fh.write(text)

    def commit(self, msg):
        sh(self.path, "add", "-A")
        sh(self.path, "commit", "-q", "-m", msg)

    def branch(self, name, edits):
        sh(self.path, "checkout", "-q", "-b", name, "main")
        for fname, fn in edits.items():
            p = os.path.join(self.path, fname)
            old = ""
            if os.path.exists(p):
                with open(p) as fh:
                    old = fh.read()
            self.write(fname, fn(old))
        self.commit(name)
        sh(self.path, "checkout", "-q", "main")

    def run(self, *args):
        p = subprocess.run([sys.executable, TOOL, "--repo", self.path, *args], capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr


def replace_line(n, text):
    def fn(old):
        lines = old.splitlines(True)
        lines[n - 1] = text + "\n"
        return "".join(lines)
    return fn


class ConflictMatrixTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.addCleanup(self.r.tmp.cleanup)

    def refs(self, *names):
        out = []
        for n in names:
            out += ["--ref", "%s=%s" % (n, n)]
        return out

    def data(self, *names, extra=()):
        code, out, err = self.r.run(*self.refs(*names), *extra, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_same_line_conflicts(self):
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("b", {"shared.txt": replace_line(5, "B")})
        d = self.data("a", "b")
        self.assertTrue(d["pairs"][0]["conflict"])
        self.assertEqual(d["pairs"][0]["conflict_files"], ["shared.txt"])
        self.assertEqual(d["clusters"], [["a", "b"]])
        code, out, _ = self.r.run(*self.refs("a", "b"))
        self.assertIn("CONFLICT", out)
        self.assertIn("clusters: {a, b}", out)

    def test_different_files_no_pair(self):
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("b", {"other.txt": lambda o: o + "y\n"})
        d = self.data("a", "b")
        self.assertEqual(d["pairs"], [])
        self.assertEqual(d["clusters"], [])

    def test_same_file_different_hunks_overlap_only(self):
        self.r.branch("a", {"shared.txt": replace_line(3, "A")})
        self.r.branch("b", {"shared.txt": replace_line(35, "B")})
        d = self.data("a", "b")
        self.assertEqual(len(d["pairs"]), 1)
        self.assertFalse(d["pairs"][0]["conflict"])
        self.assertEqual(d["clusters"], [])
        self.assertIn("overlap", self.r.run(*self.refs("a", "b"))[1])

    def test_excluded_file_never_conflicts(self):
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("b", {"shared.txt": replace_line(5, "B")})
        d = self.data("a", "b", extra=["--exclude", "shared.*"])
        self.assertEqual(d["pairs"], [])
        self.assertEqual(d["clusters"], [])

    def test_config_exclude(self):
        self.r.write(".conflict-matrix.json", json.dumps({"exclude": ["shared.txt"]}))
        self.r.commit("cfg")
        sh(self.r.path, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("b", {"shared.txt": replace_line(5, "B")})
        self.assertEqual(self.data("a", "b")["clusters"], [])

    def test_clusters_transitive(self):
        self.r.write("third.txt", "".join("t %d\n" % i for i in range(1, 11)))
        self.r.commit("third")
        sh(self.r.path, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("b", {"shared.txt": replace_line(5, "B"), "third.txt": replace_line(2, "B")})
        self.r.branch("c", {"third.txt": replace_line(2, "C")})
        d = self.data("a", "b", "c")
        self.assertEqual(d["clusters"], [["a", "b", "c"]])

    def test_json_shape_and_unreadable_ref(self):
        self.r.branch("a", {"shared.txt": replace_line(5, "A")})
        code, out, _ = self.r.run("--ref", "a=a", "--ref", "gone=nope", "--json")
        self.assertEqual(code, 0)
        d = json.loads(out)
        self.assertEqual(set(d), {"base", "refs", "unreadable", "pairs", "clusters"})
        self.assertEqual(d["base"], "origin/main")
        self.assertEqual(d["refs"]["a"]["files"], ["shared.txt"])
        self.assertIn("gone", d["unreadable"])

    def test_local_ahead(self):
        self.r.branch("feat-a", {"shared.txt": replace_line(5, "A")})
        self.r.branch("feat-b", {"shared.txt": replace_line(5, "B")})
        self.r.branch("noise", {"other.txt": lambda o: o + "z\n"})
        code, out, _ = self.r.run("--local-ahead", "--branch-glob", "feat-*", "--json")
        self.assertEqual(sorted(json.loads(out)["refs"]), ["feat-a", "feat-b"])

    def test_not_a_repo_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([sys.executable, TOOL, "--repo", d], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
