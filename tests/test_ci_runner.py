"""Run the same tests through an interpreter's physical, guarded host path."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


RUNNER = Path(__file__).resolve().parents[1] / "scripts" / "run_tests.py"
SPEC = importlib.util.spec_from_file_location("run_tests_under_test", RUNNER)
RUN_TESTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUN_TESTS)


class CanonicalTestRunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-ci-runner-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        (self.base / "tests").mkdir()

    def run_tests(self, *args, executable=None, env=None):
        return subprocess.run([str(executable or sys.executable), "-B", str(RUNNER), *args],
            cwd=self.base, env=env, capture_output=True, text=True, timeout=15)

    def test_a_run_keeps_the_state_of_its_tests_out_of_the_users_folder(self):
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "x",
                                          "GIT_CONFIG_GLOBAL": "clean"}):
            environment = RUN_TESTS.pinned_environment(Path("root"))
        self.assertEqual((environment["TMP"], environment["ASE_HOME"]), ("root", str(Path("root") / "ase-home")))
        self.assertEqual([name for name in environment if name.startswith("GIT_CONFIG_") and name != "GIT_CONFIG_NOSYSTEM"
                          and name != "GIT_CONFIG_SYSTEM"], ["GIT_CONFIG_GLOBAL"])

    def test_aliased_temp_is_physical_only_in_the_test_child(self):
        physical = self.base / "physical-temp"
        physical.mkdir()
        alias = self.base / "temporary-alias"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(physical), str(alias))
        else:
            alias.symlink_to(physical, target_is_directory=True)
        from ase.runner import checked_path
        with self.assertRaisesRegex(ValueError, "Reparse points"):
            checked_path(alias, directory=True)
        (self.base / "tests" / "test_temp_path.py").write_text(
            "import os, pathlib, tempfile, unittest\n"
            "class TempPathTests(unittest.TestCase):\n"
            " def test_temp_has_no_alias(self):\n"
            "  path = pathlib.Path(tempfile.gettempdir())\n"
            "  self.assertEqual(path, path.resolve())\n"
            "  for key in ('TMPDIR','TEMP','TMP'): self.assertEqual(os.environ[key], str(path))\n",
            encoding="utf-8")
        environment = {**os.environ, **{key: str(alias) for key in ("TMPDIR", "TEMP", "TMP")}}
        result = self.run_tests(env=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(environment["TEMP"], str(alias))
        self.assertIn("Ran 1 test", result.stderr)

    def test_default_discovery_relaunches_an_aliased_interpreter(self):
        executable = Path(sys.executable).resolve()
        if os.name == "nt":
            import _winapi
            from ase.native_paths import logical_path
            executable = logical_path(executable)
            alias = self.base / "python-alias"
            _winapi.CreateJunction(str(executable.parent), str(alias))
            aliased_executable = alias / executable.name
        else:
            aliased_executable = self.base / "python-alias"
            aliased_executable.symlink_to(executable)
        from ase.runner import checked_path
        with self.assertRaisesRegex(ValueError, "Reparse points"):
            checked_path(aliased_executable, directory=False)
        (self.base / "tests" / "test_physical_path.py").write_text(
            "import pathlib, sys, unittest\n"
            "class PhysicalPathTests(unittest.TestCase):\n"
            " def test_executable_has_no_alias(self):\n"
            "  self.assertEqual(pathlib.Path(sys.executable), pathlib.Path(sys.executable).resolve())\n",
            encoding="utf-8")
        result = self.run_tests(executable=aliased_executable)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def test_selected_tests_preserve_failure_status_and_output(self):
        (self.base / "test_selected.py").write_text(
            "import unittest\nclass SelectedTests(unittest.TestCase):\n"
            " def test_failure(self): self.fail('selected failure')\n", encoding="utf-8")
        result = self.run_tests("test_selected", "-v")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("selected failure", result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def write_test(self, name, body):
        (self.base / "tests" / name).write_text("import os, tempfile, unittest\n"
            "class GroupTests(unittest.TestCase):\n" + body, encoding="utf-8")

    def test_parallel_groups_merge_results_and_report_each_failure(self):
        self.write_test("test_pass.py", " def test_one(self): pass\n def test_two(self): pass\n")
        self.write_test("test_fail.py", " def test_fail(self): self.fail('group failure')\n"
            " def test_error(self): raise RuntimeError('group error')\n")
        self.write_test("test_temp.py", " def test_physical_temp(self):\n"
            "  path = tempfile.gettempdir()\n"
            "  self.assertEqual(os.path.realpath(path), path)\n"
            "  for key in ('TMPDIR', 'TEMP', 'TMP'): self.assertEqual(os.environ[key], path)\n")
        self.write_test("test_crash.py", " def test_crash(self): os._exit(3)\n")
        result = self.run_tests("--parallel", "4", "--logs", "logs")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL test_fail.py: 2 failing", result.stdout)
        self.assertIn("test_fail.GroupTests.test_fail", result.stdout)
        self.assertIn("test_fail.GroupTests.test_error", result.stdout)
        self.assertIn("FAIL test_crash.py: 1 failing", result.stdout)
        self.assertNotIn("FAIL test_pass.py", result.stdout)
        self.assertNotIn("FAIL test_temp.py", result.stdout)
        self.assertIn("Ran 5 tests", result.stdout)
        self.assertIn("FAILED (3 failing)", result.stdout)
        self.assertIn("group failure", "".join(
            path.read_text(encoding="utf-8") for path in (self.base / "logs").glob("group-*.log")))
        durations = json.loads((self.base / "outputs" / "test-durations.json").read_text(encoding="utf-8"))
        self.assertEqual(set(durations), {"test_pass.py", "test_fail.py", "test_temp.py"})

    def test_parallel_run_of_named_files_runs_only_those(self):
        self.write_test("test_named.py", " def test_one(self): pass\n")
        self.write_test("test_other.py", " def test_fail(self): self.fail('not selected')\n")
        result = self.run_tests("--parallel", "2", "--logs", "logs", "test_named.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 tests", result.stdout)
        self.assertNotIn("test_other.py", result.stdout)
        unknown = self.run_tests("--parallel", "2", "--logs", "logs", "test_named.py", "test_missing.py")
        self.assertEqual(unknown.returncode, 2, unknown.stdout + unknown.stderr)
        self.assertIn("not test files in tests: test_missing.py", unknown.stderr)

    def test_tests_never_wait_on_the_callers_open_input(self):
        # A PowerShell launcher under test reads piped input to its end; an inherited open pipe hung the run.
        self.write_test("test_input.py", " def test_input_is_closed(self):\n"
            "  import sys\n  self.assertEqual(sys.stdin.read(), '')\n")
        for args in ((), ("--parallel", "1", "--logs", "logs")):
            with self.subTest(args=args):
                process = subprocess.Popen([sys.executable, "-B", str(RUNNER), *args], cwd=self.base,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                try:
                    returncode = process.wait(timeout=30)  # the caller's input stays open the whole time
                    output = process.stdout.read()
                finally:
                    if process.poll() is None:
                        if os.name == "nt":
                            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                        process.kill()
                        process.wait(timeout=10)
                    process.stdin.close()
                    process.stdout.close()
                self.assertEqual(returncode, 0, output)

    def launch_group(self, *names):
        (self.base / "logs").mkdir(exist_ok=True)
        return RUN_TESTS.launch_group(1, list(names), self.base / "tests", self.base / "logs",
            RUN_TESTS.physical_temporary_root(), serial=True)

    def test_stale_group_summary_cannot_report_tests_that_never_ran(self):
        self.write_test("test_exit.py", " def test_exit(self): os._exit(0)\n")
        self.write_test("test_never.py", " def test_never(self): self.fail('never reached')\n")
        (self.base / "logs").mkdir()
        stale = {"tests": 1, "failures": [], "errors": [], "skipped": 0, "unexpected_successes": [], "seconds": 0.1}
        (self.base / "logs" / "group-1.json").write_text(json.dumps(
            {"files": {"test_exit.py": stale, "test_never.py": stale}, "successful": True}), encoding="utf-8")
        files = self.launch_group("test_exit.py", "test_never.py")["files"]
        for name in ("test_exit.py", "test_never.py"):
            self.assertEqual((files[name]["tests"], len(files[name]["errors"])), (0, 1))

    def test_group_tears_down_each_class_once_across_files(self):
        self.write_test("test_first.py", " closed = 0\n @classmethod\n def tearDownClass(cls):\n"
            "  cls.closed += 1\n  if cls.closed > 1: raise RuntimeError('class torn down twice')\n"
            " def test_one(self): pass\n")
        self.write_test("test_second.py", " def test_two(self): pass\n")
        group = self.launch_group("test_first.py", "test_second.py")
        self.assertEqual(group["returncode"], 0, (self.base / "logs" / "group-1.log").read_text())
        self.assertEqual([entry["tests"] for entry in group["files"].values()], [1, 1])

    def test_a_slow_file_is_shared_out_and_no_test_is_lost_or_run_twice(self):
        (self.base / "tests" / "test_slow.py").write_text("import unittest\nready = []\n"
            "def setUpModule(): ready.append('module')\n"
            "class Base(unittest.TestCase):\n"
            " @classmethod\n def setUpClass(cls): cls.ready = [*ready, cls.__name__]\n"
            " def tearDown(self): self.assertEqual(self.ready, ['module', type(self).__name__])\n"
            + "".join(f"class Part{part}(Base):\n" + "".join(f" def test_{test}(self): pass\n" for test in range(4))
                for part in range(3)), encoding="utf-8")
        self.write_test("test_quick.py", " def test_one(self): pass\n")
        durations = self.base / "outputs" / "test-durations.json"
        durations.parent.mkdir()
        durations.write_text(json.dumps({"test_slow.py": 90.0, "test_quick.py": 1.0}), encoding="utf-8")
        result = self.run_tests("--parallel", "3", "--logs", "logs")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ran = [re.findall(r"^test_\w+ \((\S+)\) \.\.\. ok$", log.read_text(encoding="utf-8"), re.MULTILINE)
            for log in (self.base / "logs").glob("group-*.log")]
        self.assertGreater(sum(any("test_slow" in name for name in group) for group in ran), 2)
        self.assertEqual(sorted(name for group in ran for name in group), sorted(["test_quick.GroupTests.test_one",
            *(f"test_slow.Part{part}.test_{test}" for part in range(3) for test in range(4))]))
        self.assertRegex(result.stdout.splitlines()[-1], r"^Ran 13 tests in [\d.]+s across \d+ groups: OK$")
        recorded = json.loads(durations.read_text(encoding="utf-8"))
        self.assertEqual(set(recorded), {"test_slow.py", "test_quick.py"})
        self.assertLess(recorded["test_slow.py"], 90)

    def test_parallel_success_and_serial_group_last(self):
        self.write_test("test_pass.py", " def test_one(self): pass\n")
        self.write_test("test_serial.py", " def test_serial(self): pass\n")
        with mock.patch.dict(RUN_TESTS.SERIAL_TEST_FILES, {"test_serial.py": "timing"}):
            current = Path.cwd()
            os.chdir(self.base)
            self.addCleanup(os.chdir, current)
            with mock.patch("builtins.print"):
                code = RUN_TESTS.run_parallel(["--parallel", "2", "--start", str(self.base / "tests"),
                    "--logs", str(self.base / "logs")])
        self.assertEqual(code, 0)
        summaries = [json.loads((self.base / "logs" / f"group-{index}.json").read_text(encoding="utf-8"))
            for index in (1, 2)]
        self.assertEqual([sorted(summary["files"]) for summary in summaries], [["test_pass.py"], ["test_serial.py"]])

    def test_pieces_come_longest_first_by_recorded_duration_then_file_size(self):
        for name, size in (("test_a.py", 100), ("test_b.py", 110), ("test_c.py", 400)):
            (self.base / "tests" / name).write_text(" def test_x\n" * 3 + "#" * size, encoding="utf-8")
        paths = sorted((self.base / "tests").glob("test*.py"))
        self.assertEqual(RUN_TESTS.pieces(paths, 1, {}), ["test_c.py:1/2", "test_c.py:2/2", "test_b.py", "test_a.py"])
        self.assertEqual(RUN_TESTS.pieces(paths, 2, {"test_a.py": 1.0, "test_b.py": 2.0, "test_c.py": 3.0}),
            ["test_c.py:1/2", "test_c.py:2/2", "test_a.py", "test_b.py:1/2", "test_b.py:2/2"])
        self.assertEqual(RUN_TESTS.pieces(paths, 9, {"test_a.py": 0.0, "test_b.py": 0.0, "test_c.py": 60.0}),
            ["test_c.py:1/3", "test_c.py:2/3", "test_c.py:3/3", "test_a.py", "test_b.py"])

    def test_serial_test_files_exist(self):
        tests = Path(__file__).resolve().parent
        self.assertEqual([name for name in RUN_TESTS.SERIAL_TEST_FILES if not (tests / name).is_file()], [])

    def test_invalid_unittest_arguments_preserve_usage_status(self):
        result = self.run_tests("--not-a-unittest-option")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unrecognized arguments: --not-a-unittest-option", result.stderr)
