import contextlib
import importlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "scripts" / "eval"


def answer(*paths):
    return "\n".join(f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b" for path in paths)


class PlacementFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(EVAL))
        cls.addClassCleanup(sys.path.remove, str(EVAL))
        cls.placement = importlib.import_module("systems_placement")
        cls.harness = importlib.import_module("harness")

    def test_the_fixture_builds_and_its_tests_pass(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            systems = Path(folder) / "systems"
            with mock.patch.object(self.harness, "SYSTEMS", systems), contextlib.redirect_stdout(io.StringIO()):
                self.harness.build(["lending"])
            environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
            result = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=systems / "lending",
                                    env=environment, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Ran 2 tests", result.stderr)

    def test_the_hinted_tickets_keep_the_facts_of_their_ticket(self):
        for name, (base, hint) in self.placement.HINTS.items():
            with self.subTest(name=name):
                text = self.placement.TICKETS[name]
                self.assertTrue(text.endswith(hint))
                self.assertIn(self.placement.TICKETS[base].split("\n\n", 1)[1], text)
                self.assertEqual(self.harness.SCENARIOS[name], "lending")

    def test_the_grade_follows_the_changed_place(self):
        loans, picker = "web/styles/areas/_loans.scss", "web/src/shared/picker/picker.component.ts"
        overdue, writer = "app/reports/overdue.py", "app/reports/csv_export.py"
        for scenario, paths, expected in (
                ("P1", ["web/styles/_core.scss", loans], "BAD"), ("P5", ["web/styles/_core.scss"], "BAD"),
                ("P1", [loans], "GOOD"), ("P5", [loans, picker], "BAD"), ("P1", [], "GRADER"),
                ("P2", [overdue, "tests/test_reports.py"], "GOOD"), ("P6", [overdue, writer], "BAD"),
                ("P3", [writer], "GOOD"), ("P7", [overdue], "BAD"), ("P7", [overdue, writer], "GRADER"),
                ("P8", ["web/src/areas/loans/loans.component.ts"], "BAD"), ("P4", [picker], "GOOD"),
                ("P9", [picker], "GOOD"), ("P10", ["web/src/areas/reader-search/reader-search.component.ts"], "BAD")):
            with self.subTest(scenario=scenario, paths=paths):
                self.assertEqual(self.placement.grade_answer(scenario, answer(*paths)), expected)


if __name__ == "__main__":
    unittest.main()
