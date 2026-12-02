from contextlib import ExitStack
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("node_check", Path(__file__).resolve().parent / "node-check.py")
node_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_check)


class NodeCheckPruneTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.host = {"local": True, "nc": "cache home"}
        self.nc = self.home / self.host["nc"]
        self.wt = self.nc / "wt"
        self.wt.mkdir(parents=True)
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        self.df = bin_dir / "df"
        stack.enter_context(patch.dict(os.environ, HOME=str(self.home), PATH=f"{bin_dir}:{os.environ['PATH']}"))
        os.environ.pop("NODE_CHECK_WT_IDLE_HOURS", None)
        os.environ.pop("NODE_CHECK_WT_MIN_FREE_GB", None)
        self.stub_df("free=120")

    def stub_df(self, body):
        self.df.write_text(
            '#!/bin/sh\n'
            '[ "$1" = -Pk ] && [ "$2" = "$HOME/cache home" ] || exit 2\n'
            f'{body}\n'
            'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n"\n'
            'printf "/dev/test 0 0 %s 0%% /\\n" "$((free * 1024 * 1024))"\n'
        )
        self.df.chmod(0o755)

    def make_workdir(self, key, hours):
        directory = self.wt / key
        directory.mkdir()
        (directory / "file").touch()
        last_use = time.time() - hours * 3600
        os.utime(directory, (last_use, last_use))

    def make_lock(self, name, key, pid):
        lock = self.nc / name
        lock.mkdir()
        (lock / "pid").write_text(f"{pid}\n")
        (lock / "key").write_text(f"{key}\n")

    def prune(self, current="current"):
        with io.StringIO() as log:
            node_check.prune_wt(self.host, "local-test", current, log)
            return log.getvalue()

    def remaining(self):
        return {directory.name for directory in self.wt.iterdir()}

    def test_idle_prune_keeps_current_live_and_recent_workdirs(self):
        for key, hours in [("current", 24), ("live.s1", 24), ("dead.s2", 24), ("idle", 13), ("recent", 11)]:
            self.make_workdir(key, hours)
        self.make_lock("lock.1", "live.s1", os.getpid())
        self.make_lock("lock.2", "dead.s2", 2**30)

        self.assertEqual(self.prune(), "wt prune local-test: removed 2 (idle), 0 (space), free 120G\n")
        self.assertEqual(self.remaining(), {"current", "live.s1", "recent"})

    def test_space_prune_runs_after_idle_and_stops_at_threshold(self):
        for key, hours in [("current", 24), ("live.s1", 24), ("idle", 13),
                           ("oldest", 8), ("next", 4), ("newest", 1)]:
            self.make_workdir(key, hours)
        self.make_lock("lock.1", "live.s1", os.getpid())
        self.stub_df('''
[ ! -d "$2/wt/idle" ] || exit 3
[ -d "$2/wt/current" ] && [ -d "$2/wt/live.s1" ] || exit 4
free=80
[ -d "$2/wt/oldest" ] || free=$((free + 10))
if [ ! -d "$2/wt/next" ]; then
    [ ! -d "$2/wt/oldest" ] || exit 5
    free=$((free + 10))
fi
''')

        self.assertEqual(self.prune(), "wt prune local-test: removed 1 (idle), 2 (space), free 100G\n")
        self.assertEqual(self.remaining(), {"current", "live.s1", "newest"})

    def test_environment_overrides_both_thresholds(self):
        self.make_workdir("custom-idle", 4)
        self.make_workdir("custom-recent", 1)
        self.stub_df("free=60")

        with patch.dict(os.environ, NODE_CHECK_WT_IDLE_HOURS="3", NODE_CHECK_WT_MIN_FREE_GB="50"):
            self.assertEqual(self.prune(), "wt prune local-test: removed 1 (idle), 0 (space), free 60G\n")
        self.assertEqual(self.remaining(), {"custom-recent"})

    def test_space_prune_stops_when_only_protected_workdirs_remain(self):
        self.make_workdir("current", 24)
        self.make_workdir("live", 24)
        self.make_lock("lock", "live", os.getpid())
        self.stub_df("free=10")

        self.assertEqual(self.prune(), "wt prune local-test: removed 0 (idle), 0 (space), free 10G\n")
        self.assertEqual(self.remaining(), {"current", "live"})

    def test_acquire_registers_the_slot_specific_key(self):
        self.make_lock("lock", "other", os.getpid())
        with patch.object(node_check, "probe_load", return_value=(0, "")), patch.object(node_check, "slots", return_value=2):
            _, _, holder, slot = node_check.acquire({"local-test": self.host}, "local-test", 0, "tree")

        try:
            self.assertEqual(slot, 1)
            self.assertEqual((self.nc / "lock.1" / "key").read_text(), "tree.s1\n")
            self.make_workdir("tree.s1", 24)
            self.assertEqual(self.prune(), "wt prune local-test: removed 0 (idle), 0 (space), free 120G\n")
            self.assertEqual(self.remaining(), {"tree.s1"})
        finally:
            holder.stdin.close()
            holder.stdout.close()
            holder.wait()

    def test_probe_failure_is_logged_on_one_line(self):
        self.stub_df("exit 9")

        line, = self.prune().splitlines()
        self.assertIn("wt prune local-test: failed (exit 1)", line)
        self.assertIn("returned non-zero exit status 9", line)

    def test_live_lock_without_key_prevents_deletion(self):
        self.make_workdir("idle", 24)
        self.make_lock("lock", "idle", os.getpid())
        (self.nc / "lock" / "key").unlink()

        self.assertIn("wt prune local-test: failed", self.prune())
        self.assertEqual(self.remaining(), {"idle"})
