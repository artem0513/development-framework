import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from ase import obligations, prompts, remote_remarks, remote_report, remote_work, workspace_state
from ase.__main__ import main
from ase.finish import _mentions, finish
from ase.gates import GateService
from ase.journal import Journal
from ase.native_paths import native_path
from ase.profiles import validate_evidence_spec
from ase.review.hunks import CATEGORIES
from ase.state import read_record
from ase.store import Store
from ase.tasks import TaskService, status_next_action
from ase.workflow import WorkflowController
from ase.workspace_state import WORKSPACE_REPOSITORY

ROOT = Path(__file__).resolve().parents[1]
SHA, NEXT_SHA = "a" * 40, "b" * 40
UNIT_LOG = "Ran 7 tests in 0.1s\n\nOK\n"
REVIEWED = "Read the whole diff, no finding\n"
READ = "CHANGED FILES READ: 1 of 1, merge base cccccccccccc\n"
IN_PLACE = "web/orders/list.css:4 sets the width of this list only, so the shared list stays as it is"


def verdict(role, repository="orders-app"):
    return {"id": role, "kind": "verdict", "role": role, "repository": repository}


def contract(repository="orders-app", **fields):
    value = {"id": "sort", "schema_version": 2, "profile": "software", "request": "Sort the order list by date, newest first",
             "risk": "LOW", "scope": {"resources": ["notes"], "effects": ["file_write"]},
             "acceptance": [{"id": "AC1", "expected": "The newest order is the first row",
                             "evidence_ids": ["unit", "ac", "review"]}],
             "evidence": [{"id": "unit", "kind": "test", "recorded": True, "repository": repository, "parser": "unittest"},
                          verdict("ac", repository), verdict("review", repository)],
             "stages": [{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []}]}
    value.update(fields)
    return value


def intent(**requirement):
    places = [{"at": "orders/list.py:12", "effect": "requested", "why": "Loads the rows of the list"}]
    return {"problem": "Staff see old orders first when they open the order list",
            "requirements": [{"id": "R1", "text": "The newest order is first", **requirement}],
            "unchanged": [*CATEGORIES, "The number of orders on a page"],
            "pattern": "list order -> the query sorts, orders/customers.py:8",
            "trace": {"path": ["orders/list.py:12 loads the rows"], "entry_points": {"query": ["load_orders"], "places": places},
                      "consumers": {"query": ["order_rows"], "places": places}, "unverified": []}}


def steps(count):
    return "".join(f"STEP {number}: ran it, as expected\n" for number in range(1, count + 1))


def verdict_log(result, sha=SHA):
    return f"VERDICT: {result}\nCommit {sha}\n" + READ + steps(9) + f"AC1 {result} orders/list.py:12 sorts by the date\n"


class RemoteWorkTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-remote-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "workspace"
        (self.repo / "notes").mkdir(parents=True)
        self.store = Store(self.repo, self.base / "state")
        self.addCleanup(self.store.close)
        self.tasks = TaskService(self.store)
        self.log = self.base / "excerpt.log"

    def clone(self, name, declare=False):
        folder = self.repo / name
        folder.mkdir(parents=True)
        self.git("init", "-q", "-b", "main", folder=name)
        self.git("commit", "-q", "--allow-empty", "-m", "Start", folder=name)
        if declare:
            (self.repo / ".meta").write_text(json.dumps({"projects": {name: ""}}), encoding="utf-8")
        return folder

    def git(self, *arguments, folder="."):
        done = subprocess.run(["git", "-C", str(self.repo / folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *arguments], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def prompt(self, words):
        time.sleep(0.002)
        return prompts.capture(self.store, {"prompt": words, "session_id": "owner"})["id"]

    def proposed(self, value=None, steps=("Sort the list where it is loaded",)):
        task = self.tasks.create(value or contract())
        return self.tasks.propose(task["task_id"], {"summary": "Sort by date", "stage_ids": ["code"], "steps": list(steps),
                                                    "technical": "Order the query of the list by date, descending"},
                                  expected_revision=task["revision"])

    def approved(self, value=None):
        self.proposed(value)
        return self.approve()

    def approved_as(self, name, value=None):
        task = self.tasks.create(value or contract(id=name))
        self.tasks.propose(name, {"summary": "Another change", "stage_ids": ["code"]}, expected_revision=task["revision"])
        self.approve(name=name)

    def approve(self, *stages, name="sort"):
        return self.tasks.approve(name, proposal_hash=self.tasks.snapshot(name)["proposal_hash"],
                                  user_message_ref=self.prompt("Approved"), approved_stage_ids=list(stages or ("code",)))

    def accept_workspace(self, text=None, reference=None):
        return obligations.dispose(self.store, "sort", WORKSPACE_REPOSITORY, clause_id=None, reason="Another task",
                                   user_message_ref=reference or self.prompt(text))

    def workspace_in_git(self):
        self.git("init", "-q", "-b", "main")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "list.py").write_text("rows = load()\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Start")

    def record(self, evidence_id, text, result="PASS", sha=SHA, base=None):
        self.log.write_text(text, encoding="utf-8")
        return obligations.record(self.store, "sort", evidence_id, result=result, sha=sha, log=self.log, observed="seen", base=base)

    def reported(self, sha=SHA, repository="orders-app"):
        self.log.write_text("Commit " + sha + "\n1 file changed, 1 insertion(+), 1 deletion(-)\ndiff --git a/tests/test_list.py b/tests/test_list.py\n@@ -1 +1 @@\n-old\n+new\n",
                            encoding="utf-8")
        remote_report.accept(self.store, "sort", repository, sha=sha, log=str(self.log))

    def done_there(self, sha=SHA, repository="orders-app"):
        if remote_work.task_elsewhere(self.store, "sort"):
            self.reported(sha, repository)
        obligations.head(self.store, "sort", repository, sha)
        self.record("unit", UNIT_LOG, sha=sha)
        self.record("ac", verdict_log("PASS", sha), sha=sha)
        self.record("review", verdict_log("PASS", sha) + REVIEWED, sha=sha)
        obligations.step(self.store, "sort", "S1", "done", note="orders/list.py on the task branch")

    def gate(self):
        return GateService(self.store).gate("sort")


class ContractTests(RemoteWorkTestCase):
    def test_code_elsewhere_needs_both_separate_verdicts(self):
        for missing in ("ac", "review"):
            value = contract()
            value["evidence"] = [row for row in value["evidence"] if row["id"] != missing]
            value["acceptance"][0]["evidence_ids"].remove(missing)
            with self.subTest(missing=missing), self.assertRaisesRegex(
                    ValueError, '"role": "' + missing + '", "repository": "orders-app"'):
                self.tasks.create(value)
        optional = contract()
        optional["evidence"][2]["required"] = False
        with self.assertRaisesRegex(ValueError, '"role": "review"'):
            self.tasks.create(optional)
        self.assertEqual(self.tasks.create(contract())["task_id"], "sort")

    def test_a_revision_cannot_drop_a_verdict(self):
        task = self.tasks.create(contract())
        value = contract()
        value["evidence"].pop()
        value["acceptance"][0]["evidence_ids"].remove("review")
        with self.assertRaisesRegex(ValueError, "separate verdicts"):
            self.tasks.revise("sort", value, expected_revision=task["revision"])

    def test_code_elsewhere_needs_a_required_test(self):
        build = {"id": "unit", "kind": "build", "recorded": True, "repository": "orders-app"}
        optional = {**contract()["evidence"][0], "required": False}
        for spec in (build, optional):
            value = contract()
            value["evidence"][0] = spec
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "needs a required test"):
                self.tasks.create(value)

    def test_every_repository_elsewhere_needs_its_own_verdicts(self):
        value = contract()
        value["evidence"].append({"id": "web", "kind": "build", "recorded": True, "repository": "orders-web"})
        value["acceptance"][0]["evidence_ids"].append("web")
        with self.assertRaisesRegex(ValueError, '"role": "ac", "repository": "orders-web"'):
            self.tasks.create(value)

    def test_a_clone_on_this_machine_is_not_another_machine(self):
        self.clone("src/app")
        for name in ("src/app", "./src/app", "src\\app", "src/app/", str(self.repo / "src" / "app")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "names code on this machine"):
                self.tasks.create(contract(name))

    def test_a_scope_in_a_clone_here_is_not_another_machine(self):
        for name, declare in (("src/app", True), ("src/web", False)):
            clone = self.clone(name, declare=declare)
            for resource in (name, name + "/orders/list.py", str(clone / "orders")):
                with self.subTest(resource=resource), self.assertRaisesRegex(ValueError, "names code on this machine"):
                    self.tasks.create(contract("app", scope={"resources": [resource], "effects": ["file_write"]}))
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.base)], check=True, capture_output=True)
        for value in (contract(".."), contract(scope={"resources": [str(self.base / "code")], "effects": ["file_write"]})):
            with self.subTest(value=value["scope"]), self.assertRaisesRegex(ValueError, "names code on this machine"):
                self.tasks.create(value)
        self.clone("src/shop", declare=True)
        value = {**contract("app", scope={"resources": [], "effects": ["file_write"]}), "repository": {"path": "src/shop"}}
        self.assertEqual(len(remote_work.code_here(self.store, value, ["app"])), 1)

    def test_a_declared_clone_is_read_here_however_its_name_is_written(self):
        self.clone("src/app", declare=True)
        for name in ("src/app", "./src/app", "src\\app", "src/app/"):
            with self.subTest(name=name):
                self.assertTrue(obligations.is_local(self.store, name))
                self.assertEqual(obligations._head(self.store, name, {}),
                                 {"sha": self.git("rev-parse", "HEAD", folder="src/app"), "dirty": False})
        self.assertFalse(obligations.is_local(self.store, "app"))

    def test_a_test_suite_elsewhere_needs_no_verdict_for_code_here(self):
        value = contract(WORKSPACE_REPOSITORY)
        value["evidence"] = [{"id": "unit", "kind": "test", "argv": [sys.executable, "-m", "unittest"], "parser": "unittest"},
                             {"id": "suite", "kind": "test", "recorded": True, "repository": "e2e-suite", "parser": "node"}]
        value["acceptance"][0]["evidence_ids"] = ["unit", "suite"]
        self.assertEqual(self.tasks.create(value)["task_id"], "sort")

    def test_a_repository_on_this_machine_needs_no_recorded_verdict(self):
        value = contract(WORKSPACE_REPOSITORY)
        value["evidence"] = value["evidence"][:1]
        value["acceptance"][0]["evidence_ids"] = ["unit"]
        self.assertEqual(self.tasks.create(value)["task_id"], "sort")

    def test_verdict_shape(self):
        self.assertEqual(validate_evidence_spec(verdict("ac"), "software"), verdict("ac"))
        for spec, message in (({**verdict("ac"), "role": "author"}, "names its role"),
                              ({"id": "ac", "kind": "verdict", "repository": "r"}, "names its role"),
                              ({"id": "u", "kind": "test", "argv": ["x"], "role": "ac"}, "names its role"),
                              ({**verdict("ac"), "recorded": False}, "always recorded"),
                              ({**verdict("ac"), "argv": ["x"]}, "no argv"),
                              ({**verdict("ac"), "clauses": []}, "Only e2e")):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, message):
                validate_evidence_spec(spec, "software")


class GateTests(RemoteWorkTestCase):
    def test_recorded_results_and_verdicts_complete_the_task_without_git_here(self):
        self.approved()
        blocked = self.gate()
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertIn("repository orders-app", "\n".join(blocked["reasons"]))
        self.done_there()
        gate = self.gate()
        self.assertEqual((gate["status"], gate["reasons"]), (remote_work.RECORDED, []))
        self.assertIn("nothing was verified here", gate["note"])
        self.assertEqual(self.finish_task()["state"], "COMPLETED")

    def finish_task(self):
        for state in ("EXECUTING", "VALIDATING", "REVIEWING", "COMPLETED"):
            task = self.tasks.snapshot("sort")
            task = self.tasks.transition("sort", state, expected_revision=task["revision"], reason="Next")
        return task

    def test_a_completed_task_is_judged_again_beside_its_acceptance(self):
        self.approved()
        self.done_there()
        with self.assertRaisesRegex(ValueError, "only for it"):
            self.record("review", verdict_log("PASS"), base=NEXT_SHA)
        self.finish_task()
        kept = read_record(self.store.db, obligations.RECORDS_KIND, "sort")["payload"]
        found = verdict_log("FAIL") + "P2 orders/list.py:12 drops orders without a date\n"
        for options, message in (({}, "--base"), ({"base": "main"}, "--base must be the full commit id"), ({"base": SHA, "sha": NEXT_SHA}, "task of its own")):
            with self.subTest(options), self.assertRaisesRegex(ValueError, message):
                self.record("review", found, "FAIL", **options)
        for evidence_id, text in (("unit", UNIT_LOG), ("review", verdict_log("PASS") + REVIEWED)):
            with self.subTest(evidence_id), self.assertRaisesRegex(ValueError, "no new evidence|--base|already recorded"):
                self.record(evidence_id, text, base=NEXT_SHA)
        with self.assertRaisesRegex(ValueError, "closed task keeps the commit"):
            obligations.head(self.store, "sort", "orders-app", NEXT_SHA)
        self.assertIn("ACCEPTANCE", remote_work.brief(self.store, "sort", "ac")["text"])
        self.record("review", found, "FAIL", base=NEXT_SHA)
        self.assertIn("leaves out", self.record("ac", f"VERDICT: PASS\nCommit {SHA}\nAC1 seen\n", base=NEXT_SHA)["problem"])
        with self.assertRaisesRegex(ValueError, "already recorded"):
            self.record("review", found, "FAIL", base=NEXT_SHA)
        gate = self.gate()
        self.assertEqual([(row["evidence_id"], row["result"], row["base"]) for row in gate["judged_again"]],
                         [("review", "FAIL", NEXT_SHA), ("ac", "PASS", NEXT_SHA)])
        self.assertIn("policy_file_sha256", gate["judged_again"][0]["framework"])
        self.assertEqual((gate["status"], self.tasks.snapshot("sort")["state"]), (remote_work.RECORDED, "COMPLETED"))
        self.assertEqual(read_record(self.store.db, obligations.RECORDS_KIND, "sort")["payload"], kept)

    def test_an_open_result_keeps_the_task_from_completing(self):
        self.approved()
        self.done_there()
        obligations.head(self.store, "sort", "orders-app", NEXT_SHA)
        self.assertEqual(self.gate()["status"], "BLOCKED")
        with self.assertRaisesRegex(ValueError, "COMPLETED requires"):
            self.finish_task()

    def test_a_failed_verdict_rejects(self):
        self.approved()
        self.done_there()
        self.record("review", verdict_log("FAIL") + "P1 orders/list.py:12 drops orders without a date\n", result="FAIL")
        gate = self.gate()
        self.assertEqual(gate["status"], "REJECTED")
        self.assertIn("review", "\n".join(gate["rejected_reasons"]))

    def test_a_verdict_log_states_the_recorded_result_and_commit(self):
        self.approved()
        self.done_there()
        for text in ("Looks good", "VERDICT: PASS", verdict_log("FAIL"), verdict_log("PASS", NEXT_SHA),
                     verdict_log("PASS") + verdict_log("FAIL"), verdict_log("PASS except AC2, which is BLOCKED"),
                     verdict_log("PASS, FAIL or BLOCKED"), verdict_log("PASS") + "Final verdict: FAIL\n",
                     verdict_log("PASS", NEXT_SHA) + f"I did not look at {SHA}\n"):
            self.record("ac", text)
            with self.subTest(text=text):
                self.assertIn("no line `VERDICT: PASS` followed by the commit it judged", "\n".join(self.gate()["reasons"]))
        short = f"**Verdict: PASS**\nCommit {SHA[:10]}\n"
        self.record("ac", short)
        self.assertIn("evidence ac: PASS recorded, but the answer leaves out the full commit id", "\n".join(self.gate()["reasons"]))
        with mock.patch.object(remote_work, "left_out", return_value=[]):
            self.record("ac", short)
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_criterion_that_failed_or_is_blocked_is_found_wherever_the_line_names_it(self):
        self.approved()
        self.done_there()
        for row in ("| 1 | AC1 | BLOCKED, needs a login |", "6. AC1: BLOCKED - needs a login", "Criterion AC1: FAIL, no message", "- **AC1** FAILED",
                    "AC1: FAILS without a date, PASS for all others", "AC1 is FAILURE"):
            with self.subTest(row):
                self.assertIn("its log says", self.record("ac", f"VERDICT: PASS\n{SHA}\n{READ}{steps(5)}{row}\n")["problem"])
        for row in ("AC1: PASS, newest first on desktop\nAC1 on the phone: FAIL, not sorted", "AC1: PASS\n| AC1 | newest first | FAIL |"):
            with self.subTest(row):
                self.assertIn("its log says", self.record("ac", f"VERDICT: PASS\n{SHA}\n{READ}{steps(5)}{row}\n")["problem"])
        for row in ("AC1 newest first, seen, PASS", "The test for AC1 PASSED", "AC1: PASSWORD page seen"):
            with self.subTest(row):
                self.assertIn("a line that starts with AC1 and then PASS", self.record("ac", f"VERDICT: PASS\n{SHA}\n{READ}{steps(5)}{row}\n")["problem"])
        for role, row in (("ac", "AC1: PASS here, the base would FAIL"), ("ac", "| 1 | AC1 | PASS |"),
                          ("review", "STEP 5: undid the sort: the test for AC1 FAILED, as it must")):
            with self.subTest(row):
                self.assertNotIn("problem", self.record(role, f"VERDICT: PASS\n{SHA}\n{READ}{steps(9)}{row}\n"))

    def test_the_last_marked_answer_of_a_copied_turn_is_the_verdict(self):
        self.approved()
        self.done_there()
        whole = "ANSWER BEGIN\n" + verdict_log("PASS") + "ANSWER END\n"
        turn = "I start with the tests.\nVERDICT: FAIL\nGROUP 1 OF 2: 3 changes, 3 tests failed\n**ANSWER BEGIN**\n" + verdict_log("BLOCKED") + "ANSWER END\n"
        self.assertNotIn("problem", self.record("ac", turn + "Once more, complete:\n" + whole + "Tell me when I may close this chat.\n"))
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        kept = read_record(self.store.db, obligations.RECORDS_KIND, "sort")["payload"]["ac"]["log"]
        self.assertNotIn("I start with the tests", (self.base / kept).read_text(encoding="utf-8"))
        for text, problem in ((turn + whole[:-12], "leaves out the line ANSWER END"), (whole.replace("STEP 3", "Then"), "STEP 3"),
                              (whole.replace("ANSWER END", "VERDICT: FAIL\nANSWER END"), "states another verdict"),
                              (whole.replace(SHA, NEXT_SHA), "followed by the commit it judged"), (whole + turn, "no line `VERDICT: PASS`")):
            with self.subTest(problem=problem):
                self.assertIn(problem, self.record("ac", text)["problem"])
        failed = verdict_log("FAIL") + "P1 orders/list.py:12 drops orders without a date\n"
        for later in ("ANSWER BEGIN (complete new answer)\n" + failed + "ANSWER END\n", failed, "My verdict is FAIL after all: orders without a date"):
            with self.subTest(later=later):
                self.assertIn("states another verdict", self.record("ac", whole + "Send a complete new answer\n" + later)["problem"])
        self.assertIn("AC1 FAIL", self.record("ac", whole + "Correction:\nAC1 on the phone: FAIL\n")["problem"].replace(" on the phone:", ""))
        self.assertIn("findings may be missing", self.record("review", "ANSWER BEGIN\n" + failed, "FAIL")["problem"])
        self.assertNotIn("problem", self.record("ac", "output\n" * 12000 + whole))
        with self.assertRaisesRegex(ValueError, "from the line ANSWER BEGIN on"):
            self.record("ac", "output\n" * 12000 + verdict_log("PASS"))

    def test_a_passing_verdict_covers_every_file_of_the_branch_from_one_merge_base(self):
        self.approved()
        self.done_there()
        asked = "a line like " + remote_work.SAMPLE_READ
        for line, problem in (("", asked), (remote_work.SAMPLE_READ + "\n", asked), ("FILES READ: 7 of 7, merge base cccccccccccc\n", asked),
                              (f"CHANGED FILES READ: 1 of 1, merge base {SHA[:12]}\n", "it names the judged commit itself"),
                              ("CHANGED FILES READ: 2 of 11, merge base cccccccccccc\n", "files of the change (2 of 11 read)"),
                              ("CHANGED FILES READ: 2 of 2, merge base cccccccccccc\n", "the verdicts and the diff checked here name 1 and 2 files of the change")):
            with self.subTest(line=line):
                self.assertIn(problem, self.record("review", verdict_log("PASS").replace(READ, line) + REVIEWED)["problem"])
        self.assertNotIn("CHANGED FILES READ", "".join(remote_work.left_out("recheck", steps(4), SHA)))
        self.assertNotIn("problem", self.record("review", verdict_log("PASS").replace("merge base cccccccccccc", "merge base `" + "c" * 40 + "`") + REVIEWED))
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        self.assertIn("different commits", self.record("review", verdict_log("PASS").replace("cccccccccccc", "dddddddddddd") + REVIEWED)["problem"])
        reasons = "\n".join(self.gate()["blocked_reasons"])
        self.assertIn("evidence ac: the verdicts compare with different commits, cccccccccccc and dddddddddddd", reasons)

    def test_a_serious_finding_and_a_pass_contradict_each_other(self):
        self.approved()
        self.done_there()
        found = "**P2** orders/list.py:12 orders without a date vanish, but that is older code"
        self.assertIn("leaves out the FAIL its own line asks for (orders/list.py:12 orders without", self.record("review", verdict_log("PASS") + found.replace("**", ""))["problem"])
        self.assertIn("evidence review: PASS recorded, but the answer leaves out the FAIL", "\n".join(self.gate()["blocked_reasons"]))
        self.assertNotIn("problem", self.record("review", verdict_log("PASS") + "P1:0, P2:0, P3:1\nP1 and P2: none\nP2 none, 4 tests ran at 10:45\n"))

    def test_the_next_brief_neither_revives_an_answered_remark_nor_a_dropped_step(self):
        self.proposed(steps=("Sort the list where it is loaded", "Add a cache for the sorted list"))
        self.approve()
        obligations.step(self.store, "sort", "S2", "dropped-by-owner", note="Not wanted", user_message_ref=self.prompt("Leave the cache out"))
        obligations.head(self.store, "sort", "orders-app", SHA)
        self.record("review", verdict_log("FAIL") + "P1 orders/list.py:12 drops orders without a date\nP3 orders/lock.py:5 the lock is not needed\n", "FAIL")
        remote_remarks.answer(self.store, "sort", "orders-app", "M1", "kept: two jobs write at once")
        for short in (False, True):
            texts = {role: remote_work.brief(self.store, "sort", role, short=short)["text"] for role in ("implement", "recheck", "review")}
            with self.subTest(short=short):
                self.assertNotIn("Add a cache", "".join(texts.values()))
                self.assertIn("Of a P3 below do only what OPEN REMARKS lists and allows.\n- review FAIL", texts["implement"])
                self.assertIn("S1: Sort the list", texts["review"])

    def test_a_verdict_a_revision_removed_is_not_compared(self):
        value = contract()
        self.approved({**value, "evidence": [*value["evidence"], {**verdict("review"), "id": "second"}],
                       "acceptance": [{**value["acceptance"][0], "evidence_ids": ["unit", "ac", "review", "second"]}]})
        self.done_there()
        self.assertIn("name 1 and 3 files", self.record("second", verdict_log("PASS").replace("1 of 1", "3 of 3") + "second")["problem"])
        task = self.tasks.snapshot("sort")
        self.tasks.revise("sort", value, expected_revision=task["revision"])
        task = self.tasks.snapshot("sort")
        self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code"], "steps": ["Sort the list"]}, expected_revision=task["revision"])
        self.approve()
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_wrong_report_is_corrected_and_not_the_honest_judge(self):
        self.approved()
        self.done_there()
        for role in ("ac", "review"):
            self.assertIn("check the whole diff again", self.record(role, verdict_log("PASS").replace("1 of 1", "2 of 2") + role)["problem"])
        self.assertIn("name 1 and 2 files", "\n".join(self.gate()["blocked_reasons"]))
        printed = "".join(f"diff --git a/{name} b/{name}\n@@ -1 +1 @@\n-old\n+new\n" for name in ("orders/list.py", "tests/test_list.py"))
        self.log.write_text("Commit " + SHA + "\n2 files changed, 2 insertions(+), 2 deletions(-)\n" + printed, encoding="utf-8")
        remote_report.accept(self.store, "sort", "orders-app", sha=SHA, log=str(self.log))
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        for role in ("ac", "review"):
            self.record(role, verdict_log("PASS").replace("1 of 1", "3 of 3") + role)
        self.assertIn("name 2 and 3 files", "\n".join(self.gate()["blocked_reasons"]))
        self.log.write_text("Commit " + SHA + "\nThe lock file is missing above\n", encoding="utf-8")
        remote_report.accept(self.store, "sort", "orders-app", sha=SHA, log=str(self.log), without_diff="the lock file is too long for the window")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_remark_outlives_the_commit_and_the_task_until_it_is_answered(self):
        self.approved()
        self.done_there()
        remark = "P3 orders/cache.py:12 the cache is a concurrent collection, one caller reads it"
        told = verdict_log("PASS") + f"1. **{remark}**\n- P3: none in the page\nP3 orders/cache.py:12 the cache is a concurrent collection, one caller reads it**\n"
        self.assertEqual(self.record("review", told)["remarks"], ["M1 at aaaaaaa: " + remark[3:]])
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        self.assertIn("orders-app: remark M1 at aaaaaaa: " + remark[3:], "\n".join(remote_work.finish(self.store, "sort", ["orders-app"])["for_the_owner"]))
        self.assertNotIn("remarks", self.record("review", verdict_log("PASS", NEXT_SHA) + remark.replace(":12", ":40"), sha=NEXT_SHA))
        self.approved_as("export")
        for role, wanted in (("implement", 1), ("recheck", 1), ("review", 1), ("ac", 0), ("investigate", 0)):
            for short in (False, True):
                with self.subTest(role=role, short=short):
                    self.assertEqual(remote_work.brief(self.store, "export", role, short=short)["text"].count("M1 at aaaaaaa: orders/cache.py:12"), wanted)
        with self.assertRaisesRegex(ValueError, "Unknown remark M2 of orders-app; kept are: M1"):
            remote_remarks.answer(self.store, "export", "orders-app", "M2", "fixed")
        remote_remarks.answer(self.store, "export", "orders-app", "M1", "kept: two pages load at once, orders/page.py:30")
        self.assertNotIn("M1", remote_work.brief(self.store, "export", "implement")["text"])
        self.assertIn("ANSWERED EARLIER. Raise one again only with new evidence\nM1 at aaaaaaa: orders/cache.py:12", remote_work.brief(self.store, "export", "review")["text"])
        self.assertIn(" -> kept: two pages load at once", remote_remarks.for_the_owner(self.store, "export", "orders-app")[0])
        self.assertEqual(remote_remarks.for_the_owner(self.store, "sort", "orders-app"), [])

    def test_every_place_a_review_names_is_kept_and_an_answer_ends_only_that_remark(self):
        self.approved()
        self.done_there()
        places = ["src/Order App/List.cs:12", "app/orders/[id]/page.tsx:7", ".github/workflows/ci.yml:3", "src/routes/+page.svelte:12", "C:/work/app/List.cs:12",
                  "Dockerfile:4", "orders/list.py:3", "orders/list.py:41"]
        told = verdict_log("PASS") + "".join(f"P3 {place} an unused import\n" for place in places)
        self.assertNotIn("remarks", self.record("review", told.replace("STEP 7", "Then")))
        self.assertEqual(self.record("review", told)["remarks"], [f"M{number} at aaaaaaa: {place} an unused import" for number, place in enumerate(places, 1)])
        self.assertNotIn("remarks", self.record("review", told + "Once more\nP3 M1 still holds, src/Order App/List.cs:12\nP3: M2 still holds, a.ts:7\nP3 (M3) c.yml:3\n"))
        remote_remarks.answer(self.store, "sort", "orders-app", "M7", "fixed in bbbbbbb")
        again = verdict_log("PASS", NEXT_SHA) + "P3 orders/list.py:3 an unused import\n"
        self.assertEqual(self.record("review", again.replace(":3 an", ":3 still an"), sha=NEXT_SHA)["remarks"], ["M9 at bbbbbbb: orders/list.py:3 still an unused import"])
        moved = verdict_log("PASS", "e" * 40) + "P3 orders/list.py:44 an unused import\nP3 orders/list.py:90 an unused import\n"
        self.assertEqual(self.record("review", moved, sha="e" * 40)["remarks"], ["M10 at eeeeeee: orders/list.py:90 an unused import"])

    def test_an_answered_remark_is_shown_only_where_its_file_is_changed(self):
        self.approved()
        self.done_there()
        self.assertEqual(len(self.record("review", verdict_log("PASS") + "**[P3]** \u2014 `test_list.py:3` a long name\nP3. billing/tax.py:7 a second loop\n")["remarks"]), 2)
        shown = lambda: [name in remote_work.brief(self.store, "sort", "review")["text"] for name in ("M1 at aaaaaaa: test_list.py:3", "M2 at aaaaaaa: billing/tax.py:7")]
        self.assertEqual(shown(), [True, True])
        for name in ("M1", "M2"):
            remote_remarks.answer(self.store, "sort", "orders-app", name, "outside this task")
        self.assertEqual(shown(), [True, True])
        self.approved_as("export")
        text = lambda: remote_work.brief(self.store, "export", "review", short=True)["text"]
        self.assertNotIn("ANSWERED EARLIER", text())
        self.log.write_text("Commit " + SHA + "\n1 file changed, 1 insertion(+), 1 deletion(-)\ndiff --git a/tests/test_list.py b/tests/test_list.py\n@@ -1 +1 @@\n-old\n+new\n", encoding="utf-8")
        remote_report.accept(self.store, "export", "orders-app", sha=SHA, log=str(self.log))
        self.assertEqual(("M1 at" in text(), "M2 at" in text()), (True, False))

    def follow(self, role, line, result="PASS", sha=NEXT_SHA, more=""):
        return self.record(role, verdict_log(result, sha).replace(READ, line + "\n") + role + more, result, sha=sha)

    def test_a_small_fix_is_judged_by_what_changed_since_the_whole_verdict(self):
        self.approved()
        self.done_there()
        self.record("review", verdict_log("FAIL") + "P1 orders/list.py:12 drops orders without a date\n", "FAIL")
        with self.assertRaisesRegex(ValueError, "record the new commit first"):
            remote_work.brief(self.store, "sort", "ac", difference=True)
        self.reported(NEXT_SHA)
        self.record("unit", UNIT_LOG, sha=NEXT_SHA)
        for short in (False, True):
            for role in ("ac", "review"):
                brief = remote_work.brief(self.store, "sort", role, short=short, difference=True)
                with self.subTest(role=role, short=short):
                    self.assertIn(f"git merge-base --is-ancestor {SHA} HEAD", brief["text"].replace("`", ""))
                    self.assertIn("DIFFERENCE READ: 2 of 2 files, 14 lines, since 0123456789ab", brief["text"])
                    self.assertNotIn("CHANGED FILES READ", brief["text"])
                    self.assertEqual("- aaaaaaa: P1 orders/list.py:12 drops orders without a date" in brief["text"], role == "review")
                    self.assertRegex(brief["text"], "(Only what is not|every criterion) under FOUND BEFORE" if role == "ac" else "FOUND BEFORE")
                    self.assertIn("gave the verdict before", brief["chat"])
                    self.assertNotIn("DIFFERENCE", remote_work.brief(self.store, "sort", role, short=short)["text"])
        with self.assertRaisesRegex(ValueError, "for the judges"):
            remote_work.brief(self.store, "sort", "implement", difference=True)
        line = f"DIFFERENCE READ: 2 of 2 files, 40 lines, since {SHA[:12]}"
        for wrong, problem in ((line.replace("40", "41"), "the whole change (41 lines are more than a small fix of 40)"),
                               (line.replace("2 of 2", "1 of 2"), "files of the difference (1 of 2 read)"),
                               (line.replace(SHA[:12], "0123456789ab"), "the difference since " + SHA)):
            with self.subTest(problem=problem):
                self.assertIn(problem, self.follow("review", wrong)["problem"])
        for role in ("ac", "review"):
            self.assertNotIn("problem", self.follow(role, line))
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_the_next_small_fix_counts_from_the_last_whole_verdict(self):
        self.approved()
        self.done_there()
        last = "c" * 40
        self.reported(NEXT_SHA)
        self.assertNotIn("problem", self.follow("review", f"DIFFERENCE READ: 1 of 1 files, 30 lines, since {SHA[:12]}"))
        self.record("review", f"VERDICT: BLOCKED\n{NEXT_SHA}\nNo database there\n", "BLOCKED", sha=NEXT_SHA)
        self.reported(last)
        self.assertIn("since " + SHA, self.follow("review", f"DIFFERENCE READ: 1 of 1 file, 5 lines, since {NEXT_SHA[:12]}", sha=last)["problem"])
        self.assertNotIn("problem", self.follow("review", f"DIFFERENCE READ: 1 of 1 file, 35 lines, since {SHA[:12]}", sha=last))

    def test_a_difference_needs_a_complete_verdict_on_the_same_requirements(self):
        line = f"DIFFERENCE READ: 1 of 1 files, 3 lines, since {SHA[:12]}"
        self.approved()
        self.reported()
        first = verdict_log("FAIL") + "P1 orders/list.py:12 wrong\n"
        for wrong, result in ((first.replace("STEP 7", "Then"), "FAIL"), (first.replace("1 of 1", "2 of 2"), "FAIL"), (first, "PASS")):
            with self.subTest(wrong=wrong[-200:], result=result):
                self.record("review", wrong, result)
                self.reported(NEXT_SHA)
                self.assertIn("no complete verdict", self.follow("review", line)["problem"])
        self.record("review", verdict_log("PASS"))
        task = self.tasks.snapshot("sort")
        self.tasks.revise("sort", contract(request="Sort the order list by number"), expected_revision=task["revision"])
        with self.assertRaisesRegex(ValueError, "there is none"):
            remote_work.brief(self.store, "sort", "review", difference=True)

    def test_a_difference_verdict_hands_on_what_was_found_and_a_slip_in_its_line_costs_no_whole_verdict(self):
        self.approved()
        self.done_there()
        self.record("ac", verdict_log("FAIL").replace("AC1 FAIL", "AC1 BLOCKED"), "FAIL")
        self.record("review", verdict_log("FAIL") + "P2 the migration that adds the index is missing\n", "FAIL")
        self.reported(NEXT_SHA)
        slip = self.follow("review", "DIFFERENCE: 1 file", more="\nAgain")
        self.assertIn("or, for a small fix, " + remote_work.SAMPLE_DIFFERENCE, slip["problem"])
        line = "DIFFERENCE READ: 1 of 1 files, 14 lines (10 insertions, 4 deletions), since commit " + SHA[:12]
        self.assertNotIn("problem", self.follow("review", line, "FAIL", more="\nP1 orders/list.py:30 the fix breaks paging\n"))
        self.record("review", f"VERDICT: BLOCKED\n{NEXT_SHA}\nNo test database there\n", "BLOCKED", sha=NEXT_SHA)
        self.reported("c" * 40)
        for short in (False, True):
            text = remote_work.brief(self.store, "sort", "review", short=short, difference=True)["text"]
            self.assertIn("- aaaaaaa: P2 the migration that adds the index is missing\n", text)
            self.assertIn("- bbbbbbb: P1 orders/list.py:30 the fix breaks paging\n", text)
            self.assertIn("- aaaaaaa: AC1 BLOCKED", remote_work.brief(self.store, "sort", "ac", short=short, difference=True)["text"])

    def test_numbers_at_the_commit_judged_whole_are_compared_later_too(self):
        self.approved()
        self.done_there()
        self.record("review", verdict_log("PASS").replace("1 of 1", "3 of 3") + REVIEWED)
        self.reported(NEXT_SHA)
        self.record("unit", UNIT_LOG, sha=NEXT_SHA)
        line = f"DIFFERENCE READ: 1 of 1 files, 3 lines, since {SHA[:12]}"
        self.assertNotIn("problem", self.follow("ac", line))
        self.assertIn("no complete verdict", self.follow("review", line)["problem"])
        self.assertNotEqual(self.gate()["status"], remote_work.RECORDED)

    def test_the_judges_see_what_the_plan_changed_after_the_yes(self):
        self.approved()
        task = self.tasks.snapshot("sort")
        plan = {key: value for key, value in task["proposal"].items() if key != "task_id"}
        self.tasks.propose("sort", {**plan, "technical": "Keep the rows in a static cache"}, expected_revision=task["revision"])
        for short in (False, True):
            for role in remote_work.ROLES:
                text = remote_work.brief(self.store, "sort", role, short=short)["text"]
                with self.subTest(role=role, short=short):
                    self.assertEqual("judged as if the plan did not name it\n- technical: Order the query of the list by date, descending\n+ technical: Keep the rows" in text,
                                     role in ("recheck", "review"))

    def test_a_high_risk_task_is_approved_and_judged_whole_each_time(self):
        self.approved(contract(risk="HIGH"))
        self.done_there()
        self.reported(NEXT_SHA)
        self.assertIn("no complete verdict", self.follow("review", f"DIFFERENCE READ: 1 of 1 files, 3 lines, since {SHA[:12]}")["problem"])
        task = self.tasks.snapshot("sort")
        plan = {key: value for key, value in task["proposal"].items() if key != "task_id"}
        self.assertEqual(self.tasks.propose("sort", {**plan, "technical": "Another query"}, expected_revision=task["revision"])["state"], "AWAITING_APPROVAL")

    def test_an_older_task_moves_to_another_machine_with_its_plan(self):
        value = {"id": "sort", "schema_version": 2, "profile": "software", "request": "Sort the order list", "risk": "LOW",
                 "scope": {"resources": ["notes"], "effects": ["file_write", "command"]},
                 "acceptance": [{"id": "AC1", "expected": "The newest order is the first row", "evidence_ids": ["unit"]}],
                 "evidence": [{"id": "unit", "kind": "test", "parser": "dotnet", "argv": ["dotnet", "test"], "timeout": 60}],
                 "stages": [{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []}]}
        self.proposed(value)
        self.approve()
        moved = remote_work.move_elsewhere(self.store, "sort", "orders-app")
        self.assertEqual((moved["state"], moved["evidence"]), ("AWAITING_APPROVAL", ["unit", "ac", "review"]))
        self.assertIn("ase task approve sort --proposal-hash", moved["next_action"])
        kept = self.tasks.create({**value, "id": "whole"})
        kept = self.tasks.propose("whole", {"summary": "Sort by date", "stage_ids": ["code"]}, expected_revision=kept["revision"])
        with mock.patch.object(TaskService, "propose", side_effect=ValueError("a newer rule")), self.assertRaisesRegex(ValueError, "a newer rule"):
            remote_work.move_elsewhere(self.store, "whole", "orders-app")
        self.assertEqual(self.tasks.snapshot("whole"), self.tasks.snapshot("whole") | {"state": "AWAITING_APPROVAL", "proposal_hash": kept["proposal_hash"]})
        task = self.tasks.snapshot("sort")
        self.assertEqual(task["contract"]["evidence"][0], {"id": "unit", "kind": "test", "parser": "dotnet", "recorded": True, "repository": "orders-app"})
        self.assertEqual((task["contract"]["acceptance"][0]["evidence_ids"], task["proposal"]["summary"]), (["unit", "ac", "review"], "Sort by date"))
        self.approve()
        self.assertIn("IMPLEMENTATION of sort (orders-app)", remote_work.brief(self.store, "sort", "implement")["text"])
        again = remote_work.move_elsewhere(self.store, "sort", "orders-app")
        self.assertEqual((again["state"], again["note"]), ("READY", "it is there already; nothing changed"))
        for here in (".", "orders-here"):
            with self.subTest(here=here), mock.patch.object(remote_work, "is_local", side_effect=lambda store, name: name == here), \
                    self.assertRaisesRegex(ValueError, "is a repository on this machine"):
                remote_work.move_elsewhere(self.store, "sort", here)
        value = {**value, "id": "seen", "evidence": [{"id": "unit", "kind": "manual"}]}
        self.tasks.create(value)
        with self.assertRaisesRegex(ValueError, "cannot be recorded from another machine: unit"):
            remote_work.move_elsewhere(self.store, "seen", "orders-app")

    def test_a_moved_task_keeps_its_steps_and_other_repositories_and_can_be_finished_in_git(self):
        self.workspace_in_git()
        value = contract("orders-web")
        value["evidence"].append({"id": "here", "kind": "test", "parser": "unittest", "argv": ["python", "-m", "unittest"]})
        value["acceptance"][0]["evidence_ids"].append("here")
        self.approved(value)
        obligations.step(self.store, "sort", "S1", "done", note="Done there")
        plan = self.tasks.execution_plan("sort")
        self.tasks.update_execution_plan("sort", {"checks": [*plan["checks"], {**plan["checks"][-1], "id": "edge"}]}, expected_revision=plan["revision"])
        moved = remote_work.move_elsewhere(self.store, "sort", "orders-app")
        self.assertEqual({spec["id"]: spec["repository"] for spec in self.tasks.snapshot("sort")["contract"]["evidence"]},
                         {"unit": "orders-web", "ac": "orders-web", "review": "orders-web", "here": "orders-app", "edge": "orders-app", "ac-elsewhere": "orders-app", "review-elsewhere": "orders-app"})
        self.assertIn("Changes made in this workspace before the move", moved["tell_owner"])
        self.approve()
        self.assertEqual(obligations._step_items(self.store, self.tasks.snapshot("sort")), [])
        self.assertNotIn("first approval is not recorded", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_refined_plan_is_named_to_the_owner(self):
        self.approved()
        task = self.tasks.snapshot("sort")
        plan = {key: value for key, value in task["proposal"].items() if key != "task_id"}
        self.tasks.propose("sort", {**plan, "verification": "Open the page too"}, expected_revision=task["revision"])
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        self.assertIn("Plan refined after your yes: + verification: Open the page too", remote_work.finish(self.store, "sort", ["orders-app"])["for_the_owner"])

    def test_a_verdict_on_code_here_needs_no_steps_of_a_brief(self):
        value = contract()
        value["evidence"] += [{"id": "here", "kind": "test", "argv": ["python", "-V"]}, {**verdict("review", "."), "id": "own"}]
        value["acceptance"][0]["evidence_ids"] += ["here", "own"]
        self.approved(value)
        self.assertNotIn("left_out", self.record("own", f"VERDICT: PASS\n{SHA}\nNo finding\n"))

    def test_an_answer_counts_by_its_step_lines_and_not_by_other_numbers(self):
        criteria, told = ["AC-1", "AC-10"], f"VERDICT: PASS\n{SHA}\n{READ}"
        for line in ("STEP {}: ran it", "**Step {} (search):** none", "### Step {}", "- STEP {} done, 3 OK", "| Step {} | ran it |", "step {}\tran it"):
            for named in ("AC-1 PASS\nAC-10 PASS", "5. AC-1: PASS - opened it\n| 1 | AC-10 | BLOCKED |", "- **AC-1**: PASSED\nCriterion AC-10 is PASS"):
                with self.subTest(line=line, named=named):
                    answer = told + "\n".join(line.format(number) for number in range(1, 6)) + "\n" + named
                    self.assertEqual(remote_work.left_out("ac", answer, SHA, criteria), [])
                    self.assertEqual(remote_work.left_out("ac", answer.replace("\n", "\r\n"), SHA, criteria), [])
        others = "".join(f"{number}. P3 a remark\nGroup {number}: 5 OK\n" for number in range(1, 6))
        self.assertEqual(remote_work.left_out("ac", told + others + "AC-10 PASS\nAC-1 a password, not looked at", SHA, criteria),
                         [*(f"a line that starts with STEP {number}" for number in range(1, 6)), "a line that starts with AC-1 and then PASS, FAIL or BLOCKED"])
        self.approved()
        text = remote_work.brief(self.store, "sort", "recheck")["text"]
        self.assertEqual(len(remote_work.left_out("recheck", text + "\nconnection interrupted", SHA)), 5)

    def test_a_verdict_belongs_to_the_requirements_it_judged(self):
        self.approved()
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        value = contract(acceptance=[{"id": "AC1", "expected": "The largest order is the first row",
                                      "evidence_ids": ["unit", "ac", "review"]}])
        task = self.tasks.revise("sort", value, expected_revision=self.tasks.snapshot("sort")["revision"])
        self.tasks.propose("sort", {"summary": "Sort by amount", "stage_ids": ["code"]}, expected_revision=task["revision"])
        self.approve()
        self.assertEqual(self.gate()["reasons"],
                         [f"evidence {role}: recorded for an earlier version of the requirements" for role in ("ac", "review")])
        self.record("ac", verdict_log("PASS"))
        self.record("review", verdict_log("PASS") + REVIEWED)
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_passing_verdict_with_a_failed_criterion_is_not_accepted(self):
        self.approved()
        self.done_there()
        for line in ("AC1: FAIL, equal dates keep their order", "- **AC1** - BLOCKED: I could not run the test",
                     "| AC1 | FAILED | orders/list.py:12 |"):
            with self.subTest(line=line):
                self.record("ac", verdict_log("PASS") + line + "\n")
                gate = self.gate()
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertIn("its log says: " + line, gate["reasons"][0])
        self.record("ac", verdict_log("PASS") + "AC1: PASS, blocked users stay out, a failed login is counted\nAC10: FAIL\n")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_bugfix_names_the_proof_that_was_not_checked_here(self):
        with mock.patch("ase.tasks.TaskService._approval_baseline", return_value=None):
            self.approved(contract(test_adequacy={"version": 1, "required": True},
                                   bugfix_evidence={"version": 1, "required": True}))
        self.done_there()
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("a test that failed before the fix were not checked here", gate["note"])
        self.assertIn("1. This is a bug fix. Confirm the cause", remote_work.brief(self.store, "sort", "implement")["text"])
        self.assertIn("no test fails without the fix", remote_work.brief(self.store, "sort", "review")["text"])

    def test_scope_changes_in_this_workspace_are_not_covered_by_recorded_results(self):
        self.git("init", "-q", "-b", "main")
        (self.repo / "notes" / "plan.md").write_text("Plan", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Notes")
        self.approved()
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "notes" / "list.py").write_text("rows = sorted(rows)\n", encoding="utf-8")
        gate = self.gate()
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertIn("notes/list.py", "\n".join(gate["reasons"]))
        (self.repo / "notes" / "list.py").unlink()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "report.md").write_text("Sent", encoding="utf-8")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "list.py").write_text("rows = sorted(rows)\n", encoding="utf-8")
        self.assertIn("(list.py)", "\n".join(self.gate()["reasons"]))

    def test_a_scope_written_as_an_absolute_path_is_the_same_scope(self):
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Start")
        self.approved(contract(scope={"resources": [str(self.repo / "notes")], "effects": ["file_write"]}))
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "notes" / "draft.txt").write_text("Draft", encoding="utf-8")
        self.assertIn("notes/draft.txt", "\n".join(self.gate()["reasons"]))

    def test_a_workspace_folder_inside_a_repository_is_compared_too(self):
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.base)], check=True, capture_output=True)
        (self.base / ".gitignore").write_text("state/\n*.log\n", encoding="utf-8")
        self.git("add", "-A", str(self.base))
        self.git("commit", "-q", "-m", "Start")
        self.approved()
        self.done_there()
        self.assertEqual(self.gate()["reasons"], [])
        (self.repo / "notes" / "list.py").write_text("rows = sorted(rows)\n", encoding="utf-8")
        self.assertIn("notes/list.py", "\n".join(self.gate()["reasons"]))

    def test_an_unknown_state_at_the_approval_blocks_in_a_git_workspace(self):
        self.approved()
        self.done_there()
        self.assertIn("is no Git repository", self.gate()["note"])
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Start")
        self.assertIn("at the first approval is not recorded", "\n".join(self.gate()["reasons"]))

    def test_a_commit_that_exists_here_is_not_from_another_machine(self):
        self.workspace_in_git()
        self.approved(contract("workspace"))
        self.git("switch", "-q", "-c", "task")
        (self.repo / "src" / "list.py").write_text("rows = sorted(load())\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "Sort")
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.done_there(sha, "workspace")
        reasons = self.gate()["reasons"]
        self.assertEqual((len(reasons), "is in the Git repository " + str(self.repo) in reasons[0]), (1, True), reasons)
        obligations.head(self.store, "sort", "workspace", SHA)
        self.assertNotIn("is in the Git repository", "\n".join(self.gate()["reasons"]))

    def test_a_commit_of_a_clone_in_the_scope_is_not_from_another_machine(self):
        for name, declare in (("src/app", False), ("src/shop/app", False), ("other/app", True)):
            self.clone(name, declare=declare)
        self.approved(contract("app", scope={"resources": ["src", "notes"], "effects": ["file_write"]}))
        for name in ("src/app", "src/shop/app", "other/app"):
            self.git("commit", "-q", "--allow-empty", "-m", name, folder=name)
            self.done_there(self.git("rev-parse", "HEAD", folder=name), "app")
            with self.subTest(name=name):
                self.assertIn(str(self.repo / name), "\n".join(self.gate()["blocked_reasons"]))
        self.done_there(repository="app")
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("were not looked for: other/app, src/app, src/shop/app.", gate["note"])

    def test_every_stage_needs_its_own_approval(self):
        value = contract(stages=[{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []},
                                 {"id": "release", "acceptance_ids": ["AC2"], "depends_on": ["code"]}])
        value["acceptance"].append({"id": "AC2", "expected": "The shop answers after the release", "evidence_ids": ["smoke"]})
        value["evidence"].append({"id": "smoke", "kind": "e2e", "recorded": True, "repository": "orders-app", "clauses": [
            {"id": "open", "scenario": "Open the shop", "expected": "The list is shown"}]})
        task = self.proposed(value)
        self.approve()
        brief = remote_work.brief(self.store, "sort", "implement")["text"]
        self.assertEqual(("AC1" in brief, "AC2" in brief, "smoke" in brief), (True, False, False))
        self.assertIn("- unit", brief)
        self.done_there()
        self.assertIn("Stage not approved: release", self.gate()["blocked_reasons"])
        self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code", "release"], "steps": ["Sort", "Release it"]},
                           expected_revision=self.tasks.snapshot("sort")["revision"])
        self.approve()
        with self.assertRaisesRegex(ValueError, "not approved: release"):
            remote_work.brief(self.store, "sort", "implement")
        self.approve("release")
        self.assertIn("AC2", remote_work.brief(self.store, "sort", "implement")["text"])
        self.assertNotIn("Stage not approved", "\n".join(self.gate()["blocked_reasons"]))
        self.assertEqual(task["approved_stage_ids"], [])

    def test_the_brief_names_what_no_stage_lists(self):
        value = contract(stages=[{"id": "code"}])
        value["acceptance"].append({"id": "AC2", "expected": "A guest sees no orders", "evidence_ids": ["denied"]})
        value["evidence"].append({"id": "denied", "kind": "e2e", "recorded": True, "repository": "orders-app", "clauses": [
            {"id": "guest", "scenario": "Open it as a guest", "expected": "Access denied"}]})
        self.approved(value)
        brief = remote_work.brief(self.store, "sort", "implement")["text"]
        for part in ("AC1: ", "AC2: ", "- unit", "- denied/guest"):
            self.assertIn(part, brief)

    def test_a_task_approved_before_verdicts_existed_keeps_the_full_gate(self):
        self.workspace_in_git()
        with mock.patch("ase.remote_work.validate_elsewhere"):
            value = contract("e2e-suite")
            value["evidence"] = value["evidence"][:1]
            value["acceptance"][0]["evidence_ids"] = ["unit"]
            self.approved(value)
        gate = self.gate()
        self.assertIn("Independent review session missing or duplicated", gate["reasons"])
        self.assertNotIn("repositories_elsewhere", gate)
        self.assertEqual(remote_work.task_elsewhere(self.store, "sort"), [])
        with self.assertRaisesRegex(ValueError, "add a check that runs here instead"):
            self.tasks.create({**value, "id": "again"})

    def test_what_the_owner_accepted_is_named(self):
        value = contract()
        value["evidence"].append({"id": "smoke", "kind": "e2e", "recorded": True, "repository": "orders-app", "clauses": [
            {"id": "open", "scenario": "Open the shop", "expected": "The list is shown"}]})
        value["acceptance"][0]["evidence_ids"].append("smoke")
        self.approved(value)
        self.done_there()
        self.log.write_text("The shop does not start\n", encoding="utf-8")
        obligations.record(self.store, "sort", "smoke", clause_id="open", result="BLOCKED", sha=SHA, log=self.log,
                           observed="No database there")
        self.assertEqual(self.gate()["status"], "BLOCKED")
        obligations.dispose(self.store, "sort", "smoke", clause_id="open", reason="Known",
                            user_message_ref=self.prompt("Fine without it"))
        gate, result = self.gate(), finish(self.store, "sort", "origin/main")
        self.assertEqual((gate["status"], result["status"]), (remote_work.RECORDED, "READY"))
        self.assertIn("accepted without a PASS: smoke/open.", gate["note"])
        for answer in (gate, result):
            self.assertEqual([row["id"] for row in answer["accepted_blocked"]], ["smoke/open"])
        for role in ("ac", "review"):
            self.assertIn("- smoke/open: No database there", remote_work.brief(self.store, "sort", role)["text"])
        self.assertNotIn("FIX THIS", remote_work.brief(self.store, "sort", "implement")["text"])
        self.record("ac", verdict_log("PASS") + "AC1: BLOCKED only by what the owner accepted\n")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        self.record("ac", verdict_log("PASS") + "AC1: FAIL\n")
        self.assertEqual(self.gate()["status"], "BLOCKED")

    def test_the_workspace_is_read_once_and_only_for_the_gate(self):
        self.approved()
        self.done_there()
        with mock.patch("ase.workspace_state.compare", return_value={"problem": None, "unread": []}) as looked:
            obligations.report(self.store, "sort", run_gate=False)
            self.assertEqual(looked.call_count, 0)
            obligations.report(self.store, "sort")
            self.assertEqual(looked.call_count, 1)

    def test_the_owner_accepts_unrelated_changes_in_this_workspace(self):
        self.workspace_in_git()
        self.approved()
        self.done_there()
        with self.assertRaisesRegex(ValueError, "No change in this workspace"):
            self.accept_workspace("Go on")
        (self.repo / "src" / "list.py").write_text("rows = load(all=True)\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "show the owner what it says"):
            self.accept_workspace("Go on")
        early = self.prompt("Go on")
        self.assertIn("evidence dispose sort --id .", "\n".join(self.gate()["blocked_reasons"]))
        self.gate()
        with self.assertRaisesRegex(ValueError, "predates what the gate showed"):
            self.accept_workspace(reference=early)
        self.accept_workspace("That file belongs to the other task")
        gate = self.gate()
        self.assertEqual((gate["status"], gate["accepted_blocked"][0]["id"]), (remote_work.RECORDED, WORKSPACE_REPOSITORY))
        (self.repo / "src" / "list.py").write_text("rows = load(all=False)\n", encoding="utf-8")
        self.assertEqual(self.gate()["status"], "BLOCKED")
        self.accept_workspace("Also the other task")
        (self.repo / "src" / "list.py").rename(self.repo / "src" / "rows.py")
        with self.assertRaisesRegex(ValueError, "show the owner what it says"):
            self.accept_workspace(reference=self.prompt("Go on"))
        self.assertIn("src/list.py, src/rows.py", "\n".join(self.gate()["reasons"]))

    def test_an_unknown_start_is_accepted_only_for_the_files_the_owner_saw(self):
        self.approved()
        self.done_there()
        self.git("init", "-q", "-b", "main")
        self.assertIn("Git shows no commit and nothing uncommitted", "\n".join(self.gate()["reasons"]))
        self.workspace_in_git()
        self.approve()
        self.assertIn("at the first approval is not recorded", "\n".join(self.gate()["reasons"]))
        (self.repo / "src" / "list.py").write_text("rows = load(all=True)\n", encoding="utf-8")
        self.assertRegex("\n".join(self.gate()["reasons"]), r"Git shows commit [0-9a-f]+ and not committed: src/list\.py")
        self.accept_workspace("Nothing of the task is here")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "report.md").write_text("Sent", encoding="utf-8")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.repo / "src" / "rows.py").write_text("rows = sorted(load())\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Sort")
        self.assertIn("since the owner last accepted it (src/rows.py)", "\n".join(self.gate()["reasons"]))
        self.accept_workspace("Not that one either")
        self.assertEqual([row["reason"] for row in self.gate()["accepted_blocked"]], ["Another task"] * 2)

    def test_files_in_a_repository_inside_the_workspace_are_compared_and_named(self):
        self.workspace_in_git()
        tool = self.clone("other/tool")
        (tool / "main.py").write_text("run()\n", encoding="utf-8")
        library = self.base / "library"
        library.mkdir()
        self.git("init", "-q", "-b", "main", folder=library)
        (library / "sort.py").write_text("sort()\n", encoding="utf-8")
        self.git("add", "-A", folder=library)
        self.git("commit", "-q", "-m", "Start", folder=library)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", library.as_posix(), "lib")
        self.git("commit", "-q", "-m", "Library")
        self.assertNotIn("baseline_warning", self.approved())
        self.done_there()
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        for folder, name in ((tool, "main.py"), (self.repo / "lib", "sort.py")):
            shown = (folder / name).relative_to(self.repo).as_posix()
            with self.subTest(name=shown):
                for text in ("first()\n", "second()\n"):
                    (folder / name).write_text(text, encoding="utf-8")
                    self.assertIn("(" + shown + ")", "\n".join(self.gate()["blocked_reasons"]))
                    self.accept_workspace("That is another tool")
                    self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    @contextlib.contextmanager
    def locked(self, *names):
        opened = Path.open

        def open_file(path, *arguments, **options):
            if path.name in names:
                raise PermissionError(13, "Permission denied")
            return opened(path, *arguments, **options)
        with mock.patch.object(Path, "open", open_file):
            yield

    def test_one_unreadable_file_does_not_hide_the_others(self):
        self.workspace_in_git()
        self.approved()
        self.done_there()
        (self.repo / "index.lock.vsidx").write_text("open", encoding="utf-8")
        (self.repo / "src" / "busy.py").write_text("busy()\n", encoding="utf-8")
        with self.locked("index.lock.vsidx", "busy.py"):
            self.assertIn("(src/busy.py)", "\n".join(self.gate()["blocked_reasons"]))
            self.accept_workspace("Mine")
            self.assertEqual(self.gate()["status"], remote_work.RECORDED)
            (self.repo / "src" / "list.py").write_text("rows = sorted(load())\n", encoding="utf-8")
            self.assertIn("(src/list.py)", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_file_that_was_never_readable_is_named_in_the_note(self):
        self.workspace_in_git()
        with self.locked("list.py"):
            self.approved()
            self.done_there()
            gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("Could not be read here, so not compared: src/list.py.", gate["note"])
        self.assertIn("(src/list.py)", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_folder_and_a_nested_repository_that_cannot_be_read_do_not_hide_the_others(self):
        self.workspace_in_git()
        (self.repo / "closed").mkdir()
        (self.repo / "closed" / "a.py").write_text("a()\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Closed")
        self.clone("other/tool")
        self.approved()
        self.done_there()
        linked, listing = Path.is_symlink, workspace_state._run

        def is_symlink(path):
            if path.parent.name == "closed":
                raise PermissionError(13, "Permission denied")
            return linked(path)

        def run(folder, *arguments, **options):
            if folder.name == "tool":
                raise ValueError("Safe Git ls-files failed")
            return listing(folder, *arguments, **options)
        (self.repo / "src" / "list.py").write_text("rows = sorted(load())\n", encoding="utf-8")
        with mock.patch.object(Path, "is_symlink", is_symlink), mock.patch("ase.workspace_state._run", run):
            gate = self.gate()
        self.assertIn("(closed/a.py, src/list.py)", "\n".join(gate["blocked_reasons"]))
        self.assertIn("so not compared: closed/a.py, other/tool/.", gate["note"])

    def test_a_link_is_compared_by_its_target_and_by_the_text_behind_it(self):
        self.workspace_in_git()
        plan = self.repo / "src" / "plan.txt"
        plan.write_text("first", encoding="utf-8")
        linked, target = Path.is_symlink, ["v1.txt"]
        with (mock.patch.object(Path, "is_symlink", lambda path: path.name == "plan.txt" or linked(path)),
              mock.patch("ase.workspace_state.os.readlink", lambda path: target[0])):
            self.approved(contract(scope={"resources": ["src"], "effects": ["file_write"]}))
            self.done_there()
            self.assertEqual(self.gate()["status"], remote_work.RECORDED)
            plan.write_text("second", encoding="utf-8")
            self.assertIn("(src/plan.txt)", "\n".join(self.gate()["blocked_reasons"]))
            self.accept_workspace("Mine")
            target[0] = "v2.txt"
            self.assertIn("(src/plan.txt)", "\n".join(self.gate()["blocked_reasons"]))
            self.accept_workspace("Mine too")
            with mock.patch.object(Path, "is_file", lambda path: False):
                self.assertIn("so not compared: src/plan.txt.", self.gate()["note"])

    @unittest.skipUnless(os.name == "nt", "Uses a Windows junction, which needs no rights")
    def test_a_scope_that_leads_outside_the_workspace_is_compared(self):
        import _winapi
        self.workspace_in_git()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "a.txt").write_text("first", encoding="utf-8")
        _winapi.CreateJunction(str(outside), str(self.repo / "docs"))
        self.addCleanup(os.rmdir, self.repo / "docs")
        self.approved(contract(scope={"resources": ["docs"], "effects": ["file_write"]}))
        self.done_there()
        (outside / "a.txt").write_text("second", encoding="utf-8")
        self.assertIn("(docs/a.txt)", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_workspace_git_no_longer_reads_is_shown_and_can_be_accepted(self):
        self.workspace_in_git()
        self.approved()
        self.done_there()
        (self.repo / ".git").rename(self.base / "kept-git")
        self.assertIn("Git does not read this workspace any more", "\n".join(self.gate()["blocked_reasons"]))
        self.accept_workspace("I removed it")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        (self.base / "kept-git").rename(self.repo / ".git")
        self.assertIn("at the first approval is not recorded", "\n".join(self.gate()["reasons"]))

    def test_a_submodule_without_a_valid_repository_is_named_and_not_searched_again(self):
        self.workspace_in_git()
        head = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", "160000," + head + ",lib")
        self.git("commit", "-q", "-m", "Library")
        (self.repo / "lib" / ".git").mkdir(parents=True)
        self.approved()
        self.done_there()
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("so not compared: lib/.", gate["note"])

    def test_two_names_that_differ_only_in_unreadable_letters_stay_apart(self):
        self.workspace_in_git()
        with mock.patch("ase.workspace_state._run", return_value=b"src/\xe7\xe0.sql\0src/\xf1\xea.sql\0"), \
                mock.patch("ase.workspace_state.os.fsdecode", return_value="src/list.py"):
            self.assertEqual(len(workspace_state.files(self.repo)), 2)

    def test_a_missing_git_is_not_taken_for_a_workspace_without_a_repository(self):
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.base)], check=True, capture_output=True)
        missing = ValueError("Trusted Git executable unavailable")
        with mock.patch("ase.workspace_state.trusted_git", side_effect=missing), \
                mock.patch("ase.inspection.trusted_git", side_effect=missing):
            self.approved()
            self.done_there()
            self.assertIn("Git could not read this workspace", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_broken_repository_above_the_workspace_is_none(self):
        (self.base / ".git").mkdir()
        self.approved()
        self.done_there()
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("is no Git repository", gate["note"])

    def test_a_script_without_extension_is_code_and_a_deleted_file_is_named_once(self):
        self.workspace_in_git()
        (self.repo / "bin").mkdir()
        (self.repo / "bin" / "deploy").write_text("#!/usr/bin/env python3\nrun()\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Script")
        self.approved()
        self.done_there()
        (self.repo / "bin" / "deploy").write_text("#!/usr/bin/env python3\nstop()\n", encoding="utf-8")
        (self.repo / "src" / "list.py").unlink()
        self.assertIn("(bin/deploy, src/list.py)", "\n".join(self.gate()["blocked_reasons"]))
        self.accept_workspace("Both are mine")
        self.git("commit", "-q", "-a", "-m", "Mine")
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("The owner accepted without a PASS: changes in this workspace.", gate["note"])

    @unittest.skipUnless(os.name == "nt", "Only Windows limits the length of a path")
    def test_a_file_with_a_long_path_is_compared(self):
        self.workspace_in_git()
        folder = native_path(self.repo.resolve() / ("a" * 120) / ("b" * 120))
        folder.mkdir(parents=True)
        (folder / "long.py").write_text("one()\n", encoding="utf-8")
        self.git("-c", "core.longpaths=true", "add", "-A")
        self.git("-c", "core.longpaths=true", "commit", "-q", "-m", "Long")
        self.approved()
        self.done_there()
        (folder / "long.py").write_text("two()\n", encoding="utf-8")
        self.assertIn("long.py)", "\n".join(self.gate()["blocked_reasons"]))
        shutil.rmtree(native_path(self.repo.resolve() / ("a" * 120)))

    def test_a_revised_child_keeps_the_files_of_its_inherited_approval(self):
        self.workspace_in_git()
        self.approved()
        value = {**contract(), "id": "rows", "parent_task_id": "sort", "parent_stage_id": "code"}
        self.tasks.create(value)
        (self.repo / "src" / "list.py").write_text("rows = sorted(load())\n", encoding="utf-8")
        gate = GateService(self.store).gate("rows")
        self.assertIn("(src/list.py)", "\n".join(gate["blocked_reasons"]))
        task = self.tasks.snapshot("rows")
        task = self.tasks.revise("rows", {**value, "request": "Sort the list, newest first"},
                                 expected_revision=task["revision"])
        task = self.tasks.propose("rows", {"summary": "Sort by date", "stage_ids": ["code"], "steps": ["Sort the list"],
                                           "technical": "Order the query of the list by date, descending"},
                                  expected_revision=task["revision"])
        self.tasks.approve("rows", proposal_hash=task["proposal_hash"], user_message_ref=self.prompt("Approved"),
                           approved_stage_ids=["code"])
        self.assertIn("(src/list.py)", "\n".join(GateService(self.store).gate("rows")["blocked_reasons"]))

    def test_an_approval_stands_when_the_workspace_cannot_be_remembered(self):
        self.workspace_in_git()
        self.proposed()
        with mock.patch("ase.workspace_state.remember", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.approve()["approved_stage_ids"], ["code"])
        self.done_there()
        self.assertIn("at the first approval is not recorded", "\n".join(self.gate()["reasons"]))

    def test_a_file_that_keeps_changing_is_refused_with_a_way_out(self):
        self.workspace_in_git()
        self.approved()
        self.done_there()
        (self.repo / "src" / "list.py").write_text("one()\n", encoding="utf-8")
        self.gate()
        (self.repo / "src" / "list.py").write_text("two()\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"src/list\.py.*belongs in \.gitignore.*git rm --cached"):
            self.accept_workspace("Fine")

    def test_a_workspace_that_git_cannot_read_is_never_accepted(self):
        self.workspace_in_git()
        self.approved()
        self.done_there()
        with mock.patch("ase.workspace_state.files", side_effect=ValueError("Safe Git ls-files failed")):
            reasons = "\n".join(self.gate()["blocked_reasons"])
            self.assertIn("Git could not read this workspace", reasons)
            self.assertNotIn("evidence dispose", reasons)
            with self.assertRaisesRegex(ValueError, "Git could not read this workspace"):
                self.accept_workspace("Fine")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_only_a_task_elsewhere_has_workspace_changes_accepted(self):
        self.workspace_in_git()
        value = contract()
        value["evidence"].append({"id": "here", "kind": "test", "argv": [sys.executable, "-m", "unittest"],
                                  "parser": "unittest"})
        value["acceptance"][0]["evidence_ids"].append("here")
        self.approved(value)
        with self.assertRaisesRegex(ValueError, "here the gate checks them"):
            self.accept_workspace("Fine")

    def test_an_approval_stands_when_the_repositories_cannot_be_read(self):
        self.workspace_in_git()
        self.proposed()
        (self.repo / ".meta").write_text(json.dumps({"projects": {"../shared": ""}}), encoding="utf-8")
        self.assertEqual(self.approve()["approved_stage_ids"], ["code"])

    def test_a_workspace_that_git_ignores_is_named_as_not_compared(self):
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.base)], check=True, capture_output=True)
        (self.base / ".gitignore").write_text("workspace/\n", encoding="utf-8")
        self.approved()
        self.done_there()
        self.assertIn("is no Git repository", self.gate()["note"])

    def test_a_stopped_task_is_resumed(self):
        self.approved()
        controller = WorkflowController(self.store)
        controller.request_stop("sort", reason="Later")
        self.assertIn("ase task resume sort", status_next_action(self.tasks.snapshot("sort"), False, self.store))
        self.assertIn("ase task brief sort", controller.run("sort", resume=True)["next_action"])
        self.assertIn("ase task brief sort", status_next_action(self.tasks.snapshot("sort"), False, self.store))

    def test_stored_evidence_is_checked_again_by_the_gate(self):
        with mock.patch("ase.remote_work.validate_elsewhere"):
            value = contract()
            value["evidence"] = value["evidence"][:2]
            value["acceptance"][0]["evidence_ids"] = ["unit", "ac"]
            self.approved(value)
        obligations.head(self.store, "sort", "orders-app", SHA)
        self.record("unit", UNIT_LOG)
        self.record("ac", verdict_log("PASS"))
        obligations.step(self.store, "sort", "S1", "done", note="orders/list.py")
        self.assertIn("needs separate verdicts", "\n".join(self.gate()["blocked_reasons"]))
        self.assertEqual(finish(self.store, "sort", "origin/main")["status"], "BLOCKED")

    def test_only_software_tasks_are_recorded(self):
        value = contract(profile="document")
        value["evidence"] = [{"id": "lint", "kind": "lint", "recorded": True, "repository": "docs-elsewhere"}]
        value["acceptance"][0]["evidence_ids"] = ["lint"]
        self.approved(value)
        obligations.head(self.store, "sort", "docs-elsewhere", SHA)
        self.record("lint", "0 problems")
        obligations.step(self.store, "sort", "S1", "done", note="docs/list.md")
        gate = self.gate()
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertIn("Independent review session missing", "\n".join(gate["reasons"]))

    def test_a_criterion_on_optional_evidence_needs_its_result(self):
        value = contract()
        value["evidence"].append({"id": "extra", "kind": "lint", "recorded": True, "repository": "orders-app",
                                  "required": False})
        value["acceptance"][0]["evidence_ids"].append("extra")
        self.approved(value)
        self.done_there()
        self.assertIn("AC1 rests on extra", "\n".join(self.gate()["blocked_reasons"]))
        self.record("extra", "3 problems", result="FAIL")
        self.assertEqual(self.gate()["status"], "REJECTED")
        self.record("extra", "0 problems")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_what_needs_no_source_stays_required(self):
        with mock.patch("ase.gates.GateService._operation_blockers", return_value=["Action evidence is missing: release"]), \
                mock.patch("ase.gates.GateService._authority_blockers", return_value=["Delegated work is unsettled: d1"]):
            self.approved(contract(risk="HIGH"))
            self.done_there()
            blocked = "\n".join(self.gate()["blocked_reasons"])
        for reason in ("Action evidence is missing: release", "Delegated work is unsettled: d1", "HIGH risk requires"):
            self.assertIn(reason, blocked)

    def test_a_high_risk_approval_belongs_to_the_recorded_commit(self):
        self.approved(contract(risk="HIGH"))
        with self.assertRaisesRegex(ValueError, "Record the commit first"):
            remote_work.judged_commits(self.store, "sort", ["orders-app"])
        self.done_there()
        self.assertEqual(self.gate()["status"], "BLOCKED")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--home", str(self.base / "state"), "--repo", str(self.repo), "task", "approve-high-risk", "sort",
                  "--user-message-ref", self.prompt("Yes, that commit"), "--reason", "The owner read the report"])
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        obligations.head(self.store, "sort", "orders-app", NEXT_SHA)
        self.assertIn("HIGH risk requires", "\n".join(self.gate()["blocked_reasons"]))
        obligations.head(self.store, "sort", "orders-app", SHA)
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)
        task = self.tasks.snapshot("sort")
        self.tasks.revise("sort", contract(risk="HIGH", request="Sort the order list by date and by customer"),
                          expected_revision=task["revision"])
        self.assertIn("HIGH risk requires", "\n".join(self.gate()["blocked_reasons"]))

    def test_a_dropped_task_never_answers_recorded(self):
        self.approved()
        self.done_there()
        self.assertEqual(self.gate()["status"], "RECORDED")
        task = self.tasks.snapshot("sort")
        self.tasks.transition("sort", "CANCELLED", expected_revision=task["revision"], reason="Dropped")
        self.assertEqual(self.gate()["blocked_reasons"], ["Task is cancelled"])

    def test_the_final_answer_names_a_dropped_subtask(self):
        from ase.state import write_record
        from ase.workflow import WorkflowController
        self.approved()
        self.tasks.create({**contract(), "id": "rows", "parent_task_id": "sort", "parent_stage_id": "code"})
        WorkflowController(self.store).cancel("rows", reason="Not needed", user_message_ref=self.prompt("Drop the rows part"))
        self.done_there()
        answer = remote_work.finish(self.store, "sort", ["orders-app"])
        self.assertEqual((answer["gate_status"], answer["for_the_owner"]), ("RECORDED", ["Subtask dropped, not done: rows"]))
        rare = {"path": "app.py", "line": 1, "message": "Loses a line", "occurrence": "rare", "occurrence_reason": "two runs at once"}
        write_record(self.store.db, "task", "page", {"state": "COMPLETED", "contract": {"parent_task_id": "sort"}}, expected_revision=0)
        write_record(self.store.db, "gate", "page", {"owner_findings": [rare], "review_doubts": ["The queue"]}, expected_revision=0)
        told = remote_work.finish(self.store, "sort", ["orders-app"])["for_the_owner"]
        self.assertEqual(told[1:], ["Review finding for your decision, not blocking (rare: two runs at once): app.py:1 "
                                    "Subtask page: Loses a line", "Subtask page: The queue"])

    def test_an_open_unknown_blocks(self):
        self.approved(contract(unknowns=[{"id": "zone", "statement": "Which time zone?", "status": "UNRESOLVED",
                                          "blocking_stage_ids": ["later"]}],
                               stages=[{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []},
                                       {"id": "later", "acceptance_ids": ["AC1"], "depends_on": ["code"]}]))
        self.done_there()
        self.assertEqual(self.gate()["blocked_reasons"], ["Stage not approved: later", "Unresolved unknown: zone"])

    def test_open_items_name_whatever_keeps_the_gate_closed(self):
        value = contract(risk="HIGH")
        value["evidence"].append({"id": "extra", "kind": "lint", "recorded": True, "repository": "orders-app",
                                  "required": False})
        value["acceptance"][0]["evidence_ids"].append("extra")
        self.approved(value)
        self.done_there()
        self.record("extra", "3 problems", result="FAIL")
        answer = obligations.report(self.store, "sort")
        self.assertEqual(answer["status"], "NOT_READY")
        self.assertEqual([item["status"] for item in answer["tasks"][0]["items"]], ["REJECTED"])
        for reason in ("HIGH risk requires", "AC1 rests on extra"):
            self.assertIn(reason, answer["tasks"][0]["items"][0]["problem"])
        self.assertIn("RECORDED at best", answer["tasks"][0]["note"])

    def test_open_items_are_empty_when_the_gate_is_recorded(self):
        self.approved()
        self.done_there()
        answer = obligations.report(self.store, "sort")
        self.assertEqual((answer["status"], answer["tasks"][0]["gate_status"]), ("READY", remote_work.RECORDED))

    def test_a_folder_with_the_name_of_the_repository_changes_nothing(self):
        self.approved()
        self.done_there()
        (self.repo / "orders-app").mkdir()
        (self.repo / "orders-app" / "report.txt").write_text("VERDICT: PASS", encoding="utf-8")
        self.assertEqual(self.gate()["status"], remote_work.RECORDED)

    def test_a_clone_that_appears_later_blocks_with_its_reason(self):
        self.approved()
        self.done_there()
        self.clone("orders-app")
        self.assertIn("names code on this machine", "\n".join(self.gate()["blocked_reasons"]))
        for start in (WorkflowController(self.store).run, lambda task_id: remote_work.brief(self.store, task_id, "ac")):
            with self.assertRaisesRegex(ValueError, "names code on this machine"):
                start("sort")

    def test_the_gate_names_the_clones_it_did_not_compare(self):
        self.clone("src/app", declare=True)
        self.approved()
        self.done_there()
        gate = self.gate()
        self.assertEqual(gate["status"], remote_work.RECORDED)
        self.assertIn("were not looked for: src/app.", gate["note"])

    def test_one_report_is_not_both_verdicts(self):
        self.approved()
        self.done_there()
        with self.assertRaisesRegex(ValueError, "already recorded as ac"):
            self.record("review", verdict_log("PASS"))

    def test_nothing_of_the_task_runs_here(self):
        self.approved()
        controller = WorkflowController(self.store)
        for start in (controller.run, controller.verify, lambda task_id: controller.run(task_id, resume=True)):
            with self.assertRaisesRegex(ValueError, "on another machine: `ase task gate sort"):
                start("sort")
        self.assertIn("ase task brief sort", status_next_action(self.tasks.snapshot("sort"), False, self.store))

    def test_a_task_with_evidence_here_keeps_the_full_gate(self):
        value = contract()
        value["evidence"].append({"id": "here", "kind": "test", "argv": [sys.executable, "-m", "unittest"],
                                  "parser": "unittest"})
        value["acceptance"][0]["evidence_ids"].append("here")
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Start")
        self.approved(value)
        self.done_there()
        gate = self.gate()
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertIn("Independent review session missing or duplicated", gate["reasons"])
        self.assertNotIn("repositories_elsewhere", gate)

    def test_a_session_can_be_closed_as_completed_on_the_recorded_gate(self):
        self.approved()
        for state in ("EXECUTING", "VALIDATING", "REVIEWING"):
            task = self.tasks.snapshot("sort")
            self.tasks.transition("sort", state, expected_revision=task["revision"], reason="Next")
        journal = Journal(self.store)
        closure = {"finish_reason": "completed", "summary": "Sorted by date", "next_action": "None",
                   "context": {"summary": "The list is sorted"}, "blockers": []}
        with self.assertRaisesRegex(ValueError, "COMPLETED requires"):
            journal.finish_session("sort", "lead", closure, closure_key="end", expected_revision=0,
                                   expected_context_revision=0)
        self.done_there()
        journal.finish_session("sort", "lead", closure, closure_key="end", expected_revision=0, expected_context_revision=0)
        self.assertEqual(self.tasks.snapshot("sort")["state"], "COMPLETED")

    def test_finish_reports_the_recorded_state_and_a_plain_description(self):
        self.approved()
        self.assertEqual(finish(self.store, "sort", "origin/main")["status"], "BLOCKED")
        self.done_there()
        result = finish(self.store, "sort", "origin/main")
        self.assertEqual((result["status"], result["heads"], result["reasons"]), ("READY", {"orders-app": SHA}, []))
        self.assertIn("Sort the order list by date", result["pr_body"])
        self.assertIn("not checked here", result["enforcement"])

    def test_finish_keeps_a_written_description_and_refuses_framework_words(self):
        self.approved()
        self.done_there()
        body = self.base / "body.md"
        body.write_text("Orders are sorted by date. Checked by the DevelopmentFramework gate.", encoding="utf-8")
        result = finish(self.store, "sort", "origin/main", body_file=body)
        self.assertEqual((result["status"], result["write_body_file"]), ("NOT_READY", False))
        self.assertIn("mention the framework", result["reasons"][0])


class PlanTests(RemoteWorkTestCase):
    def test_the_trace_is_left_to_the_assistant_there(self):
        task = self.proposed(contract(change_justification={"version": 1}, intent=intent()))
        self.assertIn("orders-app", task["trace_warning"])
        self.assertIn("--role investigate", task["trace_warning"])


class BriefTests(RemoteWorkTestCase):
    def test_the_brief_of_each_role(self):
        self.approved(contract(intent=intent(changes=["shared_files"], in_place=IN_PLACE)))
        texts = {role: remote_work.brief(self.store, "sort", role) for role in remote_work.ROLES}
        for role, brief in texts.items():
            with self.subTest(role=role):
                self.assertIn("Sort the order list by date, newest first", brief["text"])
                self.assertIn("R1: The newest order is first", brief["text"])
                self.assertIn(IN_PLACE, brief["text"])
                self.assertEqual("S1: Sort the list where it is loaded" in brief["text"], role in ("implement", "recheck", "review"))
                self.assertIn("at most 25 lines", brief["text"])
                self.assertTrue(brief["ascii"])
                self.assertEqual(_mentions(brief["text"]), [])
                self.assertLess(brief["characters"], 5500)
        for role in ("implement", "ac", "review"):
            self.assertIn("AC1: The newest order is the first row", texts[role]["text"])
        self.assertIn("S1: Sort the list where it is loaded", texts["implement"]["text"])
        self.assertIn("How the project does it: list order -> the query sorts", texts["implement"]["text"])
        self.assertIn("Write the tests of this change", texts["implement"]["text"])
        self.assertIn("already does that job", texts["recheck"]["text"])
        self.assertIn("- unit: this project's own test command", texts["implement"]["text"])
        self.assertIn("Shared code that does what it promises stays", texts["implement"]["text"])
        for role in ("ac", "review"):
            self.assertIn("a step you left out makes the verdict BLOCKED", texts[role]["text"])
            self.assertIn("another judge may work on this machine", texts[role]["text"])
            self.assertIn("first line only the word VERDICT", texts[role]["text"])
            self.assertIn("did not write", texts[role]["chat"])
            self.assertIn("Read only", texts[role]["text"])
        kept = next(line for line in texts["review"]["text"].splitlines() if line.startswith("Stays unchanged: "))
        self.assertIn(CATEGORIES["signatures"], kept)
        self.assertIn("The number of orders on a page", kept)
        self.assertNotIn(CATEGORIES["shared_files"], kept)

    def test_each_role_has_its_own_title_and_work_and_the_notes_on_that_machine(self):
        self.approved()
        notes = self.repo / remote_work.NOTES_FILE
        notes.parent.mkdir(exist_ok=True)
        notes.write_text("Checkout C:/work/orders, base main, `run-tests --offline`\n", encoding="utf-8")
        texts = {role: remote_work.brief(self.store, "sort", role)["text"] for role in remote_work.ROLES}
        self.assertEqual({text.partition("\n")[0] for text in texts.values()},
                         {f"Chat name: {title} of sort (orders-app)" for title in remote_work.TITLES.values()})
        for role, text in texts.items():
            with self.subTest(role=role):
                self.assertIn("ON THIS MACHINE\nCheckout C:/work/orders", text)
        for role in ("ac", "review"):
            self.assertIn("already on the server is the lead's matter and no finding", texts[role])
            self.assertIn("starts with STEP and its number", texts[role])
        for role in ("implement", "ac", "review"):
            for text in (texts[role], remote_work.brief(self.store, "sort", role, short=True)["text"]):
                self.assertRegex(text, r"by (its )?process id, never by")
        self.assertIn("a new test must fail", texts["review"])
        self.assertNotIn("a new test must fail", texts["ac"])
        self.assertIn("leave that out", texts["ac"])
        notes.write_text("Checkout D:/orders\n\n## Tests\nrun-tests\n\n", encoding="utf-8", newline="\r\n")
        part = notes.with_suffix("")
        part.mkdir()
        for name, words in {"Implement": "# The lead commits\n```\n# start\n", "ac": "No commit", "orders-app": "Never touch D:/live", "Billing.Api": "npm test"}.items():
            (part / (name + ".md")).write_text(words, encoding="utf-8")
        for short in (False, True):
            for role in remote_work.ROLES:
                brief = remote_work.brief(self.store, "sort", role, short=short)
                text = brief["text"]
                with self.subTest(role=role, short=short):
                    self.assertIn("ON THIS MACHINE\nCheckout D:/orders\n\n## Tests\nrun-tests\n", text)
                    self.assertIn("Never touch D:/live\n", text)
                    self.assertNotIn("\r", text)
                    self.assertEqual(("\n# The lead commits\n```\n# start\n" in text, "No commit" in text), (role == "implement", role == "ac"))
                    self.assertEqual(sorted(brief["notes_for_others_left_out"], key=str.lower), [
                        *(["ac"] if role != "ac" else []), "Billing.Api", *(["Implement"] if role != "implement" else [])])
        notes.write_text("Checkout D:/orders", encoding="utf-16")
        self.assertIn("Checkout D:/orders", remote_work.brief(self.store, "sort", "ac")["text"])
        notes.write_text("a" * 5000, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "more than 4096 bytes"):
            remote_work.brief(self.store, "sort", "ac")

    def test_the_short_brief_has_the_same_steps_in_a_fraction_of_the_text(self):
        self.approved(contract(intent=intent(changes=["shared_files"], in_place=IN_PLACE), assumptions=["Equal dates: the higher number first"]))
        plain = contract(assumptions=["Equal dates: the higher number first"])
        self.assertIn("Agreed: Equal dates", "\n".join(remote_work._requirements({"contract": plain})))
        for role in remote_work.ROLES:
            whole, short = (remote_work.brief(self.store, "sort", role, short=choice) for choice in (False, True))
            with self.subTest(role=role):
                self.assertTrue(short["ascii"])
                self.assertEqual(_mentions(short["text"]), [])
                self.assertLess(short["characters"], 2200)
                self.assertEqual(short["text"].partition("\n")[0], whole["text"].partition("\n")[0])
                self.assertEqual(len(remote_work.SHORT_STEPS.get(role, ())), len(remote_work.STEPS.get(role, ())))
                self.assertIn("R1: The newest order is first", short["text"])
                self.assertEqual("S1: Sort the list where it is loaded" in short["text"], role in ("implement", "recheck", "review"))
                self.assertEqual("AC1: The newest order is the first row" in short["text"], role in ("implement", "ac", "review"))
                self.assertNotIn(IN_PLACE, short["text"])
                for text in (whole["text"], short["text"]):
                    self.assertIn("Agreed: Equal dates: the higher number first", text)
                    self.assertEqual("written for the lines above, needed or not, is what this task added" in text, role == "recheck")
                    self.assertEqual("test that the plan names stays" in text or "keep each test the plan names" in text, role == "recheck")
        self.assertLess(remote_work.brief(self.store, "sort", "review", short=True)["characters"] * 2, whole["characters"])
        text = remote_work.brief(self.store, "sort", "implement", short=True)["text"]
        self.assertIn("R1: The newest order is first (agreed: may change shared files)", text)
        self.assertIn("CHECKS: unit", text)
        self.assertIn("S1: Sort the list where it is loaded", text)
        self.assertIn("Not the diff.", text)

    def test_only_the_scenarios_of_the_lead_leave_the_program_running(self):
        value = contract()
        clause = {"id": "first", "scenario": "POST an order to the local stand", "expected": "Status 201"}
        value["evidence"].append({"id": "api", "kind": "e2e", "recorded": True, "repository": "orders-app", "by": "assistant", "clauses": [clause]})
        value["acceptance"][0]["evidence_ids"].append("api")
        self.approved(value)
        both = contract(id="both", evidence=[*value["evidence"], {"id": "page", "kind": "e2e", "recorded": True, "repository": "orders-app", "clauses": [clause]}],
                        acceptance=[{**value["acceptance"][0], "evidence_ids": [*value["acceptance"][0]["evidence_ids"], "page"]}])
        self.approved_as("both", both)
        for short in (False, True):
            text = remote_work.brief(self.store, "both", "implement", short=short)["text"]
            self.assertRegex(text, r"(?is)yourself in a temporary copy of your change.*(program started)")
            text = remote_work.brief(self.store, "sort", "implement", short=short)["text"]
            with self.subTest(short=short):
                self.assertRegex(text, r"(?i)go through (this|it) yourself in a temporary copy")
                self.assertIn("POST an order to the local stand -> Status 201", text)
                self.assertNotRegex(text, "THE LEAD GOES|Leave the program started")
        for spec in ({"id": "api", "kind": "e2e", "repository": "orders-app", "by": "nobody", "clauses": [clause]},
                     {"id": "unit", "kind": "test", "recorded": True, "repository": "orders-app", "by": "assistant"}):
            with self.assertRaisesRegex(ValueError, "`by` assistant"):
                validate_evidence_spec(spec, "software")

    def test_both_forms_of_a_brief_ask_for_the_plain_variant_the_whole_branch_and_clean_copies(self):
        self.approved()
        wanted = {"implement": ("refactoring (beyond the one|the plan does not name)", "never in the checkout"),
                  "recheck": ("concurrent collection", "threads you start yourself", "caller in this project that reaches it", "plain(er variant| one)", "whole diff of the branch", "merge[d ]", "the plan names stays, "),
                  "review": ("merge base", "concurrent collection", "threads you start yourself", "caller in this project that reaches it", "P2 in what this task added, P3 in (anything older|older code)", "P1, P2 or P3", "earlier tasks?"),
                  "ac": ("merge base", "CHANGED FILES READ: 11 of 11")}
        for role, patterns in wanted.items():
            for short in (False, True):
                text = remote_work.brief(self.store, "sort", role, short=short)["text"]
                for pattern in patterns:
                    with self.subTest(role=role, short=short, pattern=pattern):
                        self.assertRegex(text, pattern)

    def test_a_plan_in_any_shape_is_printed_line_by_line(self):
        task = self.tasks.create(contract())
        plan = {"files": ["orders/queries.py: order by \"date\"", "tests/test_list.py"], "tests": "tools\\run.cmd test"}
        rows = [{"file": "orders/queries.py", "change": "order by date"}, {"file": "orders/export.py", "change": "remove the sort"}]
        for technical, lines in (({**plan, "restart": False}, "files: orders/queries.py: order by \"date\"; tests/test_list.py\nrestart: False\ntests: tools\\run.cmd test\n"),
                                 (rows, "change: order by date; file: orders/queries.py\nchange: remove the sort; file: orders/export.py\n"),
                                 ([*plan["files"], "Run:\n" + plan["tests"]], "orders/queries.py: order by \"date\"\ntests/test_list.py\nRun:\ntools\\run.cmd test\n")):
            task = self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code"], "technical": technical}, expected_revision=task["revision"])
            self.approve()
            task = self.tasks.snapshot("sort")
            for short in (False, True):
                with self.subTest(technical=technical, short=short):
                    self.assertIn("PLAN\n" + lines, remote_work.brief(self.store, "sort", "implement", short=short)["text"])

    def test_a_brief_is_cut_into_messages_the_window_takes(self):
        self.approved()
        text = remote_work.brief(self.store, "sort", "review")["text"]
        for limit in (260, 700, 1800):
            messages = remote_work.brief(self.store, "sort", "review", limit=limit)["messages"]
            with self.subTest(limit=limit):
                self.assertLessEqual(max(map(len, messages)), limit)
                self.assertTrue(all(message.startswith(f"Part {number} of a brief: do nothing, answer only READY\n")
                                    for number, message in enumerate(messages[:-1], 1)))
                self.assertTrue(messages[-1].startswith("The last part of the brief: now do it\n"))
                self.assertEqual(" ".join(message.partition("\n")[2] for message in messages).split(), text.split())
        self.assertEqual(remote_work.brief(self.store, "sort", "review", limit=9000)["messages"], [text])
        with self.assertRaisesRegex(ValueError, "at least 260"):
            remote_work.brief(self.store, "sort", "review", limit=100)

    def test_a_judge_is_sent_to_the_recorded_commit(self):
        self.approved()
        obligations.head(self.store, "sort", "orders-app", SHA)
        self.assertIn("commit " + SHA, remote_work.brief(self.store, "sort", "review")["text"])

    def test_the_brief_of_the_next_round_holds_what_to_fix(self):
        self.approved()
        self.assertNotIn("FIX THIS", remote_work.brief(self.store, "sort", "implement")["text"])
        self.done_there()
        self.record("review", verdict_log("FAIL") + "P1 orders/list.py:12 equal dates change places\n", result="FAIL")
        text = remote_work.brief(self.store, "sort", "implement")["text"]
        self.assertIn("FIX THIS, found at commit " + SHA, text)
        self.assertIn("- review FAIL: seen\n", text)
        self.assertIn("P1 orders/list.py:12 equal dates change places", text)
        self.assertIn("; the rest of the plan is done", text)
        obligations.step(self.store, "sort", "S1", "open")
        self.assertIn("; still to do from the plan: S1\n", remote_work.brief(self.store, "sort", "implement")["text"])
        obligations.head(self.store, "sort", "orders-app", NEXT_SHA)
        self.assertNotIn("FIX THIS", remote_work.brief(self.store, "sort", "implement")["text"])

    def test_findings_stay_in_the_brief_after_a_new_agreement(self):
        self.approved()
        self.done_there()
        self.record("review", verdict_log("FAIL") + "P1 orders/list.py:30 the filter by shop is lost\n", result="FAIL")
        value = contract(acceptance=[{"id": "AC1", "expected": "Equal dates go by the higher number",
                                      "evidence_ids": ["unit", "ac", "review"]}])
        task = self.tasks.revise("sort", value, expected_revision=self.tasks.snapshot("sort")["revision"])
        self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code"], "steps": ["Order equal dates"]},
                           expected_revision=task["revision"])
        self.approve()
        text = remote_work.brief(self.store, "sort", "implement")["text"]
        self.assertIn("the filter by shop is lost", text)
        self.assertIn("- review FAIL: judged before the requirements changed", text)

    def test_the_request_and_the_plan_are_handed_over_whole(self):
        request = "Sort the order list. " * 90 + "The last sentence."
        task = self.tasks.create(contract(request=request))
        self.tasks.propose("sort", {"summary": "Sort", "stage_ids": ["code"], "technical": "Order the query. " * 90 + "The last step."},
                           expected_revision=task["revision"])
        self.approve()
        for role in ("investigate", "implement", "ac", "review"):
            self.assertIn(request, remote_work.brief(self.store, "sort", role)["text"])
        self.assertIn("The last step.", remote_work.brief(self.store, "sort", "implement")["text"])

    def test_a_brief_holds_the_criteria_of_its_own_repository(self):
        value = contract()
        value["evidence"] += [{"id": "web", "kind": "test", "recorded": True, "repository": "orders-web", "parser": "node"},
                              {**verdict("ac", "orders-web"), "id": "ac-web"},
                              {**verdict("review", "orders-web"), "id": "review-web"}]
        value["acceptance"].append({"id": "AC2", "expected": "The page shows the date", "evidence_ids": ["web", "ac-web", "review-web"]})
        value["stages"][0]["acceptance_ids"].append("AC2")
        self.approved(value)
        for role in ("implement", "ac", "review"):
            with self.subTest(role=role):
                text = remote_work.brief(self.store, "sort", role, "orders-web")["text"]
                self.assertIn("AC2: The page shows the date", text)
                self.assertIn("Not in this repository, leave it out: AC1", text)
                self.assertNotIn("The newest order is the first row", text)
                self.assertIn("The task also covers orders-app", text)

    def test_every_brief_is_logged(self):
        self.approved()
        remote_work.brief(self.store, "sort", "implement")
        rows = self.store.db.execute("SELECT payload FROM runtime_events WHERE kind=?", (remote_work.BRIEF_EVENT,)).fetchall()
        self.assertEqual([json.loads(row[0])["role"] for row in rows], ["implement"])

    def test_code_is_written_only_after_the_approval(self):
        self.proposed()
        with self.assertRaisesRegex(ValueError, "follows the owner's approval"):
            remote_work.brief(self.store, "sort", "implement")
        self.assertIn("change nothing", remote_work.brief(self.store, "sort", "investigate")["text"])

    def test_text_that_a_remote_window_may_not_type_is_reported(self):
        self.approved(contract(request="Сортировать заказы по дате"))
        self.assertFalse(remote_work.brief(self.store, "sort", "implement")["ascii"])

    def test_a_task_on_this_machine_has_no_brief(self):
        value = contract(WORKSPACE_REPOSITORY)
        self.tasks.create(value)
        with self.assertRaisesRegex(ValueError, "work on it here"):
            remote_work.brief(self.store, "sort", "investigate")

    def test_one_of_several_repositories_is_named(self):
        value = contract()
        value["evidence"] += [{"id": "web", "kind": "test", "recorded": True, "repository": "orders-web", "parser": "node"},
                              {**verdict("ac", "orders-web"), "id": "ac-web"},
                              {**verdict("review", "orders-web"), "id": "review-web"}]
        value["acceptance"][0]["evidence_ids"] += ["web", "ac-web", "review-web"]
        self.tasks.create(value)
        with self.assertRaisesRegex(ValueError, "orders-app | orders-web"):
            remote_work.brief(self.store, "sort", "investigate")
        with self.assertRaisesRegex(ValueError, "Unknown repository billing"):
            remote_work.brief(self.store, "sort", "investigate", "billing")
        self.assertIn("orders-web", remote_work.brief(self.store, "sort", "investigate", "orders-web")["text"])


class CliTests(RemoteWorkTestCase):
    def cli(self, *arguments, code=0):
        run = subprocess.run([sys.executable, "-m", "ase", "--home", str(self.base / "state"), "--repo", str(self.repo),
                              *arguments], cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1"),
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return json.loads(run.stdout)

    def test_the_whole_way_from_the_brief_to_the_recorded_gate(self):
        self.approved()
        self.assertIn("RUN AFTER THE COMMIT", self.cli("task", "brief", "sort", "--role", "implement")["text"])
        self.assertIn("Read only. Judge", self.cli("task", "brief", "sort", "--role", "review", "--short")["text"])
        self.assertEqual(self.cli("task", "gate", "sort", code=3)["status"], "BLOCKED")
        self.done_there()
        self.assertEqual(self.cli("task", "gate", "sort")["status"], remote_work.RECORDED)
        self.assertEqual(self.cli("task", "open-items", "sort")["status"], "READY")
        self.assertEqual(self.cli("task", "finish", "sort", "--base", "origin/main")["status"], "READY")


if __name__ == "__main__":
    unittest.main()
