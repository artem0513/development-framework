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
from contextlib import redirect_stdout
from unittest.mock import patch

from ase import obligations, prompts
from ase.__main__ import main
from ase.gates import GateService, verification_context_hash
from ase.profiles import validate_evidence_spec
from ase.state import hash_value, read_record
from ase.store import Store
from ase.tasks import TaskService

ROOT = Path(__file__).resolve().parents[1]
REMOTE_SHA = "a" * 40
NEXT_REMOTE_SHA = "b" * 40


def contract(task_id="orders", repository="orders-api"):
    return {"id": task_id, "schema_version": 2, "profile": "document", "request": "Order flow across three services",
            "scope": {"resources": ["guide.txt"], "effects": ["file_write"]},
            "acceptance": [{"id": "AC1", "expected": "Guide exists", "evidence_ids": ["guide"]},
                           {"id": "AC2", "expected": "A real local end-to-end run across the three services shows the "
                                                     "order flow", "evidence_ids": ["flow"]}],
            "evidence": [{"id": "guide", "kind": "artifact", "path": "guide.txt"},
                         {"id": "flow", "kind": "e2e", "repository": repository, "clauses": [
                             {"id": "C1", "scenario": "S1 valid order", "expected": "HTTP 201 and the order is stored"},
                             {"id": "C2", "scenario": "S2 price feed missing",
                              "expected": "HTTP 422 and a stored validation error"}]}],
            "stages": [{"id": "draft", "acceptance_ids": ["AC1", "AC2"], "depends_on": []}]}


class ObligationTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-obligations-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "project"
        self.repo.mkdir()
        (self.repo / "guide.txt").write_text("Operating guide", encoding="utf-8")
        self.store = Store(self.repo, self.base / "state")
        self.addCleanup(self.store.close)
        self.tasks = TaskService(self.store)
        self.log = self.base / "excerpt.log"
        self.log.write_text("POST /orders -> 201 Created; order row stored", encoding="utf-8")

    def prompt(self, words, session="owner"):
        time.sleep(0.002)
        return prompts.capture(self.store, {"prompt": words, "session_id": session})["id"]

    def approved(self, value=None, steps=("Implement the flow", "Post the operations write-up after the owner's OK"), session="owner"):
        task = self.tasks.create(value or contract())
        task = self.tasks.propose(task["task_id"], {"summary": "Order flow", "stage_ids": ["draft"], "steps": list(steps)},
                                  expected_revision=task["revision"])
        self.tasks.approve(task["task_id"], proposal_hash=task["proposal_hash"], user_message_ref=self.prompt("Approved", session),
                           approved_stage_ids=["draft"])
        return task["task_id"]

    def record(self, clause, result="PASS", sha=REMOTE_SHA, observed="HTTP 201, order row present"):
        return obligations.record(self.store, "orders", "flow", clause_id=clause, result=result, sha=sha, log=self.log,
                                  observed=observed)

    def items(self, **options):
        return obligations.open_items(self.store, "orders", run_gate=False, **options)["items"]


class ContractTests(ObligationTestCase):
    def test_an_end_to_end_criterion_needs_e2e_evidence(self):
        value = contract()
        value["acceptance"][1]["evidence_ids"] = ["guide"]
        for expected in ("A real local E2E across the services", "end to end order flow", "Сквозной сценарий заказа"):
            value["acceptance"][1]["expected"] = expected
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, "end-to-end result"):
                self.tasks.create(value)
        self.assertEqual(self.tasks.create(contract())["task_id"], "orders")

    def test_recorded_evidence_shape(self):
        valid = {"id": "unit", "kind": "test", "recorded": True, "repository": "orders-api"}
        self.assertEqual(validate_evidence_spec(valid, "software"), valid)
        for spec, message in (({**valid, "argv": ["dotnet", "test"]}, "no argv"),
                              ({"id": "unit", "kind": "test", "recorded": True}, "repository"),
                              ({**valid, "kind": "probe"}, "not probe"),
                              ({**valid, "clauses": []}, "Only e2e"),
                              ({"id": "unit", "kind": "test", "argv": ["x"], "repository": "r"}, "names a repository"),
                              ({"id": "flow", "kind": "e2e", "repository": "r"}, "lists its acceptance clauses"),
                              ({"id": "flow", "kind": "e2e", "repository": "r", "recorded": False,
                                "clauses": [{"id": "C1", "scenario": "s", "expected": "e"}]}, "always recorded"),
                              ({"id": "flow", "kind": "e2e", "repository": "r",
                                "clauses": [{"id": "C1", "scenario": "s"}]}, "id, scenario and expected"),
                              ({"id": "flow", "kind": "e2e", "repository": "r",
                                "clauses": [{"id": "C1", "scenario": "s", "expected": "e"},
                                            {"id": "C1", "scenario": "t", "expected": "f"}]}, "Duplicate")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                validate_evidence_spec(spec, "software")

    def test_proposal_steps_are_a_list_of_strings(self):
        task = self.tasks.create(contract())
        for steps in ("one step", [""], [1]):
            with self.subTest(steps=steps), self.assertRaisesRegex(ValueError, "Proposal steps"):
                self.tasks.propose("orders", {"summary": "s", "stage_ids": ["draft"], "steps": steps},
                                   expected_revision=task["revision"])


class RecordedEvidenceTests(ObligationTestCase):
    def test_record_validates_clause_result_commit_and_log(self):
        self.approved()
        for arguments, message in ((dict(clause=None), "per clause"), (dict(clause="C9"), "per clause"),
                                   (dict(clause="C1", result="PASSED"), "--result"),
                                   (dict(clause="C1", sha="abc1234"), "full commit id")):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, message):
                self.record(**arguments)
        with self.assertRaisesRegex(ValueError, "runs with `ase task check`"):
            obligations.record(self.store, "orders", "guide", result="PASS", sha=REMOTE_SHA, log=self.log, observed="x")
        self.log.write_bytes(b"x" * (obligations.LOG_EXCERPT_LIMIT_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "log excerpt"):
            self.record("C1")

    def test_record_keeps_a_redacted_copy_of_the_log(self):
        self.approved()
        self.log.write_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789\nHTTP 201", encoding="utf-8")
        entry = self.record("C1")
        self.log.unlink()
        copied = Path(entry["log"]).read_text(encoding="utf-8")
        self.assertIn("HTTP 201", copied)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", copied)
        self.assertEqual(entry["repository"], "orders-api")

    def test_remote_results_count_only_at_the_recorded_head(self):
        self.approved()
        problems = {item["id"]: item for item in self.items()}
        self.assertEqual(problems["orders-api"]["status"], "UNKNOWN_HEAD")
        self.assertEqual((problems["flow/C1"]["status"], problems["flow/C2"]["status"]), ("MISSING", "MISSING"))
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.record("C1")
        self.record("C2", observed="HTTP 422, validation error stored")
        self.assertEqual([item for item in self.items() if item["kind"] in {"clause", "repository"}], [])
        obligations.head(self.store, "orders", "orders-api", NEXT_REMOTE_SHA)
        stale = [item for item in self.items() if item["kind"] == "clause"]
        self.assertEqual({item["status"] for item in stale}, {"STALE"})
        with self.assertRaisesRegex(ValueError, "known: |names: orders-api"):
            obligations.head(self.store, "orders", "billing-api", REMOTE_SHA)

    def test_blocked_stays_open_until_the_owner_accepts_that_record(self):
        self.approved()
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.record("C1")
        early = self.prompt("Accept it")
        self.record("C2", result="BLOCKED", observed="HTTP 500 after validation; price feed down")
        blocked = [item for item in self.items() if item["id"] == "flow/C2"]
        self.assertEqual(blocked[0]["status"], "BLOCKED")
        self.assertIn("HTTP 422", blocked[0]["expected"])
        for reference, message in (("chat:owner said ok", "Only the owner accepts"), (early, "predates")):
            with self.subTest(reference=reference), self.assertRaisesRegex(ValueError, message):
                obligations.dispose(self.store, "orders", "flow", clause_id="C2", user_message_ref=reference,
                                    reason="Price feed is down locally")
        with self.assertRaisesRegex(ValueError, "Only a current BLOCKED record"):
            obligations.dispose(self.store, "orders", "flow", clause_id="C1", user_message_ref=self.prompt("ok"),
                                reason="x")
        obligations.dispose(self.store, "orders", "flow", clause_id="C2", user_message_ref=self.prompt("Accept C2"),
                            reason="Price feed is down locally")
        report = obligations.open_items(self.store, "orders", run_gate=False)
        self.assertEqual([row["id"] for row in report["accepted_blocked"]], ["flow/C2"])
        self.assertFalse([item for item in report["items"] if item["kind"] == "clause"])
        self.record("C2", result="BLOCKED", observed="HTTP 500 again")
        self.assertEqual([item["id"] for item in self.items() if item["kind"] == "clause"], ["flow/C2"])

    def test_fail_rejects_and_open_results_block_the_gate(self):
        self.approved(steps=())
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.record("C1")
        gate = GateService(self.store).gate("orders")
        self.assertIn("Mandatory AC proof missing/failed: AC2/flow", gate["blocked_reasons"])
        self.assertTrue(any(reason.startswith(obligations.ITEM_PREFIX) and "flow/C2" in reason
                            for reason in gate["blocked_reasons"]))
        self.record("C2", result="FAIL", observed="HTTP 500")
        self.assertIn("Mandatory AC proof missing/failed: AC2/flow", GateService(self.store).gate("orders")["rejected_reasons"])
        self.record("C2", observed="HTTP 422, validation error stored")
        gate = GateService(self.store).gate("orders")
        self.assertFalse([reason for reason in gate["reasons"] if "flow" in reason])

    def test_check_runs_no_recorded_evidence(self):
        self.approved()
        checks = self.tasks.execution_plan("orders")
        from ase.workflow import WorkflowController
        bundle = WorkflowController(self.store).check("orders")
        self.assertEqual([result["id"] for result in bundle["results"]], ["guide"])
        self.assertEqual(len(checks["checks"]), 2)

    def test_records_bind_verification_and_reach_the_packet(self):
        self.approved()
        value = self.tasks.snapshot("orders")["contract"]
        before = verification_context_hash(self.store, value, "orders")
        self.assertEqual(before, hash_value({"version": 1, "stage_id": None, "actions": []}))
        self.assertEqual(obligations.packet_files(self.store, "orders"), ([], []))
        self.record("C1")
        self.assertNotEqual(verification_context_hash(self.store, value, "orders"), before)
        files, missing = obligations.packet_files(self.store, "orders")
        self.assertEqual(missing, [])
        self.assertEqual([item["path"] for item in files],
                         ["_ase_context/recorded_evidence.json", "_ase_context/recorded_logs/flow__C1.txt"])
        self.assertIn("HTTP 201", json.loads(files[0]["content"])["records"]["flow/C1"]["observed"])


@unittest.skipUnless(shutil.which("git"), "git required")
class LocalRepositoryTests(ObligationTestCase):
    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *arguments], check=True, capture_output=True, text=True).stdout.strip()

    def test_workspace_head_is_read_from_git_and_must_be_clean(self):
        self.git("init", "-q")
        self.git("add", "guide.txt")
        self.git("commit", "-q", "-m", "initial")
        self.approved(contract(repository="."))
        sha = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "on this machine"):
            obligations.head(self.store, "orders", ".", sha)
        self.record("C1", sha=sha)
        self.record("C2", sha=sha)
        self.assertFalse([item for item in self.items() if item["kind"] in {"clause", "repository"}])
        (self.repo / "guide.txt").write_text("Changed guide", encoding="utf-8")
        self.assertEqual({item["status"] for item in self.items() if item["kind"] == "clause"}, {"STALE"})
        self.git("commit", "-q", "-am", "change")
        self.assertIn("recorded at", self.items()[0]["problem"])
        report = obligations.open_items(self.store, "orders")
        self.assertNotIn("note", report)
        gate = [item for item in report["items"] if item["kind"] == "gate"]
        self.assertEqual(len(gate), 1)
        self.assertNotIn(obligations.ITEM_PREFIX, gate[0]["problem"])
        self.assertIn("plan step S1 open", "\n".join(obligations.report(self.store, "orders")["summary"]))
        fast = "\n".join(obligations.report(self.store, "orders", run_gate=False)["summary"])
        self.assertIn("- last gate run: BLOCKED;", fast)

    def test_a_task_that_cannot_be_checked_is_one_open_item_and_hides_no_other(self):
        self.git("init", "-q")
        self.git("add", "guide.txt")
        self.git("commit", "-q", "-m", "initial")
        value = {**contract(repository="."), "profile": "software"}
        value["evidence"][0] = {"id": "guide", "kind": "test", "argv": [sys.executable, "-m", "unittest"], "parser": "unittest"}
        self.approved(value)
        self.approved(contract("refunds"))
        self.git("worktree", "add", "-q", "-b", "helper", ".claude/worktrees/helper")
        for chosen in ({}, {"session": "owner"}):
            with self.subTest(chosen=chosen):
                report = obligations.report(self.store, **chosen)
                rows = {row["task_id"]: row["items"] for row in report["tasks"]}
                self.assertEqual((report["status"], sorted(rows)), ("NOT_READY", ["orders", "refunds"]))
                self.assertEqual([item["status"] for item in rows["orders"]], ["UNCHECKED"])
                self.assertIn("clause flow/C1: not recorded", "\n".join(report["summary"]))
                self.assertRegex("\n".join(report["summary"]), "task orders: could not be checked .*requires separate verified project")
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            obligations.report(self.store, "missing")

    def test_a_task_whose_gate_meets_a_locked_database_is_one_open_item(self):
        value = contract()
        self.approved({**value, "acceptance": value["acceptance"][:1], "evidence": value["evidence"][:1],
                       "stages": [{"id": "draft", "acceptance_ids": ["AC1"], "depends_on": []}]})
        other = sqlite3.connect(self.store.root / "memory.sqlite3", isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.store.db.execute("PRAGMA busy_timeout=1")
        report = obligations.report(self.store, session="owner")
        self.assertEqual((report["status"], [item["status"] for item in report["tasks"][0]["items"]]), ("NOT_READY", ["UNCHECKED"]))
        self.assertIn("could not be checked (database is locked)", "\n".join(report["summary"]))


class ReviewScenarioTests(ObligationTestCase):
    def test_a_recorded_test_passes_only_with_executed_test_counts(self):
        value = contract()
        value["evidence"].append({"id": "unit", "kind": "test", "recorded": True, "repository": "orders-api",
                                  "parser": "unittest"})
        value["acceptance"][0]["evidence_ids"] = ["guide", "unit"]
        self.approved(value, steps=())
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)

        def unit(output, result="PASS"):
            self.log.write_text(output, encoding="utf-8")
            obligations.record(self.store, "orders", "unit", result=result, sha=REMOTE_SHA, log=self.log, observed="x")
            return [item["problem"] for item in self.items() if item["id"] == "unit"]
        self.assertEqual(unit("OK"), ["PASS recorded, but its log shows no executed test count: the evidence names its "
                                      "`parser` and the excerpt keeps the runner's own result lines"])
        self.assertEqual(unit("Ran 3 tests in 0.1s\n\nFAILED (failures=1)"),
                         ["PASS recorded, but its log shows failed or skipped tests"])
        self.assertEqual(unit("Ran 3 tests in 0.1s\n\nOK"), [])
        with self.assertRaisesRegex(ValueError, "Unsupported test parser"):
            validate_evidence_spec({"id": "unit", "kind": "test", "recorded": True, "repository": "r", "parser": "x"},
                                   "software")
        artifact = {"id": "report", "kind": "artifact", "path": "report.xml", "parser": "junit"}
        self.assertEqual(validate_evidence_spec(artifact, "document"), artifact)

    def test_paused_and_still_approved_tasks_are_checked_without_a_task_id(self):
        self.approved()
        self.assertEqual(obligations.report(self.store, run_gate=False)["status"], "NOT_READY")
        task = self.tasks.snapshot("orders")
        self.tasks.transition("orders", "PAUSED", expected_revision=task["revision"], reason="Paused for the owner")
        report = obligations.report(self.store, run_gate=False)
        self.assertEqual((report["status"], [row["task_id"] for row in report["tasks"]]), ("NOT_READY", ["orders"]))
        task = self.tasks.snapshot("orders")
        self.tasks.transition("orders", "CANCELLED", expected_revision=task["revision"], reason="Dropped")
        self.assertEqual(obligations.report(self.store, run_gate=False), {"status": "READY", "tasks": [], "summary": []})
        with self.assertRaisesRegex(ValueError, "terminal task"):
            self.record("C1")

    def test_approvals_before_step_tracking_keep_their_old_gate(self):
        self.approved()
        approval = read_record(self.store.db, "approval", "orders")
        from ase.state import transaction, write_record
        from ase.tasks import TRACKED_STEPS_FIELD
        with transaction(self.store.db) as db:
            write_record(db, "approval", "orders", {key: value for key, value in approval["payload"].items()
                                                    if key != TRACKED_STEPS_FIELD}, expected_revision=approval["revision"])
        self.assertFalse([item for item in self.items() if item["kind"] == "step"])
        with self.assertRaisesRegex(ValueError, "before plan steps were tracked"):
            obligations.step(self.store, "orders", "S1", "done", note="Commit")

    def test_a_drop_needs_an_owner_prompt_after_the_approval(self):
        early = self.prompt("Drop the write-up when you get there")
        self.approved()
        with self.assertRaisesRegex(ValueError, "predates the plan approval"):
            obligations.step(self.store, "orders", "S2", "dropped-by-owner", note="Not needed", user_message_ref=early)

    def test_an_edited_clause_needs_a_new_record(self):
        self.approved()
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.record("C1")
        changed = contract()
        changed["evidence"][1]["clauses"][0]["expected"] = "HTTP 201, the order is stored and a message is sent"
        self.tasks.revise("orders", changed, expected_revision=self.tasks.snapshot("orders")["revision"])
        problems = {item["id"]: item.get("problem") for item in self.items()}
        self.assertEqual(problems["flow/C1"], "recorded for an earlier version of this evidence")
        self.assertEqual(obligations.packet_files(self.store, "orders"), ([], []))

    def test_an_altered_log_reopens_the_result_and_leaves_the_packet(self):
        self.approved()
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        entry = self.record("C1")
        Path(entry["log"]).write_text("HTTP 201 and something else", encoding="utf-8")
        problems = {item["id"]: item.get("problem") for item in self.items()}
        self.assertEqual(problems["flow/C1"], "its recorded log was altered")
        files, missing = obligations.packet_files(self.store, "orders")
        self.assertEqual([item["path"] for item in files], ["_ase_context/recorded_evidence.json"])
        self.assertEqual(missing, ["Recorded evidence log unavailable: flow/C1"])
        self.assertIn("owner_accepted_blocked", json.loads(files[0]["content"])["note"])

    def test_recording_the_same_head_again_keeps_the_verification_binding(self):
        self.approved()
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        binding = obligations.context_binding(self.store, "orders")
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.assertEqual(obligations.context_binding(self.store, "orders"), binding)

    def test_owner_accepted_blocked_is_named_in_the_evidence_result(self):
        self.approved(steps=())
        obligations.head(self.store, "orders", "orders-api", REMOTE_SHA)
        self.record("C1")
        self.record("C2", result="BLOCKED", observed="HTTP 500 after validation")
        obligations.dispose(self.store, "orders", "flow", clause_id="C2", user_message_ref=self.prompt("Accept C2"),
                            reason="Price feed is down locally")
        gate = GateService(self.store).gate("orders")
        self.assertIn("BLOCKED accepted by the owner: flow/C2", gate["profile_evidence"]["by_id"]["flow"]["method"])
        self.assertFalse([reason for reason in gate["reasons"] if "flow" in reason])
        accepted = json.loads(obligations.packet_files(self.store, "orders")[0][0]["content"])["owner_accepted_blocked"]
        self.assertEqual(list(accepted), ["flow/C2"])
        self.record("C2", result="BLOCKED", observed="HTTP 500 again")
        accepted = json.loads(obligations.packet_files(self.store, "orders")[0][0]["content"])["owner_accepted_blocked"]
        self.assertEqual(accepted, {})

    def test_a_stale_check_run_stays_open_while_repositories_are_elsewhere(self):
        self.approved(steps=())
        from ase.workflow import WorkflowController
        WorkflowController(self.store).check("orders")
        self.assertFalse([item for item in self.items() if item["id"] == "guide"])
        (self.repo / "guide.txt").write_text("Edited after the check", encoding="utf-8")
        checked = obligations.open_items(self.store, "orders")["items"]
        self.assertEqual([item["status"] for item in checked if item["id"] == "guide"], ["STALE"])
        self.assertEqual([item["status"] for item in self.items() if item["id"] == "guide"], ["FAIL"])

    def test_a_stage_gate_checks_recorded_evidence_but_not_plan_steps(self):
        self.approved()
        stage = GateService(self.store).gate("orders", "draft")
        self.assertFalse([reason for reason in stage["reasons"] if "plan step" in reason])
        self.assertTrue([reason for reason in stage["reasons"] if "flow/C1" in reason])
        self.assertTrue([reason for reason in GateService(self.store).gate("orders")["reasons"] if "plan step S1" in reason])

    def test_an_unfinished_child_stays_open_while_repositories_are_elsewhere(self):
        self.approved(steps=())
        child = {"id": "orders-guide", "schema_version": 2, "profile": "document", "request": "Write the guide part",
                 "scope": {"resources": ["guide.txt"], "effects": ["file_write"]},
                 "acceptance": [{"id": "AC1", "expected": "Guide exists", "evidence_ids": ["guide"]}],
                 "evidence": [{"id": "guide", "kind": "artifact", "path": "guide.txt"}],
                 "stages": [{"id": "outline", "acceptance_ids": ["AC1"], "depends_on": []}],
                 "parent_task_id": "orders", "parent_stage_id": "draft"}
        self.tasks.create(child)
        children = [item for item in self.items() if item["kind"] == "child"]
        self.assertEqual([(item["id"], item["status"]) for item in children], [("orders-guide", "READY")])
        self.assertEqual(obligations.active_task_ids(self.store), ["orders"])

    def test_the_quick_lane_cannot_carry_an_e2e_criterion(self):
        from ase.quick import contract as quick_contract
        value = quick_contract(task_id="quick-e2e", request="Prove the checkout end-to-end across services",
                               resources=["guide.txt"], test_command="python -m unittest", source="chat:request",
                               backend="claude")
        with self.assertRaisesRegex(ValueError, "use the full path"):
            self.tasks.create(value)


@unittest.skipUnless(shutil.which("git"), "git required")
class NestedCloneTests(ObligationTestCase):
    def git(self, folder, *arguments):
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *arguments], check=True, capture_output=True, text=True).stdout.strip()

    def test_a_declared_nested_clone_is_read_from_git(self):
        clone = self.repo / "src" / "orders"
        clone.mkdir(parents=True)
        (self.repo / ".meta").write_text(json.dumps({"projects": {"src/orders": "https://example.invalid/orders.git"}}),
                                         encoding="utf-8")
        (self.repo / ".gitignore").write_text("src/orders/\n", encoding="utf-8")
        self.git(self.repo, "init", "-q")
        self.git(clone, "init", "-q")
        (clone / "service.txt").write_text("v1", encoding="utf-8")
        self.git(clone, "add", "service.txt")
        self.git(clone, "commit", "-q", "-m", "initial")
        self.approved(contract(repository="src/orders"))
        sha = self.git(clone, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "on this machine"):
            obligations.head(self.store, "orders", "src/orders", sha)
        self.record("C1", sha=sha)
        self.record("C2", sha=sha)
        self.assertFalse([item for item in self.items() if item["kind"] in {"clause", "repository"}])
        (clone / "service.txt").write_text("v2", encoding="utf-8")
        self.assertEqual({item["status"] for item in self.items() if item["kind"] == "clause"}, {"STALE"})


class PlanStepTests(ObligationTestCase):
    def test_steps_are_tracked_after_approval(self):
        task = self.tasks.create(contract())
        self.tasks.propose("orders", {"summary": "s", "stage_ids": ["draft"], "steps": ["Implement"]},
                           expected_revision=task["revision"])
        with self.assertRaisesRegex(ValueError, "once the owner approved"):
            obligations.step(self.store, "orders", "S1", "done", note="commit")

    def test_open_awaiting_done_and_owner_drop(self):
        self.approved()
        steps = [item for item in self.items() if item["kind"] == "step"]
        self.assertEqual([(item["id"], item["status"]) for item in steps], [("S1", "open"), ("S2", "open")])
        with self.assertRaisesRegex(ValueError, "step note"):
            obligations.step(self.store, "orders", "S1", "done")
        with self.assertRaisesRegex(ValueError, "Unknown plan step"):
            obligations.step(self.store, "orders", "S3", "done", note="x")
        with self.assertRaisesRegex(ValueError, "only for dropped-by-owner"):
            obligations.step(self.store, "orders", "S1", "done", note="x", user_message_ref="prompt:x")
        obligations.step(self.store, "orders", "S1", "done", note="Commit on the feature branch")
        obligations.step(self.store, "orders", "S2", "awaiting-owner", note="Asked the owner to approve posting")
        steps = [item for item in self.items() if item["kind"] == "step"]
        self.assertEqual([(item["id"], item["status"]) for item in steps], [("S2", "awaiting-owner")])
        self.assertIn("plan step S2 awaiting-owner", " ".join(GateService(self.store).gate("orders")["blocked_reasons"]))
        with self.assertRaisesRegex(ValueError, "Only the owner drops"):
            obligations.step(self.store, "orders", "S2", "dropped-by-owner", note="Not needed")
        obligations.step(self.store, "orders", "S2", "dropped-by-owner", note="Not needed",
                         user_message_ref=self.prompt("Drop the write-up"))
        self.assertFalse([item for item in self.items() if item["kind"] == "step"])

    def test_a_plan_the_owner_never_approved_is_shown_and_blocks_nothing(self):
        task = self.tasks.create(contract())
        self.tasks.propose("orders", {"summary": "Order flow", "stage_ids": ["draft"]}, expected_revision=task["revision"])
        report = obligations.report(self.store, run_gate=False)
        self.assertEqual((report["status"], report["tasks"], report["waiting"]), ("READY", [], ["orders"]))
        self.assertIn("has not approved the plan of orders", report["summary"][-1])
        self.assertNotIn("waiting", obligations.report(self.store, "orders", run_gate=False))

    def test_a_new_proposal_reopens_its_steps(self):
        self.approved()
        obligations.step(self.store, "orders", "S1", "done", note="Commit")
        task = self.tasks.snapshot("orders")
        task = self.tasks.propose("orders", {"summary": "Changed", "stage_ids": ["draft"], "steps": ["Implement", "Post"]},
                                  expected_revision=task["revision"])
        kinds = [item["kind"] for item in obligations.open_items(self.store, "orders", run_gate=False)["items"]]
        self.assertIn("approval", kinds)
        self.assertNotIn("step", kinds)
        self.assertEqual(obligations.active_task_ids(self.store), ["orders"])
        self.assertEqual(obligations.report(self.store, run_gate=False)["status"], "NOT_READY")
        self.tasks.approve("orders", proposal_hash=task["proposal_hash"], user_message_ref=self.prompt("Approved again"),
                           approved_stage_ids=["draft"])
        steps = [(item["id"], item["status"]) for item in self.items() if item["kind"] == "step"]
        self.assertEqual(steps, [("S1", "open"), ("S2", "open")])
        self.assertEqual(obligations.active_task_ids(self.store), ["orders"])


class SessionTests(ObligationTestCase):
    def shown(self, session):
        report = obligations.report(self.store, run_gate=False, session=session)
        self.assertEqual({row["task_id"] for row in report["tasks"] if not row["items"]}, set())
        return report["status"], sorted(row["task_id"] for row in report["tasks"]), report.get("others", "")

    def test_a_session_sees_its_own_tasks_in_full_and_the_others_by_name(self):
        self.approved()
        self.approved(contract("refunds"), session="second")
        request = self.prompt("Sort the invoices", "second")
        self.approved({**contract("invoices"), "sources": [{"id": "REQUEST", "locator": request + " (owner wrote: Sort them)"}]})
        self.assertEqual(self.shown("owner")[:2], ("NOT_READY", ["invoices", "orders"]))
        self.assertIn(": refunds (", self.shown("owner")[2])
        self.assertEqual(self.shown("second")[:2], ("NOT_READY", ["invoices", "refunds"]))
        report = obligations.report(self.store, run_gate=False, session="third")
        self.assertEqual((report["status"], report["tasks"], report["summary"]), ("READY", [], []))
        self.assertIn(": invoices, refunds, orders (", report["others"])
        everything = obligations.report(self.store, run_gate=False)
        self.assertEqual((len(everything["tasks"]), "others" in everything), (3, False))

    def test_a_task_nobody_worked_on_in_the_chat_is_only_named_also_where_no_message_was_captured(self):
        task = self.tasks.create(contract())
        task = self.tasks.propose("orders", {"summary": "Order flow", "stage_ids": ["draft"]}, expected_revision=task["revision"])
        self.tasks.approve("orders", proposal_hash=task["proposal_hash"], user_message_ref="chat:yes", approved_stage_ids=["draft"])
        self.assertEqual(self.shown("any")[:2], ("READY", []))
        self.assertIn(": orders (", self.shown("any")[2])

    def test_one_line_names_the_task_touched_last_and_the_others_by_name(self):
        for name in ("orders", "refunds"):
            self.approved({**contract(), "id": name})
        time.sleep(0.002)
        obligations.step(self.store, "orders", "S1", "awaiting-owner", note="Which address?\nThe old one " + "x" * 200)
        obligations.report(self.store)
        line = obligations.report(self.store, run_gate=False)["line"]
        self.assertRegex(line, r"^Task orders \(READY\) is not done, \d+ open: .*\(all: `ase task open-items orders`\); also open in this chat: refunds$")
        self.assertNotIn("\n", line)
        self.assertLess(len(line), 400)

    def test_a_changed_plan_stays_with_the_session_that_approved_the_earlier_one(self):
        self.approved()
        task = self.tasks.snapshot("orders")
        self.tasks.propose("orders", {"summary": "Changed", "stage_ids": ["draft"]}, expected_revision=task["revision"])
        self.assertEqual(self.shown("owner"), ("NOT_READY", ["orders"], ""))

    def test_a_plan_waiting_for_the_owner_is_named_where_it_was_asked_for(self):
        for number in range(5):
            request = self.prompt("Order flow", "asked" if number == 4 else "owner")
            task = self.tasks.create({**contract(f"plan{number}"), "sources": [{"id": "REQUEST", "locator": request}]})
            self.tasks.propose(task["task_id"], {"summary": "s", "stage_ids": ["draft"]}, expected_revision=task["revision"])
        report = obligations.report(self.store, run_gate=False, session="asked")
        self.assertEqual((report["status"], report["waiting"]), ("READY", ["plan4"]))
        self.assertIn(": plan3, plan2, plan1, plan0 (", report["others"])


class OpenItemsCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-open-items-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "project"
        self.repo.mkdir()
        (self.repo / "guide.txt").write_text("Operating guide", encoding="utf-8")
        self.environment = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")

    def cli(self, *arguments, code=0):
        run = subprocess.run([sys.executable, "-m", "ase", "--home", str(self.base / "state"), "--repo", str(self.repo),
                              *arguments], cwd=ROOT, env=self.environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return json.loads(run.stdout)

    def chat(self, session, *arguments):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session, "CODEX_SESSION_ID": "", "CODEX_THREAD_ID": ""}), \
                redirect_stdout(io.StringIO()) as out:
            main(["--home", str(self.base / "state"), "--repo", str(self.repo), *arguments])
        return json.loads(out.getvalue())

    def owned(self, session):
        report = self.chat("", "task", "open-items", "--no-gate", "--session", session)
        return [task["task_id"] for task in report["tasks"]] + report.get("waiting", [])

    def test_a_chat_answers_for_the_tasks_it_changed_or_restored(self):
        def saved(name, value):
            (self.base / name).write_text(json.dumps(value), encoding="utf-8")
            return str(self.base / name)
        task = self.chat("creator", "task", "create", "--file", saved("contract.json", contract()))
        self.assertEqual(task["state"], "DRAFT")
        proposal = saved("proposal.json", {"summary": "s", "stage_ids": ["draft"], "steps": ["Implement"]})
        task = self.chat("", "task", "propose", "orders", "--file", proposal, "--expected-revision", str(task["revision"]))
        self.assertEqual((self.owned("creator"), self.owned("reader")), (["orders"], []))
        self.chat("approver", "task", "approve", "orders", "--proposal-hash", task["proposal_hash"], "--stage", "draft",
                  "--user-message-ref", "chat:approved")
        for command in (("status",), ("report",), ("gate",), ("continuity-snapshot",),
                        *(("task", name) for name in ("status", "gate", "open-items", "findings", "hunks"))):
            with self.subTest(command=command):
                self.assertNotIn("error", self.chat("reader", *command, "orders"))
                self.assertEqual(self.owned("reader"), [])
        self.assertEqual(self.owned("approver"), ["orders"])
        for session in ("later", "later"):
            self.assertEqual(self.chat(session, "restore", "orders")["task_id"], "orders")
            self.assertEqual(self.owned(session), ["orders"])
        store = Store(self.repo, self.base / "state")
        self.addCleanup(store.close)
        rows = store.db.execute("SELECT key,revision FROM runtime_records WHERE kind='work_session' ORDER BY key")
        self.assertEqual([tuple(row) for row in rows], [("orders:approver", 1), ("orders:creator", 1), ("orders:later", 1)])

    def approved(self):
        store = Store(self.repo, self.base / "state")
        tasks = TaskService(store)
        task = tasks.create(contract())
        task = tasks.propose("orders", {"summary": "s", "stage_ids": ["draft"], "steps": ["Implement"]}, expected_revision=task["revision"])
        tasks.approve("orders", proposal_hash=task["proposal_hash"], user_message_ref="chat:approved", approved_stage_ids=["draft"])
        store.close()

    def test_a_command_beside_the_task_does_not_bind_the_chat_to_it(self):
        self.approved()
        claim = self.base / "claim.json"
        claim.write_text(json.dumps({"topic": "orders", "statement": "Orders are stored once", "observed_at": "2026-01-05T10:00:00Z",
                                     "source_refs": ["guide.txt"], "task_id": "orders"}), encoding="utf-8")
        for command in (("time", "orders", "--activity", "writing", "--start", "2026-01-05T10:00:00Z", "--end", "2026-01-05T11:00:00Z"),
                        ("decision", "--task-id", "orders", "--context", "c", "--decision", "d", "--rationale", "r"),
                        ("session-summary", "orders", "--summary", "s"), ("knowledge-record", "--file", str(claim)),
                        ("lead-review", "recover", "orders"), ("publish", "orders")):
            with self.subTest(command=command):
                self.assertNotIn("error", self.chat("beside", *command))
                self.assertEqual(self.owned("beside"), [])

    def test_a_chat_is_recorded_before_its_command_runs(self):
        self.approved()
        with patch("ase.__main__._task_command", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.chat("ended", "task", "check", "orders")
        step = ("--step", "S9", "--status", "open")
        self.assertIn("S9", self.chat("refused", "task", "step", "orders", *step)["error"])
        self.assertEqual((self.owned("ended"), self.owned("refused")), (["orders"], ["orders"]))
        self.assertEqual(self.chat("refused", "task", "step", "missing", *step), self.chat("", "task", "step", "missing", *step))

    def test_a_chat_that_works_on_a_subtask_answers_for_its_root_task(self):
        self.approved()
        path = self.base / "child.json"
        path.write_text(json.dumps({**contract("pictures"), "parent_task_id": "orders", "parent_stage_id": "draft"}), encoding="utf-8")
        self.assertEqual(self.chat("creator", "task", "create", "--file", str(path))["task_id"], "pictures")
        self.assertEqual(self.chat("later", "restore", "pictures")["task_id"], "pictures")
        self.assertEqual((self.owned("creator"), self.owned("later")), (["orders"], ["orders"]))

    def test_the_answer_of_a_command_is_not_lost_when_its_chat_cannot_be_recorded(self):
        path = self.base / "contract.json"
        path.write_text(json.dumps(contract()), encoding="utf-8")
        with patch("ase.journal.Journal.start_session", side_effect=sqlite3.OperationalError("database is locked")) as record:
            self.assertEqual(self.chat("one", "task", "create", "--file", str(path))["task_id"], "orders")
            self.assertEqual(self.chat("one", "restore", "orders")["task_id"], "orders")
        self.assertEqual(record.call_count, 2)
        self.assertEqual(self.chat("no id", "restore", "orders")["task_id"], "orders")

    def test_cli_records_and_reports_open_items(self):
        self.assertEqual(self.cli("task", "open-items")["status"], "READY")
        path = self.base / "contract.json"
        path.write_text(json.dumps(contract()), encoding="utf-8")
        task = self.cli("task", "create", "--file", str(path))
        proposal = self.base / "proposal.json"
        proposal.write_text(json.dumps({"summary": "s", "stage_ids": ["draft"], "steps": ["Implement"]}), encoding="utf-8")
        task = self.cli("task", "propose", "orders", "--file", str(proposal), "--expected-revision", str(task["revision"]))
        self.cli("task", "approve", "orders", "--proposal-hash", task["proposal_hash"], "--stage", "draft",
                 "--user-message-ref", "chat:approved")
        store = Store(self.repo, self.base / "state")
        prompts.capture(store, {"prompt": "Sort the invoices", "session_id": "one"})
        store.close()
        other = self.cli("task", "open-items", "--session", "one")
        self.assertEqual((other["status"], other["tasks"]), ("READY", []))
        self.assertIn("orders", other["others"])
        self.assertEqual(self.cli("task", "open-items", "orders", "--session", "one", code=2)["status"], "USAGE_ERROR")
        report = self.cli("task", "open-items", "--no-gate", code=2)
        self.assertEqual(report["status"], "NOT_READY")
        self.assertIn("plan step S1 open: Implement", "\n".join(report["summary"]))
        log = self.base / "excerpt.log"
        log.write_text("HTTP 500 after validation", encoding="utf-8")
        entry = self.cli("task", "evidence", "record", "orders", "--id", "flow", "--clause", "C2", "--result", "BLOCKED",
                         "--sha", REMOTE_SHA, "--log", str(log), "--observed", "HTTP 500 after validation")
        self.assertEqual(entry["result"], "BLOCKED")
        self.cli("task", "evidence", "head", "orders", "--repository", "orders-api", "--sha", REMOTE_SHA)
        self.cli("task", "step", "orders", "--step", "S1", "--status", "done", "--note", "Commit on the branch")
        summary = "\n".join(self.cli("task", "open-items", "orders", code=2)["summary"])
        self.assertIn("clause flow/C2: BLOCKED: HTTP 500 after validation", summary)
        self.assertIn("orders-api", summary)
        self.assertNotIn("plan step S1", summary)


class ResumeAndCancelTests(ObligationTestCase):
    def test_restore_shows_the_approved_plan_and_the_next_step_in_a_short_answer(self):
        from ase.continuity import Continuity
        task = self.approved()
        self.store.db.execute("INSERT INTO decisions(task_id,context,decision,rationale,created) VALUES(?,?,?,?,?)",
                              (task, "fees", "Fees are gross", "the owner chose it", "2026-01-05"))
        self.store.db.commit()
        brief = Continuity(self.store).brief(task)
        self.assertEqual(brief["state"], "READY")
        self.assertIn("ase task", brief["next_command"])
        self.assertEqual((brief["scope"], brief["acceptance"][0]), (["guide.txt"], "AC1: Guide exists"))
        self.assertEqual(brief["decisions"], ["Fees are gross (the owner chose it)"])
        self.assertEqual(brief["changed_since_checkpoint"], ["unknown: no Git root in this folder"])
        self.assertEqual(brief["plan"]["steps"][0], "Implement the flow")
        self.assertEqual([row["words"] for row in brief["owner_replies"]], ["Approved"])
        self.assertTrue(any("plan step S1 open" in item for item in brief["open_items"]), brief["open_items"])
        self.assertIn("this list leaves the gate out", brief["open_items_notes"][-1])
        listed = {"tasks": [{"items": []}], "summary": ["Task T1 (COMPLETED): no open items", "- note: nothing was verified here"]}
        with patch.object(obligations, "report", return_value=listed):
            done = Continuity(self.store).brief(task)
        self.assertEqual((done["open_items"], done["open_items_notes"]), ([], ["- note: nothing was verified here"]))
        self.assertEqual(brief["uncommitted"], ["unknown: no Git root in this folder"])
        self.assertLess(len(json.dumps(brief)), len(json.dumps(Continuity(self.store).restore(task), default=str)))

    def test_a_helper_that_objected_is_listed_before_the_others(self):
        from ase.delegations import DelegationRegistry
        task = self.approved()
        work = [{"id": name, "state": state, **({"result_summary": {"status": status, "summary": words}} if status else {})}
                for name, state, status, words in (
                    ("settled", "ACCEPTED", "COMPLETE", "x"), ("running", "RUNNING", None, None),
                    ("ready", "RESULT_READY", "COMPLETE", "Found two callers"),
                    ("objects", "RESULT_READY", "BLOCKED", "The planned change repeats existing code"))]
        with patch.object(DelegationRegistry, "relevant", return_value=work):
            lines = [obligations.describe(item) for item in self.items() if item["kind"] == "helper"]
        with patch.object(DelegationRegistry, "relevant", return_value=[{"id": "h" + str(n), "state": "RUNNING"} for n in range(20)]):
            many = [obligations.describe(item) for item in self.items() if item["kind"] == "helper"]
        self.assertEqual((len(many), many[-1]), (9, "helper others: 12 more, `ase delegation list " + task + "`"))
        self.assertEqual(lines, ["helper objects: RESULT_READY, answered BLOCKED: The planned change repeats existing code",
                                 "helper running: RUNNING", "helper ready: RESULT_READY, answered COMPLETE: Found two callers"])

    def test_a_cancelled_task_leaves_the_open_items_and_needs_the_owners_message(self):
        from ase.workflow import WorkflowController
        early = self.prompt("An older message")
        task = self.approved()
        cancel = lambda ref: WorkflowController(self.store).cancel(task, reason="Replaced by another plan", user_message_ref=ref)
        yes = self.tasks.snapshot(task)
        from ase.tasks import current_approval_decisions
        for ref in (early, current_approval_decisions(self.store.db, yes)[0]["user_message_ref"]):
            with self.assertRaisesRegex(ValueError, "predates the task or its approval"):
                cancel(ref)
        with self.assertRaisesRegex(ValueError, "needs the owner's prompt"):
            cancel("chat:whatever")
        WorkflowController(self.store).request_stop(task, reason="Pause first")
        with self.assertRaisesRegex(ValueError, "Unknown captured prompt"):
            cancel("prompt:0000000000000000")
        self.assertEqual(obligations.active_task_ids(self.store), [task])
        result = cancel(self.prompt("Drop it, we do not need this"))
        self.assertEqual(result["state"], "CANCELLED")
        self.assertIn('captured: "Drop it, we do not need this"', result["closure"]["summary"])
        self.assertEqual(obligations.active_task_ids(self.store), [])
        self.assertEqual(obligations.report(self.store)["status"], "READY")
        self.assertEqual(obligations.open_items(self.store, task)["items"], [])
        from ase.journal import Journal
        self.assertEqual(Journal(self.store).active_blockers(), [])
        with self.assertRaisesRegex(ValueError, "steps are closed"):
            obligations.step(self.store, task, "S1", "done", note="x")
        with self.assertRaisesRegex(ValueError, "already CANCELLED"):
            cancel(self.prompt("Again"))

    def test_a_plan_the_owner_rejects_can_be_dropped_before_any_approval(self):
        from ase.workflow import WorkflowController
        request = self.prompt("Write the order guide")
        cancel = lambda name, ref: WorkflowController(self.store).cancel(name, reason="Not this way", user_message_ref=ref)
        for name, propose in (("draft", False), ("proposed", True)):
            value = {**contract(name), "sources": [{"id": "REQUEST", "locator": request}]}
            task = self.tasks.create(value)
            if propose:
                self.tasks.propose(name, {"summary": "Order flow", "stage_ids": ["draft"]}, expected_revision=task["revision"])
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "predates the task"):
                    cancel(name, request)
                self.assertEqual(cancel(name, self.prompt("No, drop it"))["state"], "CANCELLED")

    def test_running_work_blocks_a_cancel_and_the_traces_of_a_crash_do_not(self):
        from ase.state import write_record
        from ase.workflow import WorkflowController
        task = self.approved()
        drop = self.prompt("Drop it")
        cancel = lambda: WorkflowController(self.store).cancel(task, reason="x", user_message_ref=drop)
        with WorkflowController(self.store)._ownership(task):
            with self.assertRaisesRegex(ValueError, "Another execution owns.*task stop"):
                cancel()
        write_record(self.store.db, "active_workflow", task, {"task_id": task, "session_id": "s"}, expected_revision=0)
        self.assertEqual(cancel()["state"], "CANCELLED")

    def test_a_crashed_run_of_a_dropped_subtask_leaves_nothing_on_the_parent(self):
        from ase.journal import Journal
        from ase.state import write_record
        from ase.store import now
        from ase.workflow import WorkflowController
        task = self.approved()
        kid = self.tasks.create({**contract("kid"), "request": "Order flow. " * 500, "parent_task_id": task, "parent_stage_id": "draft"})["task_id"]
        Journal(self.store).start_session(kid, "dead")
        write_record(self.store.db, "active_workflow", task, {"task_id": kid, "session_id": "dead"}, expected_revision=0)
        write_record(self.store.db, "active_call", task, {"task_id": kid, "started": now(), "timeout": 1}, expected_revision=0)
        WorkflowController(self.store).cancel(kid, reason="x", user_message_ref=self.prompt("Drop it"))
        self.assertIsNone(read_record(self.store.db, "active_workflow", task)["payload"])
        self.assertIsNone(read_record(self.store.db, "active_call", task)["payload"])
        self.assertEqual(Journal(self.store).session(kid, "dead")["payload"]["status"], "INTERRUPTED")
        from ase.continuity import Continuity
        self.assertIn("None: the task is dropped", Continuity(self.store).snapshot(kid)["payload"]["next_action"])

    def test_an_operation_with_an_unknown_effect_keeps_the_task_open(self):
        from ase.state import read_record, write_record
        from ase.workflow import WorkflowController
        task = self.approved()
        write_record(self.store.db, "operation", "op-1", {"action_id": "op-1", "task_id": task, "state": "UNKNOWN"}, expected_revision=0)
        cancel = lambda: WorkflowController(self.store).cancel(task, reason="x", user_message_ref=self.prompt("Drop it"))
        with self.assertRaisesRegex(ValueError, "Uncertain external operation: op-1"):
            cancel()
        write_record(self.store.db, "operation", "op-1", {"action_id": "op-1", "task_id": task, "state": "PREPARED"},
                     expected_revision=read_record(self.store.db, "operation", "op-1")["revision"])
        self.assertEqual(cancel()["state"], "CANCELLED")
        self.assertIn("Task is cancelled", GateService(self.store).gate(task)["blocked_reasons"])

    def subtask(self, name, parent="orders"):
        value = contract(name)
        return self.tasks.create({**value, "parent_task_id": parent, "parent_stage_id": "draft"})["task_id"]

    def test_a_dropped_subtask_frees_its_parent_and_a_dropped_parent_takes_its_subtasks_along(self):
        from ase.gates import GateService
        from ase.workflow import WorkflowController
        task = self.approved()
        first, second = self.subtask("first"), self.subtask("second")
        waits = lambda: [reason for reason in GateService(self.store).gate(task)["reasons"] if reason.startswith("child task")
                         or reason.startswith("Child obligation")]
        cancel = lambda name: WorkflowController(self.store).cancel(name, reason="x", user_message_ref=self.prompt("Drop " + name))
        self.assertTrue(any("first" in reason or "child" in reason.lower() for reason in waits()), GateService(self.store).gate(task)["reasons"])
        cancel(first)
        self.assertEqual([item["id"] for item in self.items() if item["kind"] == "child"], [second])
        self.assertEqual(len(waits()), 1)
        self.assertIn("second", waits()[0])
        from ase.continuity import Continuity
        self.assertEqual(Continuity(self.store).brief(second)["parent_task_id"], task)
        cancel(self.subtask("deeper", parent=second))
        self.assertEqual(obligations.dropped_subtasks(self.store, task),
                         ["Subtask dropped, not done: first", "Subtask dropped, not done: deeper"])
        result = cancel(task)
        self.assertEqual(result["dropped_subtasks"], [second])
        self.assertEqual(self.tasks.snapshot(second)["state"], "CANCELLED")
        self.assertEqual(self.tasks.snapshot(task)["state"], "CANCELLED")

    def test_a_subtask_is_dropped_only_by_an_owner_message_after_the_approval_of_its_parent(self):
        from ase.workflow import WorkflowController
        task = self.approved()
        kid = self.subtask("kid")
        current = self.tasks.snapshot(task)
        proposed = self.tasks.propose(task, {"summary": "Changed", "stage_ids": ["draft"]}, expected_revision=current["revision"])
        yes = self.prompt("Approved again")
        self.tasks.approve(task, proposal_hash=proposed["proposal_hash"], user_message_ref=yes, approved_stage_ids=["draft"])
        cancel = lambda ref: WorkflowController(self.store).cancel(kid, reason="x", user_message_ref=ref)
        for ref, message in (("chat:whatever", "needs the owner's prompt"), (yes, "predates the task or its approval")):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, message):
                cancel(ref)
        self.assertEqual(cancel(self.prompt("Drop the subtask"))["state"], "CANCELLED")

    def test_a_dropped_subtask_that_a_stage_requires_still_holds_the_parent(self):
        from ase.workflow import WorkflowController
        value = contract()
        value["stages"][0]["required_child_task_id"] = "kid"
        self.approved(value)
        kid = self.subtask("kid")
        WorkflowController(self.store).cancel(kid, reason="x", user_message_ref=self.prompt("Drop it"))
        problem = next(item["problem"] for item in self.items() if item["kind"] == "child")
        self.assertIn("CANCELLED, but a stage requires it: revise the contract", problem)

    def test_a_task_revised_from_the_old_format_can_be_dropped(self):
        from ase.workflow import WorkflowController
        task = self.approved()
        record = read_record(self.store.db, "task", task)
        payload = {key: value for key, value in record["payload"].items() if key != "created"}
        from ase.state import write_record
        write_record(self.store.db, "task", task, payload, expected_revision=record["revision"])
        dropped = WorkflowController(self.store).cancel(task, reason="x", user_message_ref=self.prompt("Drop it"))
        self.assertEqual(dropped["state"], "CANCELLED")

    def test_the_commands_answer_in_one_go(self):
        value = contract()
        value["unknowns"] = [{"id": "site", "statement": "Which site?", "blocking_stage_ids": ["draft"], "checked": "README.md"}]
        task = self.tasks.create(value)["task_id"]
        prefix = [sys.executable, "-B", "-m", "ase", "--repo", str(self.repo), "--home", str(self.base / "state")]
        def cli(*arguments):
            done = subprocess.run([*prefix, *arguments], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return json.loads(done.stdout)
        told = ["Open question site: Which site? Checked: README.md"]
        self.assertEqual(cli("task", "status", task)["tell_owner_in_plan"], told)
        self.assertEqual(cli("restore", task)["tell_owner_in_plan"], told)
        value["unknowns"][0].update(status="RESOLVED", resolution="The owner: the internal one")
        self.tasks.revise(task, value, expected_revision=1)
        proposed = self.tasks.propose(task, {"summary": "Order flow", "stage_ids": ["draft"]}, expected_revision=2)
        answer = cli("task", "approve", task, "--proposal-hash", proposed["proposal_hash"], "--stage", "draft",
                     "--user-message-ref", self.prompt("The internal one, go ahead"))
        self.assertEqual([row["words"] for row in answer["owner_replies"]], ["The internal one, go ahead"])
        self.assertEqual(cli("restore", task)["plan"]["summary"], "Order flow")
        self.assertEqual(cli("restore", task)["answers"], ["site: The owner: the internal one"])
        full = cli("restore", task, "--full")
        self.assertIn("delegations", full)
        self.assertEqual(full["plan"]["summary"], "Order flow")
        self.assertEqual(cli("task", "cancel", task, "--reason", "Not needed", "--user-message-ref", self.prompt("Drop it"))["state"],
                         "CANCELLED")
        again = subprocess.run([*prefix, "task", "resume", task], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertIn("stays closed; start a new task", again.stdout + again.stderr)


if __name__ == "__main__":
    unittest.main()
