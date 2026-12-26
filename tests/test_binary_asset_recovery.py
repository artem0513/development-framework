"""Binary assets in a software change set and recovery from a blocked implementer attempt.

Git, baselines, packets, the Runner, captured receipts and the gate run for real. The
provider is the protocol fixture: the gate sees its judgments as independent only through
the explicit test seam below, so these tests prove coverage, capture and recovery protocol,
never semantic review quality.
"""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ase.adapters import get_adapter
from ase.discovery import discover_capabilities, record_discovery
from ase.gates import GateService
from ase.runner import Runner, verify_capture, verify_receipt
from ase.state import read_record, transaction, write_record
from ase.store import Store
from ase.tasks import TaskService, record_baseline
from ase.workflow import AC_SCHEMA, REVIEW_SCHEMA, WorkflowController
from binary_format_samples import png
from test_runner import FIXTURE

TASK = "report-assets"
EXPECTED = "The report module renders the title and embeds the bundled logo image."
# A small invented, well-formed image.
LOGO = png(2, 2)
REPORT_AFTER = "TITLE = 'Quarterly summary'\nLOGO = 'assets/logo.png'\n"

PROVIDER = """
request = json.loads(input_text.split('REQUEST_JSON:\\n',1)[1])
role = request['role']
if role == 'implementation':
 files = {f['path']: f for f in request['source_packet']['files']}
 before = files.get('src/report.py', {}).get('sha256', '')
 counter = pathlib.Path('candidates')
 counter.write_text(str(int(counter.read_text()) + 1 if counter.exists() else 1))
 payload = {'edits':[{'path':'src/report.py','operation':'write','before_sha256':before,'content':REPORT_AFTER}],
  'summary':'Point the report module at the bundled logo'}
elif role == 'ac':
 payload = {'criteria':[{'id':'AC1','expected':EXPECTED,'status':'PASS','evidence':['Protocol fixture'],
  'method':'Deterministic boundary fixture','limitations':['No semantic AC'],'missing_coverage':[]}]}
else:
 payload = {'findings':[],'summary':'Protocol-only boundary fixture, not semantic review'}
""".replace("REPORT_AFTER", repr(REPORT_AFTER)).replace("EXPECTED", repr(EXPECTED))


def run_git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return done.stdout.strip()


def blocked_attempts(store, stage_key):
    """Every stored blocked attempt of a stage, one record per execution."""
    rows = store.db.execute("SELECT key FROM runtime_records WHERE kind='blocked_implementation' AND substr(key,1,?)=? "
                            "ORDER BY key", (len(stage_key) + 1, stage_key + ":")).fetchall()
    return [read_record(store.db, "blocked_implementation", row[0])["payload"] for row in rows]


@unittest.skipUnless(shutil.which("git"), "git required")
class BinaryAssetRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-binary-asset-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "work"
        (self.repo / "src").mkdir(parents=True)
        run_git(self.repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Binary Asset Fixture"), ("user.email", "fixture@example.invalid"),
                           ("core.autocrlf", "false")):
            run_git(self.repo, "config", key, value)
        (self.repo / ".gitignore").write_text(".devframework/\n", encoding="utf-8")
        (self.repo / "src/report.py").write_text("TITLE = 'Quarterly summary'\n", encoding="utf-8", newline="\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "Initial")
        self.store = Store(self.repo, self.base / "state")
        self.addCleanup(self.store.close)
        self.tasks = TaskService(self.store)
        scope = {"resources": ["src"], "effects": ["file_write", "command"]}
        # A rendering test that exercises the binary asset.
        check = ("import unittest\nfrom pathlib import Path\nclass Render(unittest.TestCase):\n"
                 " def test_logo_is_a_png(self):\n"
                 "  self.assertTrue(Path('src/assets/logo.png').read_bytes().startswith(bytes([137,80,78,71])))\n"
                 "unittest.main()")
        contract = {"id": TASK, "schema_version": 2, "profile": "software", "risk": "LOW",
                    "request": "Add a report renderer that embeds the bundled logo image.", "scope": scope,
                    "acceptance": [{"id": "AC1", "expected": EXPECTED, "evidence_ids": ["render"]}],
                    "evidence": [{"id": "render", "kind": "test", "parser": "unittest", "argv": [sys.executable, "-c", check]}],
                    "stages": [{"id": "change", "scope": scope, "acceptance_ids": ["AC1"], "depends_on": []}],
                    "unknowns": []}
        task = self.tasks.create(contract)
        task = self.tasks.propose(TASK, {"summary": "Add the renderer", "stage_ids": ["change"]},
                                  expected_revision=task["revision"])
        task = self.tasks.approve(TASK, proposal_hash=task["proposal_hash"], user_message_ref="test:owner-approved",
                                  approved_stage_ids=["change"])
        record_baseline(self.store, TASK, task["contract"])
        # The lead adds the binary asset natively; it is part of the change set.
        (self.repo / "src/assets").mkdir()
        (self.repo / "src/assets/logo.png").write_bytes(LOGO)
        record_discovery(self.store, TASK, discover_capabilities(self.store.project, scope={"resources": ["src"]},
                                                                 backend_config={}), expected_revision=0)
        trusted = self.base / "provider"
        trusted.mkdir()
        self.provider = trusted / "provider.py"
        self.provider.write_text(FIXTURE.replace("payload = {'verdict':'PASS'}", PROVIDER), encoding="utf-8")
        self.runner = Runner({"executable": sys.executable, "executable_args": [str(self.provider), "success", "codex"],
                              "trusted_cwd": str(trusted), "protocol_only": True}, self.store.root / ("tasks/" + TASK + "/sessions"))
        self.controller = WorkflowController(self.store, runner=self.runner)

    def candidates(self):
        counter = self.provider.parent / "candidates"
        return int(counter.read_text()) if counter.exists() else 0

    def blocked_attempt(self):
        attempts = blocked_attempts(self.store, TASK + ":change")
        self.assertEqual(len(attempts), 1, attempts)
        return attempts[0]

    def cycle(self):
        return read_record(self.store.db, "cycle", TASK + ":change")["payload"] or {}

    def declare_logo(self, **fields):
        discovery = discover_capabilities(self.store.project, scope={"resources": ["src"]}, backend_config={})
        discovery["binary_assets"] = [{"path": "src/assets/logo.png", "sha256": hashlib.sha256(LOGO).hexdigest(),
                                       "reason": "Bundled report logo; native image bytes are not reviewable as text", **fields}]
        revision = self.store.db.execute("SELECT MAX(revision) FROM task_discoveries WHERE task_id=?", (TASK,)).fetchone()[0]
        return record_discovery(self.store, TASK, discovery, expected_revision=revision)

    def run_stage(self, *, resume):
        def no_semantic_acceptance(*args, **kwargs):
            return {"status": "BLOCKED", "blocked_reasons": ["Protocol fixture provides no independent semantic acceptance"],
                    "rejected_reasons": []}
        with patch.object(self.controller, "verify", side_effect=no_semantic_acceptance):
            return self.controller.run(TASK, resume=resume)

    def test_undeclared_binary_asset_is_a_named_gap_and_a_declared_one_is_disclosed(self):
        missing = self.controller._packet(TASK, "change", role="implementation")["coverage"]["missing"]
        self.assertTrue(any(gap.startswith("src/assets/logo.png:") and "binary_assets" in gap for gap in missing), missing)
        self.declare_logo(check_ids=["render"])
        packet = self.controller._packet(TASK, "change", role="implementation")
        self.assertEqual(packet["coverage"]["missing"], [])
        self.assertIn("src/assets/logo.png", packet["coverage"]["omitted"])
        files = {item["path"]: item for item in packet["files"]}
        self.assertNotIn("src/assets/logo.png", files)
        rows = json.loads(files["_ase_context/omitted_sources.json"]["content"])
        row = next(item for item in rows if item["path"] == "src/assets/logo.png")
        self.assertEqual((row["body_status"], row["sha256"], row["check_ids"]),
                         ("DECLARED_BINARY_ASSET", hashlib.sha256(LOGO).hexdigest(), ["render"]))
        self.assertIn("not reviewable as text", row["reason"])

    def test_changed_binary_bytes_make_the_declaration_stale(self):
        self.declare_logo()
        (self.repo / "src/assets/logo.png").write_bytes(LOGO + b"\xff")
        missing = self.controller._packet(TASK, "change", role="implementation")["coverage"]["missing"]
        self.assertTrue(any("src/assets/logo.png" in gap and "stale" in gap for gap in missing), missing)

    def test_a_declaration_stored_under_an_older_rule_is_checked_again_in_every_packet(self):
        from binary_format_samples import zip_with_main
        packed = LOGO + zip_with_main()
        (self.repo / "src/assets/packed.png").write_bytes(packed)
        discovery = discover_capabilities(self.store.project, scope={"resources": ["src"]}, backend_config={})
        discovery["binary_assets"] = [{"path": "src/assets/packed.png", "sha256": hashlib.sha256(packed).hexdigest(),
                                       "reason": "Recorded before structural checks existed"}]
        # An older runtime accepted any image signature, so the declaration was stored.
        with patch("ase.source_coverage.check_binary_asset"):
            record_discovery(self.store, TASK, discovery, expected_revision=1)
        missing = self.controller._packet(TASK, "change", role="implementation")["coverage"]["missing"]
        self.assertTrue(any(gap.startswith("src/assets/packed.png: declared binary asset no longer qualifies")
                            for gap in missing), missing)

    def test_declaration_rejects_text_stale_unknown_check_and_artifact_paths(self):
        with self.assertRaisesRegex(ValueError, "stale"):
            self.declare_logo(sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "check_ids"):
            self.declare_logo(check_ids=["no-such-check"])
        discovery = discover_capabilities(self.store.project, scope={"resources": ["src"]}, backend_config={})
        text = (self.repo / "src/report.py").read_bytes()
        discovery["binary_assets"] = [{"path": "src/report.py", "sha256": hashlib.sha256(text).hexdigest(), "reason": "Not binary"}]
        with self.assertRaisesRegex(ValueError, "Readable UTF-8 source"):
            record_discovery(self.store, TASK, discovery, expected_revision=1)
        discovery["binary_assets"] = [{"path": "elsewhere/logo.png", "sha256": hashlib.sha256(LOGO).hexdigest(), "reason": "Unscoped"}]
        with self.assertRaisesRegex(ValueError, "scoped resource"):
            record_discovery(self.store, TASK, discovery, expected_revision=1)

    def test_non_utf8_source_text_cannot_be_declared_a_binary_asset(self):
        scripts = {"src/legacy.py": "# -*- coding: latin-1 -*-\nNAME = 'café'\n".encode("latin-1"),
                   "src/setup.ps1": "﻿Write-Output 'ready'\n".encode("utf-16-le"),
                   "src/data.bin": b"\x00\xff\x10opaque"}
        scripts = {path: (data, "image or font") for path, data in scripts.items()}
        polyglot = b"GIF89a=1\n# -*- coding: latin-1 -*-\nimport os\n# \xff\n"
        # A runnable script that starts with an image signature, under either extension,
        # and a valid image followed by a zip archive's end record.
        scripts.update({"src/plugin.py": (polyglot, "image or font"), "src/plugin.gif": (polyglot, "well-formed"),
                        "src/assets/packed.png": (LOGO + b"PK\x05\x06" + b"\x00" * 18, "well-formed")})
        for path, (data, message) in scripts.items():
            (self.repo / path).write_bytes(data)
            discovery = discover_capabilities(self.store.project, scope={"resources": ["src"]}, backend_config={})
            discovery["binary_assets"] = [{"path": path, "sha256": hashlib.sha256(data).hexdigest(), "reason": "Claimed binary"}]
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, message):
                record_discovery(self.store, TASK, discovery, expected_revision=1)

    def test_legacy_blocked_latest_candidate_is_reported_as_a_blocked_attempt(self):
        from ase.action_evidence import _proposal
        from ase.gates import source_snapshot
        self.run_stage(resume=False)
        blocked = self.blocked_attempt()
        with transaction(self.store.db) as db:
            write_record(db, "stage_implementation", TASK + ":change", blocked,
                         expected_revision=read_record(db, "stage_implementation", TASK + ":change")["revision"])
        task = self.tasks.snapshot(TASK)
        stage = task["contract"]["stages"][0]
        proposal = _proposal(self.store, task, self.tasks.execution_plan(TASK), stage,
                             source_snapshot(self.store, task["contract"], task_id=TASK))
        self.assertEqual((proposal["status"], proposal["execution_id"], proposal["blocker"]),
                         ("BLOCKED_ATTEMPT", blocked["execution_id"], "SOURCE_COVERAGE_MISSING"))
        other = {**stage, "id": "other"}
        self.assertEqual(_proposal(self.store, task, self.tasks.execution_plan(TASK), other,
                                   source_snapshot(self.store, task["contract"], task_id=TASK))["status"], "NOT_CAPTURED")

    def test_the_answer_names_why_the_implementer_session_failed(self):
        with patch("ase.runner.session_failure", return_value="PROCESS_FAILED: limit reached") as named:
            self.assertEqual(self.run_stage(resume=False)["blocked_reasons"][0], "PROCESS_FAILED: limit reached")
        self.assertEqual(named.call_args.args[0]["execution_id"], self.blocked_attempt()["execution_id"])

    def test_words_that_look_like_a_credential_or_broken_text_do_not_stop_the_run(self):
        for words in ("401 invalid token: Bearer " + "eyJhbGciOiJIUzI1NiJ9.abc", "E\0r\0r\0o\0r", 'Unexpected token: "<html" in it', "\ud83d"):
            with self.subTest(words=words), patch("ase.runner._said", return_value=words):
                answer = self.run_stage(resume=True)
                self.assertEqual(answer["status"], "BLOCKED")
                self.assertTrue(answer["blocked_reasons"][0].startswith("SOURCE_COVERAGE_MISSING"), answer["blocked_reasons"])
                self.assertIsNone(read_record(self.store.db, "active_workflow", TASK)["payload"])

    def test_blocked_attempt_is_settled_and_resume_reaches_a_complete_candidate_and_gate(self):
        first = self.run_stage(resume=False)
        self.assertEqual(first["status"], "BLOCKED")
        self.assertIn("SOURCE_COVERAGE_MISSING", first["blocked_reasons"])
        self.assertTrue(any("src/assets/logo.png" in reason for reason in first["blocked_reasons"]), first)
        blocked = self.blocked_attempt()
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertTrue(verify_capture(blocked, require_current_policy=False)["capture_only"])
        # A blocked attempt never replaces the latest candidate that proposals and lead review read.
        self.assertIsNone(read_record(self.store.db, "implementation", TASK)["payload"])
        self.assertIsNone(read_record(self.store.db, "stage_implementation", TASK + ":change")["payload"])
        self.assertEqual(self.cycle()["phase"], "CANDIDATE_BLOCKED")
        self.assertEqual((self.repo / "src/report.py").read_text(), "TITLE = 'Quarterly summary'\n")
        self.assertIn("binary_assets", first["next_action"])

        self.declare_logo(check_ids=["render"])
        resumed = self.run_stage(resume=True)
        self.assertEqual(resumed["blocked_reasons"][0], "Protocol fixture provides no independent semantic acceptance", resumed)
        receipt = read_record(self.store.db, "implementation", TASK)["payload"]
        self.assertEqual(verify_receipt(receipt, require_current_policy=False)["result"]["status"], "COMPLETE")
        self.assertEqual((self.repo / "src/report.py").read_text(), REPORT_AFTER)
        self.assertEqual(self.candidates(), 1, "the attempt with a known gap starts no session")
        self.assert_gate_approved_at_protocol_boundary()

    def test_resume_reconciles_a_task_stuck_on_a_blocked_capture(self):
        self.run_stage(resume=False)
        blocked = self.blocked_attempt()
        # Earlier runtimes left this exact state: the blocked receipt saved as the latest
        # candidate and the reservation marked CAPTURE_BLOCKED on resume.
        with transaction(self.store.db) as db:
            for kind, key in (("implementation", TASK), ("stage_implementation", TASK + ":change")):
                write_record(db, kind, key, blocked, expected_revision=read_record(db, kind, key)["revision"])
            record = read_record(db, "cycle", TASK + ":change")
            stuck = {key: value for key, value in record["payload"].items()
                     if key not in {"candidate_blocker", "candidate_proposal_sequence"}}
            stuck.update(phase="CAPTURE_BLOCKED",
                         capture_recovery_blocker="Saved candidate capture requires reconciliation: No completed v2 subprocess receipt")
            write_record(db, "cycle", TASK + ":change", stuck, expected_revision=record["revision"])
        refused = self.run_stage(resume=False)
        self.assertEqual(refused["status"], "BLOCKED")
        self.declare_logo()
        resumed = self.run_stage(resume=True)
        self.assertFalse(any("reconciliation" in reason or "proposal unavailable" in reason
                             for reason in resumed["blocked_reasons"]), resumed)
        receipt = read_record(self.store.db, "implementation", TASK)["payload"]
        self.assertEqual(receipt["status"], "COMPLETE")
        self.assertEqual((self.repo / "src/report.py").read_text(), REPORT_AFTER)
        self.assert_gate_approved_at_protocol_boundary()

    def test_a_run_killed_before_its_session_answered_continues_with_a_fresh_candidate(self):
        self.declare_logo(check_ids=["render"])
        for left in ([], ["request.json", "schema.json", "stdin.bin"]):
            def killed(*args, **kwargs):
                folder = self.runner.artifact_root / kwargs["execution_id"]
                folder.mkdir(parents=True)
                for name in left:
                    (folder / name).write_bytes(b"{}")
                raise SystemExit
            with self.subTest(left=left), patch.object(self.runner, "run", side_effect=killed), self.assertRaises(SystemExit):
                self.run_stage(resume=bool(left))
        self.assertEqual(self.cycle()["phase"], "IMPLEMENTING")
        resumed = self.run_stage(resume=True)
        self.assertEqual(resumed["blocked_reasons"][0], "Protocol fixture provides no independent semantic acceptance", resumed)
        self.assertEqual(self.candidates(), 1)
        self.assertEqual((self.repo / "src/report.py").read_text(), REPORT_AFTER)
        self.assert_gate_approved_at_protocol_boundary()

    def test_an_unverifiable_capture_still_requires_reconciliation(self):
        self.run_stage(resume=False)
        blocked = self.blocked_attempt()
        (Path(blocked["artifact_root"]) / "result.json").write_bytes(b"{}")
        with transaction(self.store.db) as db:
            record = read_record(db, "cycle", TASK + ":change")
            write_record(db, "cycle", TASK + ":change", {**record["payload"], "phase": "IMPLEMENTING"},
                         expected_revision=record["revision"])
        resumed = self.run_stage(resume=True)
        self.assertTrue(resumed["blocked_reasons"][0].startswith("Saved candidate capture requires reconciliation"), resumed)
        self.assertEqual(self.cycle()["phase"], "CAPTURE_BLOCKED")
        self.assertEqual(self.candidates(), 0)

    def test_resume_from_implementing_settles_a_valid_blocked_capture_and_records_it(self):
        self.run_stage(resume=False)
        blocked = self.blocked_attempt()
        # A crash right after the capture: neither the blocked record nor the settlement was saved.
        with transaction(self.store.db) as db:
            db.execute("DELETE FROM runtime_records WHERE kind='blocked_implementation'")
            record = read_record(db, "cycle", TASK + ":change")
            interrupted = {key: value for key, value in record["payload"].items()
                           if key not in {"candidate_blocker", "candidate_proposal_sequence"}}
            write_record(db, "cycle", TASK + ":change", {**interrupted, "phase": "IMPLEMENTING"},
                         expected_revision=record["revision"])
        self.declare_logo()
        resumed = self.run_stage(resume=True)
        self.assertFalse(any("reconciliation" in reason for reason in resumed["blocked_reasons"]), resumed)
        recorded = self.blocked_attempt()
        self.assertEqual(recorded["execution_id"], blocked["execution_id"])
        self.assertEqual(read_record(self.store.db, "implementation", TASK)["payload"]["status"], "COMPLETE")
        self.assertEqual(self.candidates(), 1)

    def test_a_corrupted_implementation_receipt_row_fails_closed(self):
        from ase.candidate_capture import implementation_receipts
        self.run_stage(resume=False)
        with transaction(self.store.db) as db:
            db.execute("UPDATE runtime_records SET payload='[1]' WHERE kind='blocked_implementation'")
        with self.assertRaisesRegex(ValueError, "malformed"):
            implementation_receipts(self.store.db, TASK)
        # The review service fails before it starts (and pays for) any session, the blind pass included.
        for blind_pass in (False, True):
            with self.subTest(blind_pass=blind_pass), \
                    patch("ase.review.blind.enabled", return_value=blind_pass), \
                    patch.object(self.runner, "run", side_effect=AssertionError("a session started")), \
                    self.assertRaisesRegex(ValueError, "malformed"):
                self.controller.verify(TASK, stage_id="change")
        self.assertIsNone(self.store.db.execute(
            "SELECT 1 FROM runtime_records WHERE kind='verification_blind'").fetchone())

    def test_an_optional_declared_asset_that_fails_is_omitted_not_granted(self):
        # An optional input is never read, so a stale declaration neither blocks nor counts as reviewed.
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor/badge.png").write_bytes(LOGO)
        discovery = discover_capabilities(self.store.project, scope={"resources": ["src"]}, backend_config={})
        discovery["dependencies"] = [{"path": "vendor/badge.png", "reason": "Optional badge", "required": False}]
        discovery["binary_assets"] = [{"path": path, "sha256": hashlib.sha256(LOGO).hexdigest(), "reason": "Bundled image"}
                                      for path in ("src/assets/logo.png", "vendor/badge.png")]
        record_discovery(self.store, TASK, discovery, expected_revision=1)
        (self.repo / "vendor/badge.png").write_bytes(LOGO + b"\xff")
        packet = self.controller._packet(TASK, "change", role="implementation")
        self.assertEqual(packet["coverage"]["missing"], [])
        files = {item["path"]: item for item in packet["files"]}
        rows = {item["path"]: item for item in json.loads(files["_ase_context/omitted_sources.json"]["content"])}
        self.assertEqual(rows["vendor/badge.png"]["body_status"], "OMITTED_OPTIONAL_INPUT")
        self.assertEqual(rows["src/assets/logo.png"]["body_status"], "DECLARED_BINARY_ASSET")

    def test_independent_roles_may_not_reuse_a_blocked_attempt_session(self):
        from ase.candidate_capture import implementation_receipts
        self.declare_logo()
        self.runner.config["executable_args"][1] = "schema"
        self.run_stage(resume=False)
        blocked = self.blocked_attempt()
        self.assertIn(blocked["execution_id"], [item["execution_id"] for item in implementation_receipts(self.store.db, TASK)])
        self.runner.config["executable_args"][1] = "success"
        self.run_stage(resume=True)
        verdict = self.gate_at_protocol_boundary(review_session=blocked["session_id"])
        self.assertIn("Independent roles reused the same provider session", verdict["rejected_reasons"], verdict)

    def test_every_blocked_attempt_of_a_stage_stays_in_the_independence_set(self):
        from ase.candidate_capture import implementation_receipts
        self.run_stage(resume=False)
        # Still undeclared: the fresh attempt after resume blocks again and must not replace the first.
        self.run_stage(resume=True)
        attempts = blocked_attempts(self.store, TASK + ":change")
        self.assertEqual(len({attempt["execution_id"] for attempt in attempts}), 2, attempts)
        known = [item["execution_id"] for item in implementation_receipts(self.store.db, TASK)]
        for attempt in attempts:
            self.assertIn(attempt["execution_id"], known)

    def assert_gate_approved_at_protocol_boundary(self):
        verdict = self.gate_at_protocol_boundary()
        self.assertEqual(verdict["status"], "APPROVED", verdict)

    def gate_at_protocol_boundary(self, review_session=None):
        self.controller.check(TASK, "change")
        for role, schema in (("ac", AC_SCHEMA), ("review", REVIEW_SCHEMA)):
            request = self.controller._request(TASK, role, schema, {"stage_id": "change"})
            self.assertEqual(request["source_packet"]["coverage"]["missing"], [])
            receipt = self.runner.run(get_adapter("codex"), request, timeout=30)["receipt"]
            self.assertEqual(receipt["status"], "COMPLETE")
            self.controller._save("verification", TASK + ":" + role, receipt)

        def protocol_only_semantic_kind_seam(receipt, **kwargs):
            verified = verify_receipt(receipt, **kwargs)
            self.assertEqual(verified["evidence_kind"], "protocol_only")
            if review_session is not None and receipt.get("role") == "review":
                verified = {**verified, "result": {**verified["result"], "session_id": review_session}}
            return {**verified, "evidence_kind": "independent_cli"}
        with patch("ase.gates.verify_receipt", side_effect=protocol_only_semantic_kind_seam):
            return GateService(self.store).gate(TASK, "change")


if __name__ == "__main__":
    unittest.main()
