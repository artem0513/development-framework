"""Run unittest with a physical interpreter path, preserving its result.

Hosted Python installations may expose an interpreter through a symlink. Test
fixtures pin sys.executable as a trusted host executable, whose existing path
guards deliberately reject aliases. Resolve only this launcher-selected Python;
runtime validation of configured host paths remains unchanged. Likewise, pin
the child test process's temporary root to its physical path: hosted Windows
TEMP may use an 8.3 spelling that deliberately fails lexical identity guards.

With --parallel N the test files (all of them, or only the file names given
after the options) are split into groups by the durations recorded
by earlier parallel runs (file size when none is recorded).
Each group runs in its own process and writes its own log; files in
SERIAL_TEST_FILES run afterwards in one final group, alone, because their
timing or launcher checks are sensitive to load. Groups share the same physical
temporary root as a serial run: every test creates its own unique temporary
directory, and a nested per-group root would push the deepest task paths past
the Windows path length limit.

Test processes get an empty, closed input, as in publish_public.py: a
PowerShell launcher under test forwards piped input and reads it to its end,
so a caller's open input pipe (an agent's or CI shell) hung the run forever.
Only a sequential run from a terminal keeps it, for interactive debugging.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
import warnings


SERIAL_TEST_FILES = {
    "test_process_ownership.py": "Windows job-object and process-tree timing",
    "test_runner.py": "subprocess timeouts and Windows job-object timing",
    "test_project_local_install.py": "PowerShell launchers under the caller's execution policy",
}
INJECTED_GIT_SETTINGS = re.compile(r"GIT_CONFIG_(?:COUNT|PARAMETERS|KEY_\d+|VALUE_\d+)$")
GROUP_CHILD_FLAG = "--run-test-files"
DURATIONS_FILE = Path("outputs") / "test-durations.json"
LOGS_ROOT = Path("outputs") / "test-runs"
RUN_STAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"


def physical_temporary_root():
    return Path(tempfile.gettempdir()).resolve(strict=True)


def pinned_environment(temporary_root):
    environment = {key: value for key, value in os.environ.items() if not INJECTED_GIT_SETTINGS.match(key.upper())}
    environment.update({key: str(temporary_root) for key in ("TMPDIR", "TEMP", "TMP")}, ASE_HOME=str(Path(temporary_root) / "ase-home"))
    return environment


def interpreter():
    return str(Path(sys.executable).resolve(strict=True))


def main():
    args = sys.argv[1:]
    if args[:1] == [GROUP_CHILD_FLAG]:
        return run_group(args[1], args[2], args[3:])
    if any(arg == "--parallel" or arg.startswith("--parallel=") for arg in args):
        return run_parallel(args)
    args = args or ["discover", "-s", "tests", "-v"]
    # A terminal stays available for breakpoint(); it is not piped input, so a launcher does not wait on it.
    interactive = sys.stdin is not None and sys.stdin.isatty()
    return subprocess.call([interpreter(), "-B", "-m", "unittest", *args],
        stdin=None if interactive else subprocess.DEVNULL, env=pinned_environment(physical_temporary_root()))


def cases(suite):
    for test in suite:
        yield from cases(test) if isinstance(test, unittest.TestSuite) else (test,)


def load(start, piece):
    name, _, part = piece.partition(":")
    index, count = map(int, (part or "1/1").split("/"))
    tests = list(cases(unittest.TestLoader().discover(start, pattern=name, top_level_dir=start)))
    return unittest.TestSuite(tests[len(tests) * (index - 1) // count:len(tests) * index // count])


def run_group(summary_path, start, names):
    sys.path.insert(0, os.getcwd())
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    runner = unittest.TextTestRunner(verbosity=2, warnings=None if sys.warnoptions else "default")
    files, results = {}, []
    began = time.perf_counter()
    if runner.warnings:
        warnings.simplefilter(runner.warnings)
    for name in names:
        result = unittest.TextTestResult(runner.stream, runner.descriptions, runner.verbosity)
        results.append(result)
        file_began = time.perf_counter()
        result.startTestRun()
        try:
            load(start, name)(result)
        finally:
            result.stopTestRun()
        files[name] = {
            "tests": result.testsRun,
            "failures": [test.id() for test, _ in result.failures],
            "errors": [test.id() for test, _ in result.errors],
            "skipped": len(result.skipped),
            "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
            "seconds": round(time.perf_counter() - file_began, 3),
        }
    elapsed = time.perf_counter() - began
    for result in results:
        result.printErrors()
    tests = sum(result.testsRun for result in results)
    successful = all(result.wasSuccessful() for result in results)
    runner.stream.writeln(unittest.TextTestResult.separator2)
    runner.stream.writeln(f"Ran {tests} test{'s' if tests != 1 else ''} in {elapsed:.3f}s")
    runner.stream.writeln()
    runner.stream.writeln("OK" if successful else "FAILED")
    Path(summary_path).write_text(json.dumps({"files": files, "successful": successful}, indent=2), encoding="utf-8")
    return 0 if successful else 1


def recorded_durations():
    try:
        recorded = json.loads(DURATIONS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {name: float(seconds) for name, seconds in recorded.items()
        if isinstance(seconds, (int, float)) and seconds >= 0} if isinstance(recorded, dict) else {}


def pieces(paths, count, durations):
    sizes = {path.name: max(path.stat().st_size, 1) for path in paths}
    known = [path.name for path in paths if path.name in durations]
    seconds_per_byte = (sum(durations[name] for name in known) / sum(sizes[name] for name in known)
        if known and sum(durations[name] for name in known) > 0 else 1.0)
    weight = {path.name: durations.get(path.name, sizes[path.name] * seconds_per_byte) for path in paths}
    share = sum(weight.values()) / count / 2
    found = []
    for path in paths:
        tests = len(re.findall(rb"^\s+def test", path.read_bytes(), re.MULTILINE))
        parts = max(min(math.ceil(weight[path.name] / share), tests), 1) if share else 1
        found.extend((-weight[path.name] / parts, path.name + (f":{part}/{parts}" if parts > 1 else ""))
            for part in range(1, parts + 1))
    return [piece for _, piece in sorted(found)]


def launch_group(index, names, start, logs, temporary_root, serial=False):
    summary = (logs / f"group-{index}.json").resolve()
    log = logs / f"group-{index}.log"
    summary.unlink(missing_ok=True)
    began = time.perf_counter()
    with log.open("w", encoding="utf-8") as output:
        command = [interpreter(), "-B", str(Path(__file__).resolve()), GROUP_CHILD_FLAG, str(summary), str(start)]
        returncode = subprocess.call([*command, *names], stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, env=pinned_environment(temporary_root))
    try:
        recorded = json.loads(summary.read_text(encoding="utf-8"))["files"]
        files = {name: recorded[name] for name in names if name in recorded}
    except (OSError, ValueError, KeyError, TypeError):
        files = {}
    missing = [name for name in names if name not in files]
    for name in missing:
        error = f"{name}: group exited {returncode} without a result, see its log"
        files[name] = {"tests": 0, "failures": [], "errors": [error], "skipped": 0, "unexpected_successes": [],
            "seconds": None}
    return {"index": index, "serial": serial, "files": files, "returncode": returncode, "log": str(log),
        "seconds": round(time.perf_counter() - began, 1)}


def run_parallel(argv):
    parser = argparse.ArgumentParser(prog="run_tests.py", description="Run the test files in parallel groups.")
    parser.add_argument("--parallel", type=int, required=True, metavar="N", help="number of concurrent processes; "
                        "they take the files longest first, and a slow file in parts: test_a.py:2/3 is the second third of its tests")
    parser.add_argument("--start", default="tests", help="test directory (default: tests)")
    parser.add_argument("--logs", type=Path, help="directory for group logs (default: outputs/test-runs/<time>)")
    parser.add_argument("files", nargs="*", metavar="FILE", help="test file names to run (default: every test*.py)")
    args = parser.parse_args(argv)
    if args.parallel < 1:
        parser.error("--parallel must be at least 1")
    start = Path(args.start).resolve(strict=True)
    paths = sorted(start.glob("test*.py"))
    if not paths:
        parser.error(f"no test files in {args.start}")
    if args.files:
        unknown = sorted(set(args.files) - {path.name for path in paths})
        if unknown:
            parser.error(f"not test files in {args.start}: {', '.join(unknown)}")
        paths = [path for path in paths if path.name in set(args.files)]
    logs = args.logs or LOGS_ROOT / datetime.now(timezone.utc).strftime(RUN_STAMP_FORMAT)
    logs.mkdir(parents=True, exist_ok=True)
    temporary_root = physical_temporary_root()
    serial = sorted(path.name for path in paths if path.name in SERIAL_TEST_FILES)
    groups = pieces([path for path in paths if path.name not in SERIAL_TEST_FILES], args.parallel, recorded_durations())
    began = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        results = list(pool.map(lambda item: launch_group(item[0], [item[1]], start, logs, temporary_root),
            enumerate(groups, 1)))
    if serial:
        results.append(launch_group(len(groups) + 1, serial, start, logs, temporary_root, serial=True))
    return report(results, time.perf_counter() - began)


def report(results, elapsed):
    durations, seconds, problems = recorded_durations(), {}, {}
    total = failed = 0
    for group in results:
        files = group["files"]
        tests = sum(entry["tests"] for entry in files.values())
        bad = {name: entry["failures"] + entry["errors"] + entry["unexpected_successes"] for name, entry in files.items()
            if entry["failures"] or entry["errors"] or entry["unexpected_successes"]}
        total += tests
        failed += sum(len(entry) for entry in bad.values())
        if group["returncode"] != 0 and not bad:
            problems[f"group {group['index']}"] = [f"exited {group['returncode']} with no failing test"]
        for name, entry in files.items():
            file = name.partition(":")[0]
            seconds.setdefault(file, []).append(entry["seconds"])
            if name in bad:
                problems.setdefault(file, []).extend(bad[name])
        print(f"group {group['index']} ({'serial' if group['serial'] else 'parallel'}): {' '.join(files)}, "
            f"{tests} tests, {len(bad)} failing files, "
            f"exit {group['returncode']}, {group['seconds']}s, log {group['log']}")
    durations.update({name: round(sum(parts), 3) for name, parts in seconds.items() if None not in parts})
    try:
        DURATIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        DURATIONS_FILE.write_text(json.dumps(dict(sorted(durations.items())), indent=2), encoding="utf-8")
    except OSError as error:
        print(f"durations not recorded: {error}", file=sys.stderr)
    for name, tests in problems.items():
        print(f"FAIL {name}: {len(tests)} failing")
        for test in tests:
            print(f"  {test}")
    successful = not problems and all(group["returncode"] == 0 for group in results)
    print(f"Ran {total} tests in {elapsed:.1f}s across {len(results)} groups: "
        f"{'OK' if successful else f'FAILED ({failed} failing)'}")
    return 0 if successful else 1


if __name__ == "__main__":
    raise SystemExit(main())
