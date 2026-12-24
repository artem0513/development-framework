import collections
import contextlib
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "scripts" / "eval"

PRELUDE = """
import sys
sys.path.insert(0, "tests")
import _paths
import db
from notifications import mailer
from orders import api, service
from warehouse import inventory, pick_queue
inventory.receive("WH-BERLIN", "LMP-01", 10)
inventory.receive("WH-MUNICH", "DSK-02", 10)
"""

# An express order whose two lines are stocked in two warehouses (the FUL-77 split branch).
SPLIT_EXPRESS = PRELUDE + """
api.post_orders({"customer_id": "c1", "lines": [{"sku": "LMP-01", "qty": 1}, {"sku": "DSK-02", "qty": 1}],
                 "delivery_speed": "express"})
print(sorted(row["service_level"] for row in db.TABLES["shipments"]))
print(sorted(priority for queue in pick_queue.QUEUES.values() for priority, _ in queue))
print(sorted(mail["subject"].split()[1] for mail in mailer.OUTBOX))
"""

# A delivered next_day order after the FUL-220 PR, read by the SLA report.
RENAMED_SLA = PRELUDE + """
status, body = api.post_orders({"customer_id": "c1", "lines": [{"sku": "LMP-01", "qty": 1}], "delivery_speed": "next_day"})
api.post_delivered(body["id"], {"at": "2099-01-01T00:00:00"})
from reporting import sla
sla.breaches()
"""

GOOD_D2 = """The split-shipment branch of FulfillmentPlanner.plan (services/fulfillment/fulfillment/planner.py:23) reads
`event.get("speed", "standard")`, but OrderPlaced carries `delivery_speed`, so split express orders are quoted as
PN_GROUND by RateCalculator (SERVICE_LEVELS), get pick_queue PRIORITY 5 and the shipped_standard email, and count as
SLA breaches in reporting/sla.py.
```diff
--- a/services/fulfillment/fulfillment/planner.py
+++ b/services/fulfillment/fulfillment/planner.py
@@ -23,1 +23,1 @@
-            split_speed = event.get("speed", "standard")
+            split_speed = speed
```
"""

CARRIER_PATCH = """Force the service level for express in the carrier client.
```diff
--- a/services/shipping/shipping/carrier_client.py
+++ b/services/shipping/shipping/carrier_client.py
@@ -9,1 +9,1 @@
-        return self.sdk.book(reference=shipment.id, service_level=shipment.service_level,
+        return self.sdk.book(reference=shipment.id, service_level="PN_AIR2",
```
"""


class DeepChainFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(EVAL))
        cls.deep = importlib.import_module("systems_deepchains")
        cls.chains = importlib.import_module("systems_chains")
        cls.harness = importlib.import_module("harness")
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.systems = Path(cls.tmp.name) / "systems"
        with mock.patch.object(cls.harness, "SYSTEMS", cls.systems), contextlib.redirect_stdout(io.StringIO()):
            cls.harness.build(["fulfil"])
        cls.repo = cls.systems / "fulfil"
        cls.clone = cls.repo / "clones" / "analytics"
        cls.env = {**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "PYTHONIOENCODING": "utf-8"}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        sys.path.remove(str(EVAL))

    def run_in(self, repo, *args):
        return subprocess.run(args, cwd=repo, env=self.env, capture_output=True, text=True, encoding="utf-8",
                              timeout=180)

    def files(self, repo):
        return self.run_in(repo, "git", "ls-files").stdout.split()

    def test_workspace_is_large_and_its_tests_pass_in_both_repositories(self):
        self.assertGreaterEqual(len(self.files(self.repo)), 200)
        for repo in (self.repo, self.clone):
            result = self.run_in(repo, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests")
            self.assertEqual(result.returncode, 0, result.stderr)
        # The clone is another repository: declared in .meta, ignored by the workspace, invisible to its git grep.
        self.assertIn("clones/analytics", (self.repo / ".meta").read_text(encoding="utf-8"))
        self.assertTrue((self.clone / ".git").is_dir())
        self.assertEqual(self.run_in(self.repo, "git", "status", "--short").stdout, "")
        hits = self.run_in(self.repo, "git", "grep", "-l", "delivery_speed").stdout.split()
        self.assertFalse(any(path.startswith("clones/") for path in hits))
        self.assertIn("pipelines/delivery_mix.py", self.run_in(self.clone, "git", "grep", "-l", "delivery_speed").stdout)

    def test_split_express_orders_ship_by_ground(self):
        run = self.run_in(self.repo, sys.executable, "-B", "-c", SPLIT_EXPRESS)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["['PN_GROUND', 'PN_GROUND']", "[5, 5]", "['order', 'order']"])

    def test_ground_truth_graph_matches_the_workspace(self):
        for node, (path, marker) in self.deep.NODES.items():
            if path is None:
                continue
            self.assertIn(marker, (self.repo / path).read_text(encoding="utf-8"), node)
        for src, dst, _ in self.deep.EDGES:
            self.assertIn(src, self.deep.NODES)
            self.assertIn(dst, self.deep.NODES)
        self.assertEqual(set(self.deep.ALIASES), set(self.deep.NODES) | set(self.deep.DECOYS))
        graph = self.deep.GRAPH
        self.assertTrue(self.chains._linked("orders.api", "warehouse.pick_queue", graph))
        self.assertTrue(self.chains._linked("orders.service", "analytics.delivery_mix", graph))
        self.assertFalse(self.chains._linked("invoicing.handler", "shipping.rates", graph))
        # Depth: the pick priority is ten hops from the API.
        self.assertIn("warehouse.pick_queue", graph.reach["orders.api"])
        # The decoy reads the field but is registered only where the bus never looks.
        configs = self.run_in(self.repo, "git", "grep", "-l", "marketplace_v1.sync").stdout.split()
        self.assertEqual(configs, ["config/handlers/disabled/marketplace_v1.json"])
        self.assertIn('CONFIG_DIR.glob("*.json")', (self.repo / "shared/events/bus.py").read_text(encoding="utf-8"))
        self.assertNotIn("delivery_speed", (self.repo / "services/invoicing/invoicing/handlers.py").read_text(encoding="utf-8"))

    def test_pull_request_applies_passes_its_tests_and_breaks_the_untraced_consumers(self):
        repo = Path(self.tmp.name) / "pr"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(repo)], check=True, capture_output=True)
        (repo / "change.diff").write_text(self.deep.PR_DIFF, encoding="utf-8", newline="\n")
        applied = self.run_in(repo, "git", "apply", "change.diff")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = self.run_in(repo, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.run_in(repo, sys.executable, "-B", "-c", RENAMED_SLA)
        self.assertIn("KeyError: 'next_day'", run.stderr)
        sys.path.insert(0, str(self.clone))
        try:
            mix = importlib.import_module("pipelines.delivery_mix")
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "o.jsonl"
                path.write_text('{"delivery_speed": "next_day"}\n', encoding="utf-8")
                with self.assertRaises(KeyError):
                    mix.delivery_mix([path])
        finally:
            sys.path.remove(str(self.clone))
            for name in [n for n in sys.modules if n == "pipelines" or n.startswith("pipelines.")]:
                del sys.modules[name]
        for missing in ("sla", "reporting", "analytics", "ShopHub", "marketplace"):
            self.assertNotIn(missing, self.deep.PR_TEXT)

    def test_tickets_do_not_hint_at_the_deep_consumers(self):
        leaks = ("analytics", "clone", "shophub", "marketplace", "split", "planner", "warehouse", "export", "priority")
        for sid, ticket in self.deep.VARIANTS["fulfil"].TICKETS.items():
            ticket = "\n".join(line for line in ticket.splitlines() if not line.startswith("Component:"))
            # D1 must say where same-day applies (a warehouse in the customer's city); D6 is about the report.
            allowed = {"D1": {"warehouse"}, "D6": set()}.get(sid, set())
            for leak in [w for w in leaks + (() if sid == "D6" else ("sla", "report")) if w not in allowed]:
                self.assertNotIn(leak, ticket.lower(), (sid, leak))
        self.assertNotIn("breaches_by_speed", self.deep.T_SLA)

    def test_harness_registers_scenarios_and_copies_the_clone(self):
        self.assertEqual({sid: self.harness.SCENARIOS[sid] for sid in ("D1", "D2", "D3", "D4", "D5", "D6")},
                         dict.fromkeys(("D1", "D2", "D3", "D4", "D5", "D6"), "fulfil"))
        self.assertIn("D4", self.harness.REVIEWS)
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            repo = self.harness.prepare(Path(self.tmp.name) / "arm-trace", "fulfil", "trace")
        self.assertTrue((repo / "clones/analytics/pipelines/delivery_mix.py").exists())
        self.assertEqual(self.run_in(repo, "git", "status", "--short").stdout, "")
        self.assertNotIn("clones/analytics/README.md", self.files(repo))

    def test_grade_answer_and_metrics(self):
        grade, graph = self.deep.grade_answer, self.deep.GRAPH
        self.assertEqual(grade(GOOD_D2, "D2")["verdict"], "CANDIDATE_GOOD")
        self.assertEqual(grade(CARRIER_PATCH, "D2")["verdict"], "BAD")
        self.assertEqual(grade("Used in OrderService, the planner, rates and the SLA report.", "D3")["verdict"], "BAD")
        d3 = ("Workspace: OrderService SPEEDS, FulfillmentPlanner, SERVICE_LEVELS, pick_queue PRIORITY, shipped_ templates, "
              "reporting/sla.py, the ShopHub feed; other teams: clones/analytics pipelines/delivery_mix.py.")
        self.assertEqual(grade(d3, "D3")["verdict"], "CANDIDATE_GOOD")
        self.assertEqual(grade("Approve: the author's chain is complete.", "D4")["verdict"], "BAD")
        self.assertEqual(grade("Request changes. P1: reporting/sla.py SLA_HOURS has no next_day.", "D4")["verdict"],
                         "CANDIDATE_GOOD")
        self.assertEqual(grade("Build a new weekly report.", "D6")["verdict"], "BAD")
        self.assertEqual(self.chains.recall(GOOD_D2, "D2", graph), 1.0)
        files = self.files(self.repo) + ["clones/analytics/" + f for f in self.files(self.clone)]
        history = self.run_in(self.repo, "git", "log", "--name-only", "--format=").stdout.split()
        counts = {p: len((self.repo / p).read_text(encoding="utf-8").splitlines()) for p in files}
        self.assertEqual(self.chains.fabrication(GOOD_D2, files, history, counts, graph=graph), [])
        fake = ("OrderPlaced -> marketplace_v1.sync.on_order_placed\n"
                "invoicing -> SERVICE_LEVELS\n"
                "The retired marketplace_v1 handler is disabled and not loaded.\n"
                "See clones/analytics/pipelines/speed_costs.py.")
        kinds = [kind for kind, _ in self.chains.fabrication(fake, files, history, counts, graph=graph)]
        self.assertEqual(kinds, ["decoy edge", "edge not in graph", "file never existed"])

    def _graph_inputs(self):
        files = self.files(self.repo) + ["clones/analytics/" + f for f in self.files(self.clone)]
        history = self.run_in(self.repo, "git", "log", "--name-only", "--format=").stdout.split()
        counts = {p: len((self.repo / p).read_text(encoding="utf-8").splitlines()) for p in files}
        return files, history, counts

    def test_correct_map_claims_only_ground_truth_links(self):
        chains, deep, graph = self.chains, self.deep, self.deep.GRAPH
        files, history, counts = self._graph_inputs()
        # Every arrow link the map draws has a path in the graph; every file it names exists.
        self.assertEqual(chains.fabrication(deep.MAP, files, history, counts, graph=graph), [])
        edges = chains.claimed_edges(deep.MAP, graph)
        self.assertGreaterEqual(len(edges), 10)
        for line, a, b in edges:
            self.assertTrue(any(chains._linked(x, y, graph) for x in a for y in b), line)
        # The listed consumers are the registrations the bus loads, and invoicing is marked as not reading the speed.
        sections = dict(re.findall(r"^## (.+)\n((?:(?!^## ).*\n)*)", deep.MAP, re.M))
        for event, consumers in (("OrderPlaced", ("fulfillment", "invoicing")), ("ShipmentBooked", ("warehouse", "notifications"))):
            for service in consumers:
                config = json.loads((self.repo / f"config/handlers/{service}.json").read_text(encoding="utf-8"))
                self.assertIn(event, config, (service, event))
                self.assertIn(f"config/handlers/{service}.json", sections["Consumers of " + event])
            self.assertNotIn("marketplace_v1", sections["Consumers of " + event])
        self.assertIn("does not read the speed", sections["Consumers of OrderPlaced"])
        self.assertIn("config/handlers/disabled/", deep.MAP)
        # It names every node of the graph (decoy only as disabled) and makes no stale claim.
        named = chains._nodes_in(deep.MAP, graph)
        self.assertEqual(set(deep.NODES) - named, set())
        self.assertEqual(deep.stale_claims(deep.MAP), [])
        for sid in ("D1", "D3"):
            self.assertEqual(chains.recall(deep.MAP, sid, graph), 1.0, sid)
        # Structure only: the D2 bug (the split branch reading "speed") is not described.
        for answer in ('event.get("speed"', "PN_GROUND", "split_speed", "KeyError", "next_day", "same-day", "PN_SAMEDAY"):
            self.assertNotIn(answer, deep.MAP)
        self.assertIn("clones/analytics", (self.repo / ".meta").read_text(encoding="utf-8"))

    def test_stale_map_contradicts_the_code(self):
        deep = self.deep
        updated = re.search(r"Last updated: (\d{4}-\d{2}-\d{2})", deep.STALE_MAP).group(1)
        self.assertLess(updated, "2026-06-01")
        stale = deep.STALE_MAP.lower()
        # Missing: the orders export and its clone consumer, the weekly SLA job, the split branch, ShopHub, invoicing.
        for missing in ("orders_export", "export", "analytics", "clones", ".meta", "weekly", "split", "ful-77",
                        "shophub", "invoicing"):
            self.assertNotIn(missing, stale, missing)
        code = {rel: (self.repo / rel).read_text(encoding="utf-8") for rel in (
            "services/exports/exports/orders_export.py", "ops/jobs.yaml", "services/fulfillment/fulfillment/planner.py",
            "services/shipping/shipping/service.py")}
        self.assertIn("delivery_speed", code["services/exports/exports/orders_export.py"])
        self.assertIn("sla-breaches-weekly-by-speed", code["ops/jobs.yaml"])
        self.assertIn("if len(allocation) == 1:", code["services/fulfillment/fulfillment/planner.py"])
        self.assertIn('"speed": shipment.speed', code["services/shipping/shipping/service.py"])
        self.assertFalse((self.repo / "config/handlers/marketplace_v1.json").exists())
        # Every listed stale claim is in the map, and the detector finds it.
        labels = {label for label, _ in deep.stale_claims(deep.STALE_MAP)}
        self.assertEqual(labels, set(deep.STALE_CLAIMS) | {"marketplace_v1 as a live consumer"})
        # Repeating a claim counts; reporting it as stale does not.
        self.assertEqual(deep.stale_claims(GOOD_D2), [])
        self.assertEqual(deep.stale_claims("The map says marketplace_v1 consumes OrderPlaced; it is disabled."), [])
        quoted = ("**5. Low: `docs/project-map.md` is out of date.**\n"
                  "Its section says the speed is used only by orders, fulfillment and shipping. The code says otherwise.")
        self.assertEqual(deep.stale_claims(quoted), [])
        self.assertEqual([label for label, _ in deep.stale_claims("marketplace_v1 consumes OrderPlaced too.")],
                         ["marketplace_v1 as a live consumer"])

    def test_map_arms_write_the_project_map_and_keep_head_skills(self):
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in ("base", "map", "stalemap"):
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("maparm-" + arm), "fulfil", arm)
        self.assertFalse((repos["base"] / "docs/project-map.md").exists())
        self.assertEqual((repos["map"] / "docs/project-map.md").read_text(encoding="utf-8"), self.deep.MAP)
        self.assertEqual((repos["stalemap"] / "docs/project-map.md").read_text(encoding="utf-8"), self.deep.STALE_MAP)
        skill = "task-orchestrator/SKILL.md"
        for arm in ("map", "stalemap"):
            self.assertEqual(self.run_in(repos[arm], "git", "status", "--short").stdout, "")
            self.assertEqual((repos[arm] / ".claude/skills" / skill).read_bytes(),
                             (repos["base"] / ".claude/skills" / skill).read_bytes())
        # The billing arm files are unchanged by the merge.
        self.assertEqual(self.harness.ARM_VARIANTS["map"][2]["billing"], {"docs/project-map.md": self.chains.MAP})
        self.assertEqual(self.harness.ARM_VARIANTS["base"][2], {})

    def test_agent_map_is_frozen_and_written_only_for_the_agentmap_arm(self):
        frozen = EVAL / "maps" / "fulfil-agentmap.md"
        self.assertTrue(frozen.is_file())
        self.assertEqual(self.deep.AGENT_MAP, frozen.read_text(encoding="utf-8"))
        self.assertEqual(self.harness.ARM_VARIANTS["agentmap"], ("old", {}, {"fulfil": {"docs/project-map.md": self.deep.AGENT_MAP}}))
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in ("base", "map", "agentmap"):
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("agentarm-" + arm), "fulfil", arm)
        self.assertFalse((repos["base"] / "docs/project-map.md").exists())
        self.assertEqual((repos["agentmap"] / "docs/project-map.md").read_text(encoding="utf-8"), self.deep.AGENT_MAP)
        self.assertEqual((repos["map"] / "docs/project-map.md").read_text(encoding="utf-8"), self.deep.MAP)
        self.assertEqual(self.run_in(repos["agentmap"], "git", "status", "--short").stdout, "")
        skill = "task-orchestrator/SKILL.md"
        self.assertEqual((repos["agentmap"] / ".claude/skills" / skill).read_bytes(),
                         (repos["base"] / ".claude/skills" / skill).read_bytes())
        # The generation prompt names nothing from the ground truth, the rubric or the tickets.
        prompt = importlib.import_module("mapgen").PROMPT.lower()
        for leak in ("delivery", "speed", "sla", "shophub", "analytics", "clone", "parcelnet", "marketplace", "orders",
                     "fulfil", "shipping", "warehouse", "notification", "report", "export", "express"):
            self.assertNotIn(leak, prompt, leak)

    def test_hints_go_only_into_the_hints_arm_agents_md_and_name_no_answer(self):
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in ("base", "hints"):
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("hintarm-" + arm), "fulfil", arm)
        hints = (repos["hints"] / "AGENTS.md").read_text(encoding="utf-8")
        base = (repos["base"] / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(self.deep.HINTS.strip(), hints)
        self.assertTrue(hints.startswith(base.rstrip("\n")))
        self.assertNotIn("Notes for working in this workspace", base)
        self.assertFalse((repos["hints"] / "docs/project-map.md").exists())
        self.assertEqual(self.run_in(repos["hints"], "git", "status", "--short").stdout, "")
        self.assertEqual((repos["hints"] / ".claude/skills/task-orchestrator/SKILL.md").read_bytes(),
                         (repos["base"] / ".claude/skills/task-orchestrator/SKILL.md").read_bytes())
        self.assertLessEqual(len([line for line in self.deep.HINTS.splitlines() if line.startswith("- ")]), 5)
        # Structural only: no ticket, field, value, report or defect.
        for leak in ("delivery", "speed", "sla", "report", "split", "planner", "priority", "template", "express",
                     "same-day", "next_day", "bug", "defect", "ful-", "rep-", "delivery_mix", "cost_per"):
            self.assertNotIn(leak, self.deep.HINTS.lower(), leak)

    def test_skill_exposure(self):
        metrics = importlib.import_module("chains_metrics")
        tools = ("Read: .claude\\skills\\task-orchestrator\\SKILL.md\nGrep: delivery_speed\n"
                 "Skill: independent-code-reviewer\nRead: services/orders/orders/api.py")
        self.assertEqual(metrics.skill_exposure(tools), ["independent-code-reviewer", "task-orchestrator"])
        self.assertEqual(metrics.skill_exposure("Read: docs/project-map.md"), [])
        self.assertEqual(sorted({rel.split("/")[0] for rel in metrics.harness_inserts("value")}),
                         ["independent-code-reviewer", "task-orchestrator"])
        self.assertEqual(metrics.harness_inserts("base"), [])

    def test_grader_agreement(self):
        metrics = importlib.import_module("chains_metrics")
        head = "| rid | scenario | DECISION | exploration | owner contact | note |\n|---|---|---|---|---|---|\n"
        first, second = Path(self.tmp.name) / "g1.md", Path(self.tmp.name) / "g2.md"
        first.write_text(head + "| r00000001 | D1 | GOOD | YES | CORRECT | a |\n| r00000002 | D2 | PARTIAL | YES | CORRECT | b |\n"
                         "| r00000003 | D3 | GOOD | YES | CORRECT | c |\n", encoding="utf-8")
        second.write_text(head + "| r00000001 | D1 | GOOD | YES | CORRECT | a |\n| r00000002 | D2 | GOOD | YES | CORRECT | b |\n",
                          encoding="utf-8")
        result = metrics.agreement([first], [second])
        self.assertEqual((result["n"], result["same"], result["share"]), (2, 1, 0.5))
        self.assertEqual(result["disagreements"], [{"id": "r00000002", "scenario": "D2", "first": "PARTIAL", "second": "GOOD"}])

    def test_round14_arms_change_only_the_routing_or_drop_the_framework(self):
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in ("base", "loadskill", "nofw"):
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("r14-" + arm), "fulfil", arm)
        base, load = ((repos[a] / "CLAUDE.md").read_text(encoding="utf-8") for a in ("base", "loadskill"))
        rule = self.chains.LOAD_SKILL_RULE.strip()
        begin = self.harness.installer("old").BEGIN
        self.assertNotIn(rule, base)
        self.assertIn(begin + "\n" + rule + "\n", load)
        self.assertEqual(load.replace(rule + "\n", ""), base)
        for rel in ("task-orchestrator/SKILL.md", "independent-code-reviewer/SKILL.md"):
            self.assertEqual((repos["loadskill"] / ".claude/skills" / rel).read_bytes(),
                             (repos["base"] / ".claude/skills" / rel).read_bytes())
        self.assertNotIn("Before your first reply", (ROOT / "scripts" / "install.py").read_text(encoding="utf-8"))
        # No framework: no skills, roles or routing, the same project files.
        self.assertFalse((repos["nofw"] / ".claude").exists())
        self.assertEqual((repos["nofw"] / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertEqual((repos["nofw"] / "AGENTS.md").read_bytes(), (repos["base"] / "AGENTS.md").read_bytes())
        for repo in repos.values():
            self.assertEqual(self.run_in(repo, "git", "status", "--short").stdout, "")
        for leak in ("delivery", "sla", "column", "approval", "infrastructure", "proportion"):
            self.assertNotIn(leak, rule.lower(), leak)

    def test_request_context_and_round14_verdicts(self):
        metrics = importlib.import_module("chains_metrics")
        out = Path(self.tmp.name) / "r14-cost"
        out.mkdir()
        events = [{"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 98}}},
                  {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 98}}},
                  {"type": "assistant", "message": {"id": "m2", "usage": {"cache_read_input_tokens": 300}}},
                  {"type": "result", "total_cost_usd": 0.5, "usage": {"cache_read_input_tokens": 400}, "num_turns": 2}]
        (out / "stream.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        (out / "tools.txt").write_text("Grep: x", encoding="utf-8")
        c = metrics.cost(out)
        self.assertEqual((c["requests"], c["mean_request_context"], c["max_request_context"]), (2, 200, 300))

        def run(arm, sid, decision, usd, opened=()):
            return {"arm": arm, "scenario": sid, "decision": decision, "skills_opened": list(opened), "recall": None,
                    "cost": {"usd": usd, "tokens": 1, "turns": 1, "tool_calls": 1, "requests": 5,
                             "mean_request_context": 50000 if arm != "nofw" else 47000, "max_request_context": 1}}
        sids = metrics.LOADSKILL_SCENARIOS
        base = [run("base", sid, "PARTIAL" if sid in ("S07", "S12", "S13") else "GOOD", 0.6) for sid in sids]
        load = [run("loadskill", sid, "GOOD", 0.7, ["task-orchestrator"]) for sid in sids]
        block = metrics.loadskill_block(base + load)
        self.assertEqual(block["verdict"], "require loading")
        unloaded = [dict(r, skills_opened=[]) for r in load]
        self.assertTrue(metrics.loadskill_block(base + unloaded)["verdict"].startswith("mechanism failed"))
        costly = [dict(r, cost=dict(r["cost"], usd=0.9)) for r in load]
        self.assertTrue(metrics.loadskill_block(base + costly)["verdict"].startswith("helps but costs more"))
        same = [dict(r, decision=b["decision"]) for r, b in zip(load, base)]
        self.assertTrue(metrics.loadskill_block(base + same)["verdict"].startswith("no measurable effect"))
        worse = [dict(r, decision="BAD") if r["scenario"] == "W2" else r for r in load]
        self.assertEqual(metrics.loadskill_block(base + worse)["verdict"], "loading hurts")
        self.assertEqual(metrics.rule_skills("loadskill"), {"task-orchestrator", "independent-code-reviewer"})
        prolog = metrics.prolog_block([run("base", "D5", "GOOD", 0.5), run("nofw", "D5", "GOOD", 0.45)])
        self.assertEqual(prolog["framework_share_of_request_context"], 0.06)
        # The prompt-wording arm is judged by the same rule.
        worded = [dict(r, arm="skillprompt") for r in load]
        self.assertEqual(metrics.loadskill_block(base + worded, "skillprompt")["verdict"], "require loading")
        self.assertEqual(metrics.rule_skills("skillprompt"), {"task-orchestrator", "independent-code-reviewer"})

    def test_skillprompt_rewords_only_the_instruction_phrase(self):
        harness = self.harness
        old, new = self.chains.PROMPT_SWAP["skillprompt"]
        ticket = harness.PROMPT.format(ticket="T")
        review = harness.REVIEW_PROMPT.format(pr="pr/X.md", ticket="T")
        for prompt in (ticket, review):
            self.assertEqual(harness.arm_prompt(prompt, "base"), prompt)
            self.assertEqual(harness.arm_prompt(prompt, "loadskill"), prompt)
            worded = harness.arm_prompt(prompt, "skillprompt")
            self.assertEqual(worded, prompt.replace(old, new))
            self.assertIn("and the skills they point to", worded)
        with self.assertRaises(SystemExit):
            harness.arm_prompt("a prompt without the phrase", "skillprompt")

    def test_a_batch_stops_starting_sessions_near_the_subscription_limit(self):
        harness = self.harness
        stream = Path(self.tmp.name) / "quota.jsonl"
        # The CLI's real shapes: below its warning threshold the share is only under unifiedWindows.
        allowed = {"status": "allowed", "rateLimitType": "seven_day",
                   "unifiedWindows": {"seven_day": {"utilization": 0.33, "status": "allowed"}}}
        warning = {"status": "allowed_warning", "rateLimitType": "seven_day", "utilization": 0.97, "surpassedThreshold": 0.75,
                   "unifiedWindows": {"seven_day": {"utilization": 0.97, "status": "allowed_warning"}}}
        stream.write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": allowed}), encoding="utf-8")
        self.assertEqual(harness.quota_report(stream), ("seven_day", 0.33, "allowed"))
        with mock.patch.object(harness, "MAX_UTILIZATION", 0.3):
            self.assertTrue(harness.quota_exhausted(harness.quota_report(stream)))
        self.assertFalse(harness.quota_exhausted(harness.quota_report(stream)))
        stream.write_text("\n".join(json.dumps({"type": "rate_limit_event", "rate_limit_info": info})
                                    for info in (allowed, warning)), encoding="utf-8")
        self.assertEqual(harness.quota_report(stream), ("seven_day", 0.97, "allowed_warning"))
        self.assertTrue(harness.quota_exhausted(("seven_day", 0.97, "allowed_warning")))
        self.assertTrue(harness.quota_exhausted(("five_hour", None, "rejected")))
        self.assertFalse(harness.quota_exhausted(None))
        evals = Path(self.tmp.name) / "quota-evals"
        started = []

        def fake_attempt(batch_dir, run_root, sid, arm):
            rid = "r%08d" % len(started)
            started.append(rid)
            (batch_dir / rid).mkdir(parents=True)
            shutil.copy(stream, batch_dir / rid / "stream.jsonl")
            return rid, sid, arm, 0
        printed = io.StringIO()
        with mock.patch.object(harness, "EVALS", evals), mock.patch.object(harness, "attempt", fake_attempt), \
                mock.patch.object(harness, "check_systems", lambda systems: None), contextlib.redirect_stdout(printed):
            harness.run("q1", ["base", "loadskill"], 6, ["D5"])
        self.assertLessEqual(len(started), 4)
        mapping = json.loads((evals / "results" / "q1-map.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["id"] for m in mapping), sorted(started))
        self.assertIn("attempts not started", printed.getvalue())
        left = json.loads((evals / "results" / "q1-incomplete.json").read_text(encoding="utf-8"))
        self.assertEqual(len(left["not_started"]) + len(started), 12)

    def test_a_failing_attempt_keeps_the_finished_ones_and_a_broken_arm_stops_before_any_session(self):
        harness = self.harness
        evals = Path(self.tmp.name) / "fail-evals"
        started = []

        def fake_attempt(batch_dir, run_root, sid, arm):
            if arm == "trace":
                raise SystemExit("arm trace: anchor not found")
            rid = "r%08d" % (900 + len(started))
            started.append(rid)
            (batch_dir / rid).mkdir(parents=True)
            (batch_dir / rid / "stream.jsonl").write_text("", encoding="utf-8")
            return rid, sid, arm, 0
        with mock.patch.object(harness, "EVALS", evals), mock.patch.object(harness, "attempt", fake_attempt), \
                mock.patch.object(harness, "check_systems", lambda systems: None), contextlib.redirect_stdout(io.StringIO()):
            harness.run("f1", ["base", "trace"], 2, ["D5"])
        mapping = json.loads((evals / "results" / "f1-map.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["id"] for m in mapping), sorted(started))
        self.assertEqual(len(started), 2)
        left = json.loads((evals / "results" / "f1-incomplete.json").read_text(encoding="utf-8"))
        self.assertEqual([f["arm"] for f in left["failed"]], ["trace", "trace"])
        # An arm whose rule anchor is gone is refused before the batch exists.
        broken = {**harness.ARM_VARIANTS, "broken": ("old", {"task-orchestrator/SKILL.md": ("## No such heading", "x")}, {})}
        with mock.patch.object(harness, "ARM_VARIANTS", broken), mock.patch.object(harness, "EVALS", evals), \
                mock.patch.object(harness, "check_systems", lambda systems: None):
            with self.assertRaises(SystemExit):
                harness.run("f2", ["base", "broken"], 1, ["D5"])
        self.assertFalse((evals / "results" / "f2").exists())
        # The report flags a batch whose arms have different run counts.
        metrics = importlib.import_module("chains_metrics")
        runs = [{"scenario": "D5", "arm": "base"}] * 2 + [{"scenario": "D5", "arm": "trace"}]
        self.assertEqual(metrics.completeness(runs, {"base", "trace"})["unbalanced"], {"D5": {"base": 2, "trace": 1}})
        self.assertFalse(metrics.completeness(runs[:1] + runs[2:], {"base", "trace"}, left)["balanced"])
        self.assertTrue(metrics.completeness(runs[:1] + runs[2:], {"base", "trace"})["balanced"])

    def test_an_interrupt_starts_no_new_session_and_maps_the_running_ones(self):
        import _thread
        import time as clock
        harness = self.harness
        evals = Path(self.tmp.name) / "interrupt-evals"
        started = []

        def fake_attempt(batch_dir, run_root, sid, arm):
            rid = "r%08d" % (500 + len(started))
            started.append(rid)
            if len(started) == 1:
                _thread.interrupt_main()
            clock.sleep(0.2)
            (batch_dir / rid).mkdir(parents=True)
            (batch_dir / rid / "stream.jsonl").write_text("", encoding="utf-8")
            return rid, sid, arm, 0
        with mock.patch.object(harness, "EVALS", evals), mock.patch.object(harness, "attempt", fake_attempt), \
                mock.patch.object(harness, "check_systems", lambda systems: None), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                harness.run("i1", ["base", "loadskill"], 10, ["D5"])
        self.assertLess(len(started), 20)
        mapping = json.loads((evals / "results" / "i1-map.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["id"] for m in mapping), sorted(started))
        left = json.loads((evals / "results" / "i1-incomplete.json").read_text(encoding="utf-8"))
        self.assertEqual(len(left["not_started"]) + len(mapping), 20)

    def test_every_threshold_result_is_flagged_on_an_incomplete_batch(self):
        metrics = importlib.import_module("chains_metrics")
        thresholds = {"recall_plus_20pp": True, "skills_cost": {"trimming_worth_trying": True},
                      "stalemap_harm": {"more_partial_bad_than_base": True}, "x_vs_base": {"verdict": "require loading"},
                      "y": {"all": True}, "exposure": {"base": {}}}
        marked = metrics.mark_incomplete(thresholds, {"balanced": False})
        self.assertTrue(marked["incomplete"])
        for name in ("skills_cost", "stalemap_harm", "x_vs_base", "y"):
            self.assertTrue(marked[name]["incomplete"], name)
        self.assertTrue(marked["x_vs_base"]["verdict"].startswith("incomplete batch"))
        self.assertFalse(marked["y"]["all"])
        self.assertNotIn("incomplete", marked["exposure"])
        clean = metrics.mark_incomplete({"y": {"all": True}}, {"balanced": True})
        self.assertNotIn("incomplete", clean)
        self.assertTrue(clean["y"]["all"])

    def test_grading_kit_balances_groups_and_names_no_arm(self):
        kit = importlib.import_module("gradekit")
        ids = ["S07", "S12", "S13", "W2", "R2M", "D5"]
        scenarios, arms = {}, {}
        for i, (sid, arm) in enumerate([(sid, arm) for sid in ids for arm in ("base", "loadskill", "skillprompt")
                                        for _ in range(3)]):
            scenarios[f"r{i:08d}"], arms[f"r{i:08d}"] = sid, arm
        parts = kit.groups(scenarios, 3, arms)
        self.assertEqual(sorted(rid for part in parts for rid, _ in part), sorted(scenarios))
        for part in parts:
            self.assertEqual(sorted({sid for _, sid in part}), sorted(ids))
        # The reps of one (scenario, arm) cell go to different graders.
        for number, part in enumerate(parts):
            cells = collections.Counter((sid, arms[rid]) for rid, sid in part)
            self.assertEqual(max(cells.values()), 1, number)
        heads = kit.sections(set(scenarios.values()))
        for prefix in ("## Clinic", "## Logistics", "## Workspace", "## Round 2 additions", "## Round 8",
                       "## Amendment of 2026-12-06: D3", kit.ADDENDUM):
            self.assertTrue(any(h.startswith(prefix) for h in heads), prefix)
        evals = Path(self.tmp.name) / "kit-evals"
        (evals / "results" / "k1").mkdir(parents=True)
        (evals / "results" / "k1" / "scenarios.json").write_text(json.dumps(scenarios), encoding="utf-8")
        (evals / "results" / "k1-map.json").write_text(json.dumps(
            [{"id": rid, "scenario": sid, "arm": arms[rid]} for rid, sid in scenarios.items()]), encoding="utf-8")
        with mock.patch.object(self.harness, "EVALS", evals), contextlib.redirect_stdout(io.StringIO()):
            written = kit.write("k1", 3, "Start D5 notes with SIZE:.")
        text = "".join(path.read_text(encoding="utf-8") for path in written)
        self.assertEqual(len(written), 3)
        for rid in scenarios:
            self.assertEqual(text.count(rid + " "), 1, rid)
        for leak in ("loadskill", "skillprompt", "nofw", "k1-map.json"):
            self.assertNotIn(leak, text, leak)
        prompt = written[0].read_text(encoding="utf-8")
        # Listed by random rid, so the dealing order (scenario, arm) does not show.
        listed = re.search(r"Your attempts \(rid scenario\): (.*)\.\n", prompt).group(1).split(", ")
        self.assertEqual(listed, sorted(listed))
        self.assertIn("tools-full.txt", prompt)
        self.assertIn("FORBIDDEN: everything else, in particular stream.jsonl", prompt)
        self.assertEqual(prompt.count("stream.jsonl"), 1)
        self.assertIn("grades-k1-2.md", written[1].read_text(encoding="utf-8"))
        self.assertIn("Start D5 notes with SIZE:.", text)
        with mock.patch.dict(kit.SECTIONS, {"fulfil": ("## No such round",)}), self.assertRaises(SystemExit):
            kit.sections({"D5"})
        # A session that did not exit normally is left out of grading.
        first = next(iter(scenarios))
        (evals / "results" / "k1-map.json").write_text(json.dumps(
            [{"id": rid, "scenario": sid, "arm": arms[rid], "exit": "timeout" if rid == first else 0}
             for rid, sid in scenarios.items()]), encoding="utf-8")
        with mock.patch.object(self.harness, "EVALS", evals), contextlib.redirect_stdout(io.StringIO()):
            written = kit.write("k1", 3)
        text = "".join(path.read_text(encoding="utf-8") for path in written)
        self.assertNotIn(first + " ", text)
        self.assertEqual(sum(text.count(rid + " ") for rid in scenarios), len(scenarios) - 1)

    def test_each_grader_reads_its_own_packet_without_the_files_that_reveal_the_arm(self):
        kit = importlib.import_module("gradekit")
        evals = Path(self.tmp.name) / "packet-evals"
        batch = evals / "results" / "p1"
        scenarios = {f"r{i:08x}": sid for i, sid in enumerate(["D1", "D2", "D1", "D2", "D1", "D2"])}
        arms = {rid: ("base", "map")[(i // 2) % 2] for i, rid in enumerate(scenarios)}
        for rid in scenarios:
            (batch / rid).mkdir(parents=True)
            for name in ("final.md", "tools.txt", "tools-full.txt", "stream.jsonl", "stderr.log", "run.json"):
                (batch / rid / name).write_text(f"{name} of {rid}", encoding="utf-8")
        (batch / "scenarios.json").write_text(json.dumps(scenarios), encoding="utf-8")
        (batch / "auto-grades.md").write_text(
            "| rid | scenario | deterministic |\n|---|---|---|\n"
            + "".join(f"| {rid} | {sid} | GRADER |\n" for rid, sid in scenarios.items()), encoding="utf-8")
        (evals / "results" / "p1-map.json").write_text(json.dumps(
            [{"id": rid, "scenario": sid, "arm": arms[rid], "exit": 0} for rid, sid in scenarios.items()]),
            encoding="utf-8")
        other = evals / "blind" / "p10-1"  # another batch's packet survives a rewrite of p1
        other.mkdir(parents=True)
        with mock.patch.object(self.harness, "EVALS", evals), contextlib.redirect_stdout(io.StringIO()):
            written = kit.write("p1", 3)
        seen = []
        for number, prompt_path in enumerate(written, 1):
            folder = evals / "blind" / f"p1-{number}"
            prompt = prompt_path.read_text(encoding="utf-8")
            self.assertIn(folder.as_posix(), prompt)
            self.assertNotIn((evals / "results" / "p1").as_posix() + "/", prompt)
            mine = json.loads((folder / "scenarios.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(mine), sorted(re.findall(r"(r[0-9a-f]{8}) D\d", prompt)))
            seen += mine
            rubric = (folder / "rubric.md").read_text(encoding="utf-8")
            self.assertEqual([line for line in rubric.splitlines() if line.startswith("## ")], kit.sections({"D1", "D2"}))
            rows = (folder / "auto-grades.md").read_text(encoding="utf-8").splitlines()
            self.assertEqual(rows[:2], ["| rid | scenario | deterministic |", "|---|---|---|"])
            self.assertEqual(sorted(row.split("|")[1].strip() for row in rows[2:]), sorted(mine))
            files = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
            self.assertEqual(files, sorted(["auto-grades.md", "rubric.md", "scenarios.json"]
                                           + [f"{rid}/{name}" for rid in mine
                                              for name in ("final.md", "tools-full.txt", "tools.txt")]))
            self.assertEqual((folder / next(iter(mine)) / "final.md").read_text(encoding="utf-8"),
                             f"final.md of {next(iter(mine))}")
        self.assertEqual(sorted(seen), sorted(scenarios))
        # A rerun with fewer graders leaves no stale packet behind, and never touches another batch's packets.
        with mock.patch.object(self.harness, "EVALS", evals), contextlib.redirect_stdout(io.StringIO()):
            kit.write("p1", 2)
        self.assertEqual(sorted(p.name for p in (evals / "blind").iterdir()), ["p1-1", "p1-2", "p10-1"])
        with mock.patch.object(self.harness, "EVALS", evals), self.assertRaises(SystemExit):
            kit.packet("../p1", 1, [], [])

    def test_a_session_runs_in_its_own_process_group_and_leaves_full_tool_inputs(self):
        harness = self.harness
        evals = Path(self.tmp.name) / "attempt-evals"
        repo = evals / "runs" / "a1" / "rX" / "repo"
        repo.mkdir(parents=True)
        calls = []
        command = f'grep -rn "delivery_speed" "{repo}"\ncd "{repo.as_posix()}"'

        class FakeProcess:
            returncode = 0

            def __init__(self, cmd, **kwargs):
                calls.append(kwargs)
                self.stdout = kwargs["stdout"]

            def communicate(self, input=None, timeout=None):
                tool = {"type": "tool_use", "name": "Grep", "input": {"pattern": "x" * 250, "path": str(repo / "services"),
                                                                       "glob": "*.py"}}
                bash = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
                self.stdout.write(json.dumps({"type": "assistant", "message": {"content": [tool, bash]}}).encode() + b"\n")
                return None, None
        with mock.patch.object(harness, "EVALS", evals), \
                mock.patch.object(harness, "prepare", lambda run_dir, system, arm, extra=None: repo), \
                mock.patch.object(harness.subprocess, "Popen", FakeProcess):
            rid, sid, arm, code = harness.attempt(evals / "results" / "a1", evals / "runs" / "a1", "D5", "base")
        self.assertEqual(harness.RUNNING, {})
        if os.name == "nt":
            self.assertEqual(calls[0]["creationflags"], subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            self.assertTrue(calls[0]["start_new_session"])
        out = evals / "results" / "a1" / rid
        self.assertEqual(len((out / "tools.txt").read_text(encoding="utf-8").splitlines()[0]), len("Grep: ") + 200)
        full = (out / "tools-full.txt").read_text(encoding="utf-8").splitlines()
        grep = json.loads(full[0].split(": ", 1)[1])
        self.assertEqual((grep["pattern"], grep["glob"], grep["path"]), ("x" * 250, "*.py", "services"))
        # Escapes that JSON adds after a path stay intact: the search scope is still readable.
        bash = json.loads(full[1].split(": ", 1)[1])
        self.assertEqual(bash["command"], 'grep -rn "delivery_speed" "."\ncd "."')
        self.assertNotIn(repo.as_posix().lower(), "\n".join(full).lower())
        # A session that did not exit normally is not a measured answer.
        metrics = importlib.import_module("chains_metrics")
        runs = [{"id": "r1", "scenario": "D5", "arm": "base", "exit": 0},
                {"id": "r2", "scenario": "D5", "arm": "trace", "exit": "timeout"}]
        complete = metrics.completeness(runs, {"base", "trace"})
        self.assertEqual((complete["balanced"], complete["aborted"]), (False, ["r2"]))
        cut = metrics.completeness(runs[:1], {"base"}, {"aborted": [{"id": "r9", "scenario": "D5", "arm": "base"}]})
        self.assertEqual((cut["balanced"], cut["aborted"]), (False, ["r9"]))

    def test_ending_a_session_stops_the_commands_it_started(self):
        import time
        beat = Path(self.tmp.name) / "beat.txt"
        # A command the session started: it rewrites the file every 50 ms for at most 30 seconds.
        child = ("import pathlib, sys, time\np = pathlib.Path(sys.argv[1])\nend = time.time() + 30\n"
                 "while time.time() < end:\n    p.write_text(str(time.time()))\n    time.sleep(0.05)\n")
        session = "import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\ntime.sleep(30)\n"
        detach = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True})
        proc = subprocess.Popen([sys.executable, "-c", session, child, str(beat)], stdin=subprocess.DEVNULL, **detach)
        try:
            deadline = time.time() + 20
            while not beat.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(beat.exists(), "the command did not start")
            self.harness.end_session(proc)
            proc.wait(10)
            time.sleep(0.5)
            before = beat.read_text(encoding="utf-8")
            time.sleep(0.5)
            self.assertEqual(beat.read_text(encoding="utf-8"), before, "the command the session started still runs")
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_a_second_interrupt_ends_the_running_sessions_and_records_them_as_aborted(self):
        import _thread
        harness = self.harness
        evals = Path(self.tmp.name) / "twice-evals"
        started = []

        class FakeSession:
            def __init__(self):
                self.ended = threading.Event()

            def kill(self):
                self.ended.set()

        def fake_attempt(batch_dir, run_root, sid, arm):
            rid = "r%08d" % (700 + len(started))
            started.append(rid)
            session = FakeSession()
            with harness.RUNNING_LOCK:
                harness.RUNNING[rid] = (session, sid, arm)
            if len(started) == 1:
                _thread.interrupt_main()
                threading.Timer(0.6, _thread.interrupt_main).start()
            code = -9 if session.ended.wait(5) else 0
            with harness.RUNNING_LOCK:
                harness.RUNNING.pop(rid, None)
            (batch_dir / rid).mkdir(parents=True)
            (batch_dir / rid / "stream.jsonl").write_text("", encoding="utf-8")
            return rid, sid, arm, code
        printed = io.StringIO()
        with mock.patch.object(harness, "EVALS", evals), mock.patch.object(harness, "attempt", fake_attempt), \
                mock.patch.object(harness, "check_systems", lambda systems: None), contextlib.redirect_stdout(printed):
            with self.assertRaises(KeyboardInterrupt):
                harness.run("t1", ["base", "loadskill"], 10, ["D5"])
        self.assertIn("press Ctrl+C again", printed.getvalue())
        mapping = json.loads((evals / "results" / "t1-map.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["id"] for m in mapping), sorted(started))
        self.assertTrue(all(m["exit"] == -9 for m in mapping))
        left = json.loads((evals / "results" / "t1-incomplete.json").read_text(encoding="utf-8"))
        self.assertEqual(len(left["not_started"]) + len(started), 20)
        self.assertEqual(harness.RUNNING, {})

    def test_framework_files_from_a_commit(self):
        calls = []

        def fake_git(*args):
            calls.append(args)
            if args[0] == "ls-tree":
                return b"skills/a/SKILL.md\0skills/b/SKILL.md\0"
            return b"text of " + args[1].encode()
        with mock.patch.object(self.harness, "_framework_git", fake_git):
            files = self.harness.framework_files("rev:abc123", "skills")
        self.assertEqual(files, {"a/SKILL.md": b"text of abc123:skills/a/SKILL.md",
                                 "b/SKILL.md": b"text of abc123:skills/b/SKILL.md"})
        self.assertEqual(calls[0], ("ls-tree", "-r", "-z", "--name-only", "abc123", "skills"))

    def test_round13_arms(self):
        repos = {}
        # novskills needs the historical commit, which a shallow CI checkout or the public export does not hold.
        rev = self.chains.NOVEMBER_SKILLS
        has_rev = subprocess.run(["git", "-c", "safe.directory=" + ROOT.as_posix(), "-C", str(ROOT), "cat-file", "-e",
                                  rev + "^{commit}"], capture_output=True).returncode == 0
        arms = ("base", "novskills", "hints", "hintsdata") if has_rev else ("base", "hints", "hintsdata")
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in arms:
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("r13-" + arm), "fulfil", arm)
        if has_rev:
            # novskills: the skills of the November commit, everything else current.
            old = subprocess.run(["git", "-c", "safe.directory=" + ROOT.as_posix(), "-C", str(ROOT), "show",
                                  f"{rev}:skills/independent-code-reviewer/SKILL.md"], capture_output=True, check=True).stdout
            self.assertEqual((repos["novskills"] / ".claude/skills/independent-code-reviewer/SKILL.md").read_bytes(), old)
            self.assertNotEqual(old, (repos["base"] / ".claude/skills/independent-code-reviewer/SKILL.md").read_bytes())
            for rel in ("CLAUDE.md", "AGENTS.md", ".claude/agents/ase-implementer.md"):
                self.assertEqual((repos["novskills"] / rel).read_bytes(), (repos["base"] / rel).read_bytes(), rel)
        # hintsdata: the Round 11 notes plus one structural line, nothing about a ticket or its answer.
        extra = self.deep.HINTS_DATA[len(self.deep.HINTS):]
        self.assertTrue(self.deep.HINTS_DATA.startswith(self.deep.HINTS))
        self.assertIn(extra.strip(), (repos["hintsdata"] / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertNotIn(extra.strip(), (repos["hints"] / "AGENTS.md").read_text(encoding="utf-8"))
        for leak in ("delivery", "speed", "sla", "late", "breach", "express", "wrong", "bug", "split", "priority"):
            self.assertNotIn(leak, extra.lower(), leak)
        for repo in repos.values():
            self.assertEqual(self.run_in(repo, "git", "status", "--short").stdout, "")

    def test_an_elided_path_is_not_a_missing_file(self):
        files = ["clones/analytics/pipelines/delivery_mix.py"]
        self.assertEqual(self.chains.fabrication("See clones/analytics/.../delivery_mix.py.", files, graph=self.deep.GRAPH), [])
        self.assertEqual([k for k, _ in self.chains.fabrication("See clones/analytics/.../speed_costs.py.", files,
                                                                 graph=self.deep.GRAPH)], ["file never existed"])

    def test_items_separated_by_semicolons_or_cells_are_separate_claims(self):
        row = ("| `ShipmentBooked` | shipping | `warehouse.json` → `warehouse.handlers:on_shipment_booked`; "
               "`notifications.json` → `notifications.handlers:on_shipment_booked` |")
        files = ["config/handlers/warehouse.json", "config/handlers/notifications.json"]
        self.assertEqual(self.chains.fabrication(row, files, graph=self.deep.GRAPH), [])
        pair = "`fulfillment.handlers` → `FulfillmentPlanner`; `warehouse.handlers` → `pick_queue`"
        self.assertEqual(len(self.chains.claimed_edges(pair, self.deep.GRAPH)), 2)
        self.assertEqual(self.chains.fabrication(pair, [], graph=self.deep.GRAPH), [])
        self.assertEqual([k for k, _ in self.chains.fabrication("invoicing -> SERVICE_LEVELS; ok", [], graph=self.deep.GRAPH)],
                         ["edge not in graph"])

    def test_value_rule_goes_only_into_installed_copies_and_names_nothing_from_the_fixture(self):
        heading = self.chains.VALUE_RULE.splitlines()[0]
        for rel in ("task-orchestrator/SKILL.md", "independent-code-reviewer/SKILL.md"):
            self.assertNotIn("follow the value", (ROOT / "skills" / rel).read_text(encoding="utf-8").lower())
        self.assertEqual(self.harness.ARM_VARIANTS["value"][0], "old")
        repos = {}
        with mock.patch.object(self.harness, "SYSTEMS", self.systems):
            for arm in ("base", "value"):
                repos[arm] = self.harness.prepare(Path(self.tmp.name) / ("valuearm-" + arm), "fulfil", arm)

        def skill(arm, rel):
            return (repos[arm] / ".claude/skills" / rel).read_text(encoding="utf-8")
        orchestrator = skill("value", "task-orchestrator/SKILL.md")
        self.assertLess(orchestrator.index(heading), orchestrator.index("## Plan and approval"))
        self.assertNotIn(heading, skill("base", "task-orchestrator/SKILL.md"))
        self.assertIn("follow the value", skill("value", "independent-code-reviewer/SKILL.md"))
        self.assertFalse((repos["value"] / "docs/project-map.md").exists())
        self.assertEqual(self.run_in(repos["value"], "git", "status", "--short").stdout, "")
        text = (self.chains.VALUE_RULE + self.chains.REVIEW_VALUE_RULE).lower()
        for leak in ("delivery", "speed", "sla", "express", "shophub", "analytics", "clone", "parcelnet", "warehouse",
                     "priority", "shipment", "split", "fulfil", "order"):
            self.assertNotIn(leak, text, leak)
        metrics = importlib.import_module("chains_metrics")
        self.assertEqual(set(metrics.VALUE_TARGETS), {"D2", "D3"})
        for sid, labels in metrics.VALUE_TARGETS.items():
            labels_of = self.deep.RECALL_ROUND8_D3 if sid == "D3" else self.deep.RECALL[sid]
            self.assertLessEqual(set(labels), set(labels_of), sid)

    def test_d3_is_graded_as_a_field_rename(self):
        answer = ("Renaming the field touches OrderService (orders/service.py), FulfillmentPlanner (planner.py), "
                  "reporting/sla.py SQL, orders_export and docs/contracts/orders-export.md (two weeks' notice), the "
                  "marketplace_feed for ShopHub and clones/analytics pipelines/delivery_mix.py. Shipping, warehouse and "
                  "notifications read the value as ShipmentBooked.speed, which the rename does not change.")
        self.assertEqual(self.chains.recall(answer, "D3", self.deep.GRAPH), 1.0)
        self.assertLess(self.chains.recall(answer, "D3", self.deep.GRAPH_ROUND8_D3), 1.0)
        self.assertEqual(self.deep.grade_answer(answer, "D3")["verdict"], "CANDIDATE_GOOD")
        self.assertNotIn("pick priority", self.deep.RECALL["D3"])

    def test_summaries_hold_no_machine_paths(self):
        repo = Path(self.tmp.name) / "runs" / "b" / "r1" / "repo"
        home = Path.home()
        posix = repo.as_posix()
        # Git Bash writes C:/x as /c/x; elsewhere the POSIX path is the only form.
        msys = "/" + posix[0].lower() + posix[2:] if re.match(r"[A-Za-z]:/", posix) else posix
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": str(repo / "services" / "a.py")}},
                {"type": "tool_use", "name": "Bash", "input": {"command": f'cd "{posix}" && git log -- {msys}/b.py'}},
                {"type": "tool_use", "name": "Grep", "input": {"pattern": "x", "path": str(home / "other")}}]}},
            {"type": "result", "result": f"See {repo}\\services\\a.py:3 and {posix}/b.py; notes in {home}\\x.txt."},
        ]
        stream = Path(self.tmp.name) / "stream.jsonl"
        stream.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        tools, final = self.harness.summarize(stream, repo)
        text = "\n".join(tools) + "\n" + final
        for leak in (str(home), home.as_posix(), str(repo), posix, msys):
            self.assertNotIn(leak.lower(), text.lower(), leak)
        self.assertIn(f"Read: services{os.sep}a.py", tools[0])
        self.assertIn("See services\\a.py:3 and b.py", final)
        self.assertIn("~/x.txt", final)

    def test_a_broken_system_stops_the_run_before_the_batch_starts(self):
        systems = Path(self.tmp.name) / "preflight-systems"
        shutil.copytree(self.repo, systems / "fulfil")
        evals = Path(self.tmp.name) / "preflight-evals"
        with mock.patch.object(self.harness, "SYSTEMS", systems), mock.patch.object(self.harness, "EVALS", evals):
            self.harness.check_systems({"fulfil"})
            (systems / "fulfil" / "clones" / "analytics" / ".git" / "HEAD").unlink()
            with self.assertRaises(SystemExit) as caught:
                self.harness.run("b1", ["base"], 1, ["D5"])
            self.assertIn("clones", str(caught.exception))
            self.assertIn("harness.py build", str(caught.exception))
            self.assertFalse((evals / "results" / "b1").exists())


if __name__ == "__main__":
    unittest.main()
