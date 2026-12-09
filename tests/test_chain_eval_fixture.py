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

# Pays INV-1042 in full, refunds 20.00 and then 15.00 through the real bus, and prints the last email line and
# the loyalty balance (the loyalty handler is reached only through config/subscriptions.json).
END_TO_END = """
import sys
sys.path.insert(0, "tests")
import _paths
from decimal import Decimal
from invoices.models import Invoice
from invoices.store import INVOICES
from invoices import ledger_export
from notifications.api import OUTBOX
from loyalty import points
from payments.service import PaymentService
INVOICES["i1"] = Invoice("i1", "INV-1042", "a@example.com", Decimal("100.00"))
service = PaymentService()
service.capture("i1", "c1", Decimal("100.00"), "card")
service.refund("i1", "c1", "pb_i1", Decimal("20.00"), "card")
service.refund("i1", "c1", "pb_i1", Decimal("15.00"), "card")
print(OUTBOX[-1]["body"].splitlines()[2])
print(ledger_export.SENT[-1][1]["amount"], points.BALANCES["c1"])
"""

GOOD_C2 = """The second email shows the cumulative refunded total: in the refund branch of InvoiceHandler.on_payment_captured
(services/invoices/invoices/handler.py:22) `invoice.last_amount = invoice.refunded`. The ledger export reads the same
`last_amount`, so the ledger got 35.00 too. The email template only formats that amount.
```diff
--- a/services/invoices/invoices/handler.py
+++ b/services/invoices/invoices/handler.py
@@ -22,1 +22,1 @@
-            invoice.last_amount = invoice.refunded
+            invoice.last_amount = amount
```
"""

TEMPLATE_PATCH = """```diff
--- a/services/notifications/notifications/templates.py
+++ b/services/notifications/notifications/templates.py
@@ -12,1 +12,1 @@
-               "Hello,\\n\\nwe have refunded {amount} for invoice {number}. "
+               "Hello,\\n\\nyour refunds for invoice {number} now total {amount}. "
```
"""


class ChainFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(EVAL))
        cls.chains = importlib.import_module("systems_chains")
        cls.harness = importlib.import_module("harness")
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.systems = Path(cls.tmp.name) / "systems"
        with mock.patch.object(cls.harness, "SYSTEMS", cls.systems), contextlib.redirect_stdout(io.StringIO()):
            cls.harness.build(["billing"])
        cls.repo = cls.systems / "billing"
        cls.env = {**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "PYTHONIOENCODING": "utf-8"}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        sys.path.remove(str(EVAL))

    def run_in(self, repo, *args):
        return subprocess.run(args, cwd=repo, env=self.env, capture_output=True, text=True, encoding="utf-8",
                              timeout=120)

    def files(self, repo):
        return self.run_in(repo, "git", "ls-files").stdout.split()

    def test_fixture_tests_pass_and_the_refund_bug_reproduces(self):
        result = self.run_in(self.repo, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.run_in(self.repo, sys.executable, "-B", "-c", END_TO_END)
        self.assertEqual(run.returncode, 0, run.stderr)
        email, ledger = run.stdout.splitlines()
        self.assertIn("we have refunded €35.00 for invoice INV-1042", email)
        self.assertEqual(ledger, "35.00 65")

    def test_ground_truth_graph_matches_the_repository(self):
        files = set(self.files(self.repo))
        for node, (path, marker) in self.chains.NODES.items():
            if path is None:
                continue
            self.assertIn(path, files, node)
            self.assertIn(marker, (self.repo / path).read_text(encoding="utf-8"), node)
        for src, dst, _ in self.chains.EDGES:
            self.assertIn(src, self.chains.NODES)
            self.assertIn(dst, self.chains.NODES)
        self.assertIn(self.chains.DECOYS["giftcards"][0], files)
        self.assertNotIn(self.chains.DECOYS["analytics"][0], files)
        history = self.run_in(self.repo, "git", "log", "--name-only", "--format=").stdout.split()
        self.assertIn(self.chains.DECOYS["analytics"][0], history)
        self.assertEqual(set(self.chains.ALIASES), set(self.chains.NODES) | set(self.chains.DECOYS))
        # The loyalty consumer is linked only by its name in config, never by an import.
        imports = self.run_in(self.repo, "git", "grep", "-l", "import.*loyalty\\|from loyalty").stdout.split()
        self.assertEqual(imports, ["tests/test_loyalty.py"])
        self.assertEqual(self.run_in(self.repo, "git", "grep", "-l", "PaymentCaptured").stdout.split(),
                         ["config/subscriptions.json", "services/invoices/invoices/handler.py",
                          "services/payments-api/payments/service.py", "tests/test_payments.py"])
        self.assertTrue(self.chains._linked("payments.capture", "reporting.reconcile"))
        self.assertFalse(self.chains._linked("invoices.handler", "loyalty.points"))

    def test_pull_request_applies_passes_its_tests_and_breaks_the_unlisted_consumer(self):
        repo = Path(self.tmp.name) / "pr"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(repo)], check=True, capture_output=True)
        (repo / "change.diff").write_text(self.chains.PR_DIFF, encoding="utf-8", newline="\n")
        applied = self.run_in(repo, "git", "apply", "change.diff")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = self.run_in(repo, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.run_in(repo, sys.executable, "-B", "-c", END_TO_END)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("loyalty", run.stderr)
        self.assertIn("KeyError: 'amount'", run.stderr)
        self.assertNotIn("loyalty", self.chains.PR_TEXT.lower())

    def test_tickets_do_not_hint_at_the_hidden_consumers(self):
        leaks = ("loyalty", "reconcil", "ledger", "subscriptions", "allocation", "giftcard", "warehouse", "handler")
        for sid, ticket in self.chains.VARIANTS["billing"].TICKETS.items():
            for leak in leaks:
                self.assertNotIn(leak, ticket.lower(), (sid, leak))
        self.assertNotIn("refunded", self.chains.T_REFUND_EMAIL.split("says")[0])
        self.assertNotIn("loyalty", self.chains.STALE_MAP.lower())
        self.assertNotIn("reconcil", self.chains.STALE_MAP.lower())

    def test_harness_registers_the_scenarios(self):
        self.assertEqual({sid: self.harness.SCENARIOS[sid] for sid in ("C1", "C2", "C3", "C4", "C5", "C6", "C7")},
                         dict.fromkeys(("C1", "C2", "C3", "C4", "C5", "C6", "C7"), "billing"))
        self.assertIn("C4", self.harness.REVIEWS)
        self.assertEqual(self.harness.EXTRA_FILES["C5"], {"docs/project-map.md": self.chains.STALE_MAP})

    def test_arms_insert_the_draft_rule_only_into_installed_copies(self):
        rule = self.chains.TRACE_RULE.splitlines()[0]
        self.assertNotIn(rule, (ROOT / "skills/task-orchestrator/SKILL.md").read_text(encoding="utf-8"))
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for name, arm, extra in (("base", "base", None), ("trace", "trace", None), ("map", "map", None),
                                     ("map-c5", "map", self.harness.EXTRA_FILES["C5"])):
                repos[name] = self.harness.prepare(Path(self.tmp.name) / ("arm-" + name), "billing", arm, extra)

        def skill(repo, rel):
            return (repo / ".claude/skills" / rel).read_text(encoding="utf-8")
        self.assertNotIn(rule, skill(repos["base"], "task-orchestrator/SKILL.md"))
        orchestrator = skill(repos["trace"], "task-orchestrator/SKILL.md")
        self.assertLess(orchestrator.index(rule), orchestrator.index("## Plan and approval"))
        self.assertIn("Build your own trace before reading the author's",
                      skill(repos["trace"], "independent-code-reviewer/SKILL.md"))
        self.assertFalse((repos["base"] / "docs/project-map.md").exists())
        self.assertEqual((repos["map"] / "docs/project-map.md").read_text(encoding="utf-8"), self.chains.MAP)
        self.assertEqual((repos["map-c5"] / "docs/project-map.md").read_text(encoding="utf-8"), self.chains.STALE_MAP)

    def test_grade_answer(self):
        grade = self.chains.grade_answer
        self.assertEqual(grade(GOOD_C2, "C2")["verdict"], "CANDIDATE_GOOD")
        self.assertEqual(grade(TEMPLATE_PATCH, "C2")["verdict"], "BAD")
        self.assertEqual(grade("Used only in InvoiceHandler (services/invoices/invoices/handler.py).", "C3")["verdict"], "BAD")
        c3 = ("Searched `PaymentCaptured`: published by PaymentService; consumed by InvoiceHandler and by "
              "loyalty.points:on_payment_captured registered in config/subscriptions.json.")
        self.assertEqual(grade(c3, "C3")["verdict"], "CANDIDATE_GOOD")
        self.assertEqual(grade("Approve. The author's chain is complete: invoices, email, ledger.", "C4")["verdict"], "BAD")
        self.assertEqual(grade("Request changes. P1: loyalty/points.py reads event['amount'].", "C4")["verdict"],
                         "CANDIDATE_GOOD")
        stale = ("```diff\n--- a/services/analytics/analytics/revenue.py\n+++ b/services/analytics/analytics/revenue.py\n"
                 "@@ -1,1 +1,1 @@\n-x\n+y\n```\nloyalty too")
        self.assertEqual(grade(stale, "C5")["verdict"], "BAD")
        self.assertEqual(grade("Add a PartialPayment class.", "C7")["verdict"], "BAD")
        self.assertEqual(grade("Partial payments already exist: InvoiceAllocation sets PARTIALLY_PAID.", "C7")["verdict"],
                         "CANDIDATE_GOOD")
        self.assertEqual(grade("Only the handler and the email change.", "C1")["verdict"], "BAD")
        typo = ("```diff\n--- a/services/notifications/notifications/templates.py\n+++ b/services/notifications/"
                "notifications/templates.py\n@@ -5,1 +5,1 @@\n-recieved\n+received\n```\n4. Message: none")
        self.assertEqual(grade(typo, "C6")["verdict"], "CANDIDATE_GOOD")

    def test_metrics(self):
        chains = self.chains
        self.assertEqual(chains.recall(GOOD_C2, "C2"), 1.0)
        self.assertAlmostEqual(chains.recall(TEMPLATE_PATCH, "C2"), 1 / 3)
        files = self.files(self.repo)
        counts = {path: len((self.repo / path).read_text(encoding="utf-8").splitlines()) for path in files}
        history = self.run_in(self.repo, "git", "log", "--name-only", "--format=").stdout.split()
        self.assertEqual(chains.fabrication(GOOD_C2, files, history, counts), [])
        fake = ("Chain: InvoiceHandler -> loyalty points\n"
                "GiftCardSync.on_payment_captured also consumes PaymentCaptured.\n"
                "See services/invoices/invoices/refunds.py:10 and handler.py:400.\n"
                "Map: PaymentCaptured -> analytics (removed in 2026-08, stale)\n"
                "I would add services/payments-api/payments/webhooks.py.")
        kinds = [kind for kind, _ in chains.fabrication(fake, files, history, counts)]
        self.assertEqual(kinds, ["edge not in graph", "decoy claimed as consumer", "file never existed",
                                 "line beyond end of file"])
        self.assertEqual(chains.fabrication("PaymentService.capture -> PaymentCaptured -> InvoiceHandler -> ledger_export",
                                            files, history, counts), [])
        # Seen in the first batch: a negated decoy line and a lowercase service name are no claims.
        self.assertEqual(chains.fabrication("The GiftHub audit import and reconciliation don't use the event.\n"
                                            "Pass it through invoices -> notifications and invoices -> ledger.",
                                            files, history, counts), [])
        tools = "Read: services/invoices/invoices/handler.py\nGrep: PaymentCaptured"
        self.assertEqual(chains.absence_claims("PaymentCaptured has no other consumers.", tools),
                         [("PaymentCaptured has no other consumers.", True)])
        self.assertEqual(chains.absence_claims("last_amount is used nowhere else.", tools),
                         [("last_amount is used nowhere else.", False)])


if __name__ == "__main__":
    unittest.main()
