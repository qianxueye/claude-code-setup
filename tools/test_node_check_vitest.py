from pathlib import Path
import importlib.util
import unittest

spec = importlib.util.spec_from_file_location("node_check", Path(__file__).resolve().parent / "node-check.py")
node_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_check)


class VitestWorkerCapTests(unittest.TestCase):
    def test_related_run_lowers_the_minimum_with_the_maximum(self):
        script = node_check.script_web(["webadmin/src/a.ts"], [])
        self.assertIn(node_check.MIN_WORKERS + " --maxWorkers=4", script)

    def test_vitest_run_lowers_the_minimum_with_the_maximum(self):
        self.assertIn("vitest run %s --maxWorkers=4 " % node_check.MIN_WORKERS, node_check.script_test("vitest", ["webadmin/tests/a.test.ts"]))

    def test_caller_maximum_is_not_duplicated(self):
        script = node_check.script_test("vitest", ["--maxWorkers=2", "tests/a.test.ts"])
        self.assertEqual(script.count("--maxWorkers"), 1)
        self.assertIn(node_check.MIN_WORKERS, script)


if __name__ == "__main__":
    unittest.main()
