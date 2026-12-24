import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from ase import obligations, prompts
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

    def prompt(self, words):
        time.sleep(0.002)
        return prompts.capture(self.store, {"prompt": words, "session_id": "owner"})["id"]

    def approved(self, value=None, steps=("Implement the flow", "Post the operations write-up after the owner's OK")):
        task = self.tasks.create(value or contract())
        task = self.tasks.propose(task["task_id"], {"summary": "Order flow", "stage_ids": ["draft"], "steps": list(steps)},
                                  expected_revision=task["revision"])
        self.tasks.approve(task["task_id"], proposal_hash=task["proposal_hash"], user_message_ref=self.prompt("Approved"),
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


if __name__ == "__main__":
    unittest.main()
