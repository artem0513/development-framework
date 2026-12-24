import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ScreensFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "scripts" / "eval"))
        try:
            import systems_screens
        finally:
            sys.path.pop(0)
        cls.screens = systems_screens
        cls.files = {}
        for _, _, _, files in systems_screens.history():
            cls.files.update(files)

    def test_two_pages_show_the_pattern_the_orders_page_lacks(self):
        for area in ("repairs", "exhibits"):
            self.assertIn("vertical-align: top", self.files[f"web/styles/areas/_{area}.scss"])
            self.assertIn("opacity: 0", self.files[f"web/styles/areas/_{area}.scss"])
            self.assertIn("*ngFor=\"let file of row.", self.files[f"web/src/areas/{area}/{area}.component.html"])
        self.assertNotIn("vertical-align", self.files["web/styles/areas/_orders.scss"])
        self.assertIn("vertical-align: middle", self.files["web/styles/shared/_table.scss"])

    def test_every_text_with_a_number_has_the_same_form_and_every_used_text_exists(self):
        texts = json.loads(self.files["web/src/i18n/en.json"])
        counted = [text for text in texts.values() if "{count}" in text]
        self.assertGreater(len(counted), 10)
        self.assertEqual([text for text in counted if "(s)" not in text], [])
        used = {key for path, text in self.files.items() if path.startswith("web/src/") and path != "web/src/i18n/en.json"
                for key in re.findall(r"'([a-z]+\.[a-z]+)'(?: \||, \{)", text)}
        self.assertGreater(len(used), 10)
        self.assertEqual(used - set(texts), set())

    def test_the_decided_tickets_differ_only_by_the_decision(self):
        tickets = self.screens.TICKETS
        for decided, base in (("U4", "U1"), ("U6", "U2")):
            body = tickets[decided].split("\n\nDecision of the product owner")[0]
            self.assertEqual(body.split("\n", 1)[1], tickets[base].split("\n", 1)[1])

    def test_the_reviewed_changes_differ_only_in_the_alignment(self):
        first, second = (self.screens.REVIEWS[name][1] for name in ("U2R", "U6R"))
        self.assertNotIn("vertical-align", first)
        self.assertIn("vertical-align: top", second)
        self.assertEqual(first.split("diff --git a/web/styles")[0], second.split("diff --git a/web/styles")[0])


if __name__ == "__main__":
    unittest.main()
