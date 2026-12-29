import json
from pathlib import Path
import subprocess
import unittest

from ase import obligations, remote_report, remote_work
from ase.obligations import HEADS_KIND
from ase.remote_report import AGAIN
from ase.review.hunks import load_patterns
from ase.state import read_record
from test_remote_work import NEXT_SHA, SHA, RemoteWorkTestCase, steps

LIST = "def rows():\n    return load()\n"
SORTED = "def rows():\n    return sorted(load())\n"
TEST = {"tests/test_list.py": (None, "def test_newest_first():\n    assert rows() == [2, 1]\n")}
CHANGE = {"orders/list.py": (LIST, SORTED)}
LOOKED = steps(4)
SAID = "COMMENTS ADDED: 0\nTESTS ADDED: 1, test_newest_first"
KEY = "ghp_" + "aB3dE5fG7hJ9kL1mN2pQ4rS6tU8vW0xY"


class ReportTests(RemoteWorkTestCase):
    def setUp(self):
        super().setUp()
        self.approved()
        self.there = self.base / "there"
        self.there.mkdir()

    def there_git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.there), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                               "core.autocrlf=false", *arguments], capture_output=True, check=True).stdout.decode("utf-8")

    def diff(self, *changes, options=("-c", "core.quotepath=off"), total=True):
        files = {name: texts for change in changes for name, texts in change.items()}
        self.there_git("init", "-q", "-b", "main")
        for side in (0, 1):
            for name, texts in files.items():
                path = self.there / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if texts[side] is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(texts[side].encode("utf-8"))
            self.there_git("add", "-A", "-f")
            self.there_git("commit", "-q", "--allow-empty", "-m", "side")
        printed = self.there_git(*options, "diff", *(["--shortstat"] if total else []), "--patch", "HEAD~1..HEAD")
        self.there_git("rm", "-r", "-q", "-f", "--ignore-unmatch", ".")
        self.there_git("commit", "-q", "--allow-empty", "-m", "empty")
        return printed

    def report(self, *parts, sha=SHA, head=True, **options):
        self.log.write_text("\n".join([*([f"Commit {sha}"] if head else []), *parts]), encoding="utf-8", newline="")
        return remote_report.accept(self.store, "sort", "orders-app", sha=sha, log=str(self.log), **options)

    def items(self):
        return [item["problem"] for item in remote_report.report_items(self.store, "sort", ["orders-app"])]

    def test_a_clean_report_is_accepted_and_sets_the_commit(self):
        self.assertIn("was not checked", self.items()[0])
        self.assertIn("report orders-app: what the assistant there reported", "\n".join(self.gate()["blocked_reasons"]))
        printed = self.diff(CHANGE, TEST)
        for text in (printed, "```diff\n" + printed + "```\nDone\n- nothing else\n", printed.replace("\n", "\r\n"),
                     "".join("  " + line for line in printed.splitlines(keepends=True)), printed + printed, printed.replace("\n \n", "\n\n") + "- one\n- two\n"):
            with self.subTest(text[:20]):
                self.assertEqual(self.report(text)["status"], "ACCEPTED")
        self.assertEqual(self.items(), [])
        self.assertEqual(read_record(self.store.db, HEADS_KIND, "sort")["payload"]["orders-app"]["sha"], SHA)

    def test_each_fault_goes_back_with_a_ready_text(self):
        quiet = {"orders/list.py": (LIST, SORTED.replace("    return", "    # newest first\n    return"))}
        kept = "def test_a():\n    assert a()\n"
        cases = [((quiet, TEST), "1. Remove the comment you added in orders/list.py: # newest first"),
                 ((CHANGE, {"tests/test_list.py": (kept, "@pytest.mark.skip\n" + kept)}), "1. Do not skip or switch off a test: tests/test_list.py."),
                 ((CHANGE, TEST, {"tests/test_old.py": (kept, None)}), "1. Do not delete a test: tests/test_old.py. If it was a repeat, name the test that keeps each input and result."),
                 ((CHANGE, TEST, {"tests/test_old.py": (kept, None), "old/a.txt": (None, kept)}), "1. Do not delete a test: tests/test_old.py. If it was a repeat"),
                 ((CHANGE, {"tests/test_list.py": (kept + "\n\n" + kept.replace("a()", "b()"), kept)}), "1. Do not take checks out of a test"),
                 ((CHANGE,), "1. No test file changed"),
                 ((CHANGE, TEST, {"config/.env": (None, "A=1\n")}), "1. Take the file with keys out of the change: config/.env.")]
        for changes, expected in cases:
            with self.subTest(expected):
                answer = self.report(self.diff(*changes))
                self.assertEqual((answer["status"], len(answer["problems"])), ("SEND_BACK", 1), answer)
                self.assertIn("\n" + expected, answer["send"])
                self.assertIn("Then commit, run the checks again at that commit", answer["send"])
                self.assertEqual(self.items(), ["send back to the assistant there: " + answer["problems"][0]])
        gone = self.diff(CHANGE, TEST, {"config/.env": ("A=1\n", None), "web/.env": ("A=1\n", "A=1\nB=2\n")})
        self.assertEqual(self.report(gone)["status"], "ACCEPTED")

    def test_added_comments_are_found_in_parts_of_files(self):
        long = "\n".join(f"        step_{number}()" for number in range(8))
        cases = {
            "a/cents.py": ("def one():\n    def two():\n" + long + "\n        total = 1\n        more()\n    return two\n\n", "# cents",
                           lambda text: text.replace("total = 1", "total = 2  # cents")),
            "a/deep.py": (f"class A:\n    def one(self):\n        for item in self:\n            if item:\n                yield item\n\n    def two(self):\n{long}\n",
                          "# load again", lambda text: text.replace("    def two(self):\n", "    def two(self):\n        # load again\n")),
            "a/doc.py": ("def one():\n    \"\"\"Long\n    text\n    here\n    more\n    \"\"\"\n    return 1\n", "# why",
                         lambda text: text.replace("return 1", "# why\n    return 2")),
            "a/view.vue": ("<template>\n</template>\n<script>\nexport default {\n  a: 1,\n  b: 1,\n  c: 1,\n  d: 1,\n}\n</script>\n", "// why",
                           lambda text: text.replace("  d: 1,", "  // why\n  d: 2,")),
            "a/sql.sql": ("SET @q = N'\nSELECT 1\nFROM t\nWHERE a = 1\nAND b = 1';\nSELECT 1;\nSELECT 2;\n", "-- why",
                          lambda text: text.replace("SELECT 2;", "-- why\nSELECT 3;"))}
        for name, comment in (("a/list.jinja2", "{# why #}"), ("a/list.blade.php", "{{-- why --}}"), ("a/list.hbs", "{{!-- why --}}"),
                              ("a/list.ps1", "<# why #>"), ("a/list.erb", "<%# why %>")):
            cases[name] = ("a\nb\n", comment, lambda text, comment=comment: comment + "\n" + text)
        for name, (before, comment, change) in cases.items():
            with self.subTest(name):
                answer = self.report(self.diff({name: (before, change(before))}, TEST))
                self.assertEqual(answer["problems"], ["1. Remove the comment you added in " + name + ": " + comment])

    def test_a_comment_that_was_there_before_is_no_fault(self):
        documented = "\n".join(["export class A {", "  one() {", "    return 1;", "  }", "", "  /**", "   * Second one", "   * of the class",
                                "   * and more", "   * and more", "   */", "  two() {", "    return 2;", "  }", "}", ""])
        moved = "# keep this\na = 1\n" + "\n" * 12 + "b = 1\n"
        nested = "\n".join(["def one():", "    def two():", *(f"        step_{number}()" for number in range(6)), "        total = 1  # cents",
                            "        more()", "    return two", "", ""])
        spoken = "TEXT = (\n" + "".join(f'    "line {number} "\n' for number in range(9)) + ")\n"
        generated = "// <auto-generated>\n" + "".join(f"/** Order {number} */\nexport class O{number} {{}}\n" for number in range(9))
        for change in ({"web/list.ts": (documented, documented.replace("return 1", "return 11").replace("return 2", "return 22"))},
                       {"orders/list.py": ("# The list\n" + LIST, "# The list\n" + SORTED)},
                       {"orders/deep.py": (nested, nested.replace("total = 1", "total = 2"))},
                       {"orders/less.py": ("# Load the old rows\n" + LIST, "# Load the rows\n" + LIST)},
                       {"orders/client.ts": (None, generated)},
                       {"orders/text.py": (spoken, spoken.replace('"line 5 "', '"line five "\n    "and more "'))},
                       {"orders/page.py": (None, "PAGE = '''\n# Title\n## Part\n'''\n")},
                       {"orders/move.py": (moved, "a = 1\n" + "\n" * 12 + "# keep this\nb = 1\n")}):
            with self.subTest(str(change)[:20]):
                self.assertEqual(self.report(self.diff(change, TEST))["problems"], [])
        self.assertEqual(self.report(LOOKED, self.diff({"orders/client.ts": (None, generated)}, TEST), look=True)["status"], "ACCEPTED")
        self.assertIn("comments were not checked in orders/client.ts", remote_report.owner_notes(self.store, "sort")[0])

    def test_whatever_was_lost_on_the_way_is_asked_for_again(self):
        two = {"orders/list.py": (LIST + "\n" * 9 + LIST, SORTED + "\n" * 9 + SORTED.replace("    return", "    # why\n    return"))}
        printed = self.diff(two, TEST)
        cases = {"it is missing": "", "the total is missing": self.diff(two, TEST, total=False),
                 "2 files, +4 and -2 lines arrived, the total names 2 files, +5 and -2": printed.replace("+    # why\n", ""),
                 "2 files, ": printed.replace("+def test_newest", "def test_newest"),
                 "1 files, ": printed[:printed.index("diff --git a/tests")] + "[1 more file not shown]\n"}
        for expected, text in cases.items():
            with self.subTest(expected):
                answer = self.report(text)
                self.assertEqual(answer["status"], "SEND_BACK")
                self.assertTrue(answer["send"].startswith(AGAIN + "the whole diff, or the part of it that is missing or was cut off"))
                self.assertIn(expected, answer["send"])
                self.assertIn("was not checked", self.items()[0])
        self.assertIn("# why", self.report(printed.replace("\n \n \n", "\n \n", 1))["problems"][0])
        self.assertEqual(self.report(printed, head=False)["send"], AGAIN + "the full commit id " + SHA + ".")
        self.assertIn("--without-diff", self.report("", answers=["1=too long"], sha=NEXT_SHA)["next_action"])

    def test_names_that_git_quotes_or_leaves_without_prefix_are_read(self):
        name = "orders/\u0437\u0430\u043a\u0430\u0437.py"
        change = {name: (LIST, SORTED.replace("    return", "    # why\n    return"))}
        for options in ((), ("-c", "diff.noprefix=true"), ("-c", "core.quotepath=off")):
            with self.subTest(options):
                self.assertIn(name if options != ("-c", "diff.noprefix=true") else "# why",
                              self.report(self.diff(change, TEST, options=options))["problems"][0])

    def test_a_long_diff_may_be_cut_anywhere_between_two_messages(self):
        quoted = "TEXT = '''\ndiff --git a/x.py b/x.py\nend\n'''\n"
        change = {"orders/big.py": (None, "\n".join(f"step_{number}()\n" for number in range(40))),
                  "orders/list.py": (LIST + "\n" * 9 + LIST, SORTED + "\n" * 9 + SORTED),
                  "orders/quoted.py": (quoted, quoted.replace("end", "END")),
                  "orders/z.py": ("a()\n\nb()\n\n", "a()\n\nc()\n\n")}
        lines = self.diff(change).splitlines()
        hunks = [number for number, line in enumerate(lines) if line.startswith("@@")]
        self.assertEqual(len(hunks), 5)
        cuts = [[*lines[:at], "```", "", "Part 2 - the rest:", "", "```diff", *lines[at:]]
                for at in (lines.index("+step_20()"), hunks[2], hunks[2] + 1)]
        for number, cut in enumerate([*cuts, [line.rstrip() for line in lines]]):
            with self.subTest(number):
                self.assertNotIn(AGAIN, self.report("\n".join([*cut, "```", "- done", "- nothing else"]), sha=str(number + 1) * 40)["send"])

    def test_files_without_lines_count_as_well(self):
        printed = self.diff(CHANGE, TEST, {"pkg/__init__.py": (None, ""), "old/name.py": (LIST * 5, None), "new/name.py": (None, LIST * 5)},
                            options=("-c", "core.abbrev=9"))
        self.assertIn("rename from", printed)
        self.assertEqual(self.report(printed)["status"], "ACCEPTED")

    def test_a_key_is_never_shown_stored_or_accepted(self):
        printed = self.diff(CHANGE, TEST, {"orders/api.py": ("import http\n", f"import http\nTOKEN = '{KEY}'\n")})
        answer = self.report(printed)
        self.assertIn("Remove the key or password from orders/api.py", answer["send"])
        with self.assertRaisesRegex(ValueError, "never accepted"):
            self.report(printed, answers=["1=test key"])
        self.assertEqual(self.report("The rest", without_diff="too long")["status"], "SEND_BACK")
        cut = printed.replace("+    assert rows() == [2, 1]\n", "")
        self.assertNotEqual(cut, printed)
        self.assertIn(AGAIN, self.report(cut, sha=NEXT_SHA)["send"])
        self.assertIn("Remove the key", self.report(cut, SAID, sha=NEXT_SHA, without_diff="the window cuts it")["problems"][0])
        for path in (self.store.root / "tasks/sort/evidence").iterdir():
            self.assertNotIn(KEY, path.read_text(encoding="utf-8"))
        self.assertNotIn(KEY, json.dumps(answer))

    def test_a_kept_problem_has_the_printed_number_and_the_owner_is_told(self):
        printed = self.diff({"orders/list.py": (LIST, "# why\n" + SORTED)})
        self.assertEqual([row[:2] for row in self.report(printed)["problems"]], ["1.", "2."])
        self.assertEqual([row[:2] for row in self.report(printed, answers=["1=a header the project asks for"])["problems"]], ["2."])
        self.assertEqual(self.report(printed, answers=["2=the project has no tests"])["status"], "ACCEPTED")
        told = remote_work.finish(self.store, "sort", ["orders-app"])["for_the_owner"]
        self.assertIn("The lead kept it: the project has no tests", "\n".join(told))
        answer = self.report("The diff has 9000 lines", SAID, without_diff="9000 lines, read in the pull request", sha=NEXT_SHA)
        self.assertEqual((answer["status"], answer["not_read"]), ("ACCEPTED", remote_report.NOT_READ))
        self.assertEqual(remote_report.owner_notes(self.store, "sort"),
                         ["orders-app: the change was not read here: 9000 lines, read in the pull request"])
        self.assertIn("the second look at", self.items()[0])

    def test_new_code_gets_one_second_look_and_a_small_fix_none(self):
        grown = {"orders/list.py": (LIST, LIST + "\n".join(f"step_{number}()" for number in range(9)) + "\n")}
        self.assertEqual(self.report(self.diff(grown))["status"], "SEND_BACK")
        printed = self.diff(grown, TEST)
        self.assertIn("--role recheck", self.report(printed)["next_action"])
        self.assertIn("the second look at", self.items()[0])
        self.assertIn("someone who did not write it", remote_work.brief(self.store, "sort", "recheck")["text"])
        with self.assertRaisesRegex(ValueError, "checked before it"):
            self.report(printed, look=True)
        self.assertEqual(self.report("Nothing to change")["status"], "ACCEPTED")
        self.assertIn("the second look at", self.items()[0])
        self.assertEqual(self.report(LOOKED, look=True)["status"], "ACCEPTED")
        self.assertEqual(self.items(), [])
        self.assertIn(AGAIN, self.report("Done", sha=NEXT_SHA)["send"])
        self.report(self.diff(grown, TEST, {"orders/a.py": (None, "a = 1\n")}), sha=NEXT_SHA)
        self.assertEqual(self.items(), [])
        self.report(self.diff(grown, TEST, {"orders/page.md": (None, "Text\n" * 20), "orders/rows.json": (None, "[\n" + "1,\n" * 20 + "1]\n")}))
        self.assertEqual(self.items(), [])
        self.report(self.diff(grown, TEST, {"orders/page.py": (None, "\n".join(f"more_{number}()" for number in range(9)))}))
        self.assertIn("the second look at", self.items()[0])

    def test_a_second_look_that_changed_the_code_is_checked_like_any_report(self):
        with self.assertRaisesRegex(ValueError, "check the report on the change first"):
            self.report("Nothing to change", look=True)
        self.report(self.diff(CHANGE))
        self.assertEqual(self.report("Nothing to change", look=True)["status"], "SEND_BACK")
        with self.assertRaisesRegex(ValueError, "NUMBER=REASON"):
            self.report(LOOKED, look=True, answers=["9=needed"])
        self.assertEqual(self.report(LOOKED, look=True, answers=["1=no tests here"])["status"], "ACCEPTED")
        printed = self.diff(CHANGE)
        for options in ({"answers": ["1=no tests here"]}, {}):
            self.assertEqual(self.report(LOOKED, printed, look=True, sha=NEXT_SHA, **options)["status"], "ACCEPTED")
        self.assertEqual(self.items(), [])

    def test_a_second_look_whose_diff_was_cut_is_still_the_second_look(self):
        grown = {"orders/list.py": (LIST, LIST + "\n".join(f"step_{number}()" for number in range(9)) + "\n")}
        self.report(self.diff(grown, TEST))
        cut = self.diff(grown, TEST).replace("+step_3()\n", "")
        self.assertIn(AGAIN, self.report(LOOKED, cut, look=True, sha=NEXT_SHA)["send"])
        whole = self.diff(grown, TEST, {"orders/a.md": (None, "Step 3: third\n")})
        begun = "STEP 1: searched\nSTEP 2: needed\n"
        answer = self.report(begun, whole, look=True, sha=NEXT_SHA, head=False)
        self.assertEqual(answer["send"], AGAIN + "the full commit id " + NEXT_SHA
                         + "; a line that starts with STEP 3; a line that starts with STEP 4.")
        self.assertEqual(self.report(begun, whole, NEXT_SHA, "- Step 3: once\n - Step 4: committed", look=True, sha=NEXT_SHA, head=False)["status"], "ACCEPTED")
        self.assertEqual(self.report(LOOKED, SAID, cut, look=True, sha=NEXT_SHA, without_diff="the window cuts it")["status"], "ACCEPTED")
        self.assertEqual(self.items(), [])

    def test_without_the_diff_the_assistant_says_which_comments_and_tests_it_added(self):
        picture = {"without_diff": "the window shows only a picture"}
        for number, said in enumerate(("Done, 1 file changed", "COMMENTS ADDED: none\nTESTS ADDED: no new tests", "COMMENTS ADDED: 0\nTESTS ADDED:\n- test_a")):
            with self.subTest(said):
                answer = self.report(said, sha=str(number + 1) * 40, **picture)
                self.assertIn("a line TESTS ADDED: how many tests the diff against the base adds, as a number like TESTS ADDED: 2", answer["send"])
                self.assertEqual("a line COMMENTS ADDED" in answer["send"], number < 2)
        for number, said in enumerate((SAID, "- **Comments added:** 0 (one removed again)\n- Tests added: 2\n  - test_a", "COMMENTS ADDED: 1\n" + SAID)):
            with self.subTest(said):
                self.assertEqual(self.report(said, sha=str(number + 4) * 40, **picture)["status"], "ACCEPTED")
        answer = self.report("COMMENTS ADDED: 2 (// Arrange, // Act)", "TESTS ADDED: 0 new tests", **picture)
        self.assertEqual(answer["problems"], ["1. Remove the comment lines you added (2).",
                                              "2. No test was added: write the tests of this change."])
        self.assertIn("Remove the comment lines you added", self.items()[0])
        self.assertEqual(len(self.report("One moment", **picture)["problems"]), 2)
        self.assertEqual(self.report("I counted wrong", SAID)["status"], "ACCEPTED")
        looked = self.report(LOOKED, "COMMENTS ADDED: 1 # newest first", "TESTS ADDED: 1", look=True)
        self.assertEqual(looked["problems"], ["1. Remove the comment lines you added (1)."])
        self.assertEqual(self.report("COMMENTS ADDED: 0")["status"], "ACCEPTED")
        entry = read_record(self.store.db, remote_report.KIND, "sort")["payload"]["orders-app"]
        self.assertIn("COMMENTS ADDED: 0", Path(entry["log"]).read_text(encoding="utf-8"))
        self.assertEqual(len(self.report(LOOKED, "Correction\n7. COMMENTS ADDED: 2 // Arrange // Act", look=True)["problems"]), 1)
        for corrected in ("two, // Arrange and // Act", "(corrected) 2"):
            self.assertIn(AGAIN + "a line COMMENTS ADDED", self.report("COMMENTS ADDED: 0\nCOMMENTS ADDED: " + corrected)["send"])
        printed = self.diff(CHANGE, TEST)
        self.assertEqual((self.report(printed)["status"], self.report("COMMENTS ADDED: 1", "TESTS ADDED: 0")["status"]), ("ACCEPTED", "ACCEPTED"))

    def test_a_statement_below_a_cut_diff_is_read(self):
        cut = self.diff(CHANGE, TEST).partition("def test")[0]
        self.assertEqual(self.report(cut, "- COMMENTS ADDED: 0\n- TESTS ADDED: 1", without_diff="the window cuts it")["status"], "ACCEPTED")
        answer = self.report(SAID, cut, "- COMMENTS ADDED: 2\n- TESTS ADDED: 1", without_diff="the window cuts it")
        self.assertEqual(answer["problems"], ["1. Remove the comment lines you added (2)."])

    def test_a_summary_line_is_no_statement(self):
        picture = {"without_diff": "the window shows only a picture"}
        for number, summary in enumerate(("0 comments added, 2 tests added.", "- 2 tests added, 0 skipped, 143 passed", "2 tests added, both fail without the change.")):
            with self.subTest(summary):
                self.assertEqual(self.report(SAID, summary, sha=str(number + 1) * 40, **picture)["status"], "ACCEPTED")
        answer = self.report("1) COMMENTS ADDED: 3 // a // b // c\r\n| 2 | TESTS ADDED | 1 |\r\n3 comments added, 0 removed.", **picture)
        self.assertEqual(answer["problems"], ["1. Remove the comment lines you added (3)."])
        self.assertIn(AGAIN + "a line COMMENTS ADDED", self.report("- 3 comments added, 0 removed\n- TESTS ADDED: 1", sha="7" * 40, **picture)["send"])

    def test_a_kept_problem_is_the_printed_one_also_when_the_statement_changes(self):
        picture = {"without_diff": "the window shows only a picture"}
        self.assertEqual(len(self.report("COMMENTS ADDED: 2 (// a, // b)\nTESTS ADDED: 0", **picture)["problems"]), 2)
        answer = self.report(LOOKED, "COMMENTS ADDED: 0\nTESTS ADDED: 0", look=True, answers=["1=the header is demanded"])
        self.assertEqual(answer["problems"], ["1. No test was added: write the tests of this change."])
        self.assertNotIn("the header is demanded", "\n".join(remote_report.owner_notes(self.store, "sort")))
        self.assertEqual(self.report("The same", answers=["1=the project has no tests"])["status"], "ACCEPTED")
        self.assertIn("The lead kept it: the project has no tests", "\n".join(remote_report.owner_notes(self.store, "sort")))
        self.assertEqual(self.report("COMMENTS ADDED: 2 (// a, // b)\nTESTS ADDED: 1", sha=NEXT_SHA, **picture)["status"], "SEND_BACK")
        self.assertEqual(self.report(LOOKED, "COMMENTS ADDED: 2: // a // b", sha=NEXT_SHA, look=True, answers=["1=the header is demanded"])["status"], "ACCEPTED")

    def test_an_interrupted_answer_is_no_second_look(self):
        grown = {"orders/list.py": (LIST, LIST + "\n".join(f"step_{number}()" for number in range(9)) + "\n")}
        self.report(self.diff(grown, TEST))
        self.log.write_text("connection interrupted\n", encoding="utf-8")
        answer = remote_report.accept(self.store, "sort", "orders-app", sha=SHA, log=str(self.log), look=True)
        wanted = ["a line that starts with STEP " + str(number) for number in range(1, 5)]
        self.assertEqual(answer["send"], AGAIN + "; ".join(["the full commit id " + SHA, *wanted]) + ".")
        steps_in_code = "def job():\n" + "".join(f"    # Step {number}: old\n    do({number})\n" for number in range(1, 5))
        printed = self.diff({"orders/job.py": (steps_in_code, steps_in_code.replace("do(2)", "done(2)"))}, TEST)
        self.assertIn("STEP 4", self.report("I looked once more.", printed, look=True, sha=NEXT_SHA)["send"])
        begun = "STEP 1: searched for steps, none\n**Step 2** - all needed\n"
        self.assertEqual(self.report(begun, "diff --git a/list.md b/list.md\n+Step 3: third", look=True)["send"], AGAIN + "; ".join(wanted[2:]) + ".")
        self.assertIn("the second look at", self.items()[0])
        bare = "diff --git a/a/logo.png b/a/logo.png\nindex 1..2 100644\nBinary files a/a/logo.png and b/a/logo.png differ\n"
        self.assertEqual(self.report(begun, bare, "- Step 3: nothing twice\n| Step 4 | nothing changed |", look=True)["status"], "ACCEPTED")
        self.assertEqual(self.items(), [])

    def test_a_cut_report_on_a_later_commit_keeps_the_checked_one_and_the_task_open(self):
        printed, later = self.diff(CHANGE, TEST), self.diff(CHANGE, TEST, {"orders/a.py": (None, "a = 1\n")})
        self.assertEqual(self.report(printed)["status"], "ACCEPTED")
        self.assertEqual(self.report("The line works again")["status"], "ACCEPTED")
        kept = read_record(self.store.db, remote_report.KIND, "sort")["payload"]
        self.assertIn("diff --git", (self.base / kept["orders-app"]["log"]).read_text(encoding="utf-8"))
        for _ in range(2):
            answer = self.report(later[:later.index("diff --git a/tests")], sha=NEXT_SHA)
            self.assertIn(f"waits for the report on {NEXT_SHA[:7]}, the one checked on {SHA[:7]} is kept", answer["next_action"])
            self.assertEqual(read_record(self.store.db, remote_report.KIND, "sort")["payload"], kept)
            self.assertIn(f"reported on {NEXT_SHA[:7]} was not checked or did not arrive whole", self.items()[0])
        for _ in range(2):
            self.assertEqual(self.report(later, sha=NEXT_SHA)["status"], "ACCEPTED")
            self.assertEqual(self.items(), [])

    def test_a_part_sent_again_takes_the_place_of_the_cut_one(self):
        printed = self.diff({"orders/big.py": (None, "\n".join(f"step_{number}()" for number in range(40)) + "\n")}, TEST, CHANGE)
        lines = printed.splitlines()
        parts = [f"PART {number} of 3\n" + "\n".join([*lines[start:end], f"Part {number} of 3 complete."])
                 for number, start, end in ((1, 0, 15), (2, 15, 30), (3, 30, None))]
        for received in ((parts[0], parts[2]), (parts[0], parts[1][:90], parts[2]), (parts[0], parts[1][:90], parts[2], parts[1])):
            answer = self.report(*received)
            self.assertTrue(answer["send"].startswith(AGAIN + "the whole diff, or the part of it that is missing or was cut off"), answer)
        self.assertIn("each part stands once, at the place of its number", self.report(*parts, *lines[-2:])["send"])
        self.assertEqual(self.report(*parts)["status"], "ACCEPTED")

    def test_a_part_at_the_wrong_place_is_not_read_as_another_file(self):
        body = "".join(f"def test_{number}():\n    assert load({number})\n\n\n" for number in range(9))
        lines = self.diff(CHANGE, {"tests/test_list.py": (body, body.replace("def test_0", "def test_00").replace(
            "def test_8", "@unittest.skip('later')\ndef test_8"))}, {"web/list.css": (None, ".a {}\n")}).splitlines()
        cuts = [0, [number for number, line in enumerate(lines) if line.startswith("@@")][2], next(
            number for number, line in enumerate(lines) if line.startswith("diff --git a/web")), None]
        parts = ["\n".join([f"PART {number} of 3", *lines[start:end]]) for number, (start, end) in enumerate(zip(cuts, cuts[1:]), 1)]
        self.assertIn("each part stands once, at the place of its number", self.report(parts[0], parts[2], parts[1])["send"])
        self.assertIn("Do not skip or switch off a test", self.report(*parts)["send"])

    def test_a_diff_cut_at_any_line_is_put_together_again(self):
        script = "".join(f"function step{number}() {{\n  if (a) {{\n    go({number});\n  }}\n}}\n\n" for number in range(9))
        guide = "# Guide\n\n## Part 1 of 2\n\nText\n\n## Part 2 of 2\n"
        lines = self.diff({"web/steps.js": (None, script), "docs/guide.md": (None, guide)}, TEST).splitlines()
        self.assertEqual(self.report(*lines)["status"], "ACCEPTED")
        for size in range(5, 60):
            pieces = [lines[start:start + size] for start in range(0, len(lines), size)]
            text = "\n".join("\n".join([f"PART {number} of {len(pieces)}", *piece, ""]) for number, piece in enumerate(pieces, 1))
            self.assertIsNone(remote_report._missing(text, remote_report.read_diff(text)[0]), size)

    def test_a_cut_part_sent_again_never_hides_the_end_of_the_diff(self):
        body = "".join(f"def test_{number}():\n    assert load({number})\n" for number in range(9))
        whole = self.diff(CHANGE, {"tests/test_list.py": (None, body + "@unittest.skip('later')\ndef test_last():\n    assert load()  # why\n")})
        lines, wanted = whole.splitlines(), self.report(whole)["problems"]
        self.assertEqual(len(wanted), 2)
        for start in range(12, len(lines) - 6, 3):
            for length in range(1, len(lines) - start, 2):
                text = "\n".join([*lines[:start], *lines[start:start + length], "The rest again:", *lines[start:], "That was all."])
                files = remote_report.read_diff(text)[0]
                if not remote_report._missing(text, files):
                    faults = remote_report._faults(files, load_patterns(self.store.repo), True)["problems"]
                    self.assertEqual([f"{number}. {fault}" for number, fault in enumerate(faults, 1)], wanted, (start, length))

    def test_the_lead_learns_which_planned_file_the_change_leaves_out(self):
        task = self.tasks.snapshot("sort")
        self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code"], "steps": ["Sort in orders/list.py:3, e.g. by date in Node.js"],
                                    "technical": "orders/page.py sorts again. Tests: tests/test_list.py"},
                           expected_revision=task["revision"])
        answer = self.report(self.diff(CHANGE, TEST))
        self.assertEqual((answer["status"], answer["named_in_the_plan_but_not_changed"]), ("ACCEPTED", ["orders/page.py"]))

    def test_a_log_the_gate_will_refuse_is_named_when_it_is_recorded(self):
        self.report(self.diff(CHANGE, TEST))
        self.assertIn("failed or skipped tests", self.record("unit", "FAILED (failures=1)\nRan 7 tests in 0.1s\n")["problem"])
        self.assertIn("VERDICT", self.record("review", "Looks good\n")["problem"])
        self.assertIn("leaves out the full commit id " + SHA + ", a line like CHANGED FILES READ: 11 of 11, merge base 0123456789ab, a line that starts with STEP 2, a line that starts with STEP 3, ",
                      self.record("ac", f"VERDICT: PASS\nCommit {SHA[:8]}\nSTEP 1: the commit is there\n")["problem"])
        for word in ("FAIL", "BLOCKED"):
            self.assertIn("AC1 " + word, self.record("ac", f"VERDICT: PASS\nCommit {SHA}\nAC1 {word} list.py:3\n")["problem"])
        self.assertNotIn("problem", self.record("unit", "Ran 7 tests in 0.1s\n\nOK\n"))

    def test_a_new_commit_needs_its_own_report_and_a_closed_task_takes_none(self):
        self.report(self.diff(CHANGE, TEST))
        obligations.head(self.store, "sort", "orders-app", NEXT_SHA)
        self.assertIn("was not checked", self.items()[0])
        self.tasks.transition("sort", "CANCELLED", expected_revision=self.tasks.snapshot("sort")["revision"], reason="Dropped")
        for late in (lambda: self.report("Later"), lambda: remote_work.brief(self.store, "sort", "implement"),
                     lambda: remote_work.brief(self.store, "sort", "recheck")):
            with self.assertRaisesRegex(ValueError, "a later commit needs a task of its own"):
                late()

    def test_only_a_repository_elsewhere_and_a_readable_answer_are_taken(self):
        with self.assertRaisesRegex(ValueError, "orders-app"):
            remote_report.accept(self.store, "sort", ".", sha=SHA, log=str(self.log))
        with self.assertRaisesRegex(ValueError, "nonempty"):
            self.report(head=False)
        printed = "Commit " + SHA + "\n" + self.diff(CHANGE, TEST)
        self.log.write_text(printed, encoding="utf-16")
        self.assertEqual(remote_report.accept(self.store, "sort", "orders-app", sha=SHA, log=str(self.log))["status"], "ACCEPTED")


if __name__ == "__main__":
    unittest.main()
