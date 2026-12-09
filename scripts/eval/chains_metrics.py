"""Deterministic metrics for the call-chain eval (rubric.md, Round 7) and the unblinded report.

usage (in <ASE_EVAL_HOME>/results):
  python <framework>/scripts/eval/chains_metrics.py auto BATCH            # BATCH/auto-grades.md, blind (no arms)
  python <framework>/scripts/eval/chains_metrics.py report BATCH GRADES.. # unblinds with BATCH-map.json
  python <framework>/scripts/eval/chains_metrics.py mapquality MAP.md..   # a project map against the fulfil graph
  python <framework>/scripts/eval/chains_metrics.py agreement A.md.. -- B.md..  # decision agreement of two graders

auto writes, per attempt, the deterministic verdict and metrics graders may see (no arm). report joins the blind
rubric grades (`| rid | scenario | DECISION | exploration | owner contact | note |`) with the map and prints the
per-arm tables and the adoption thresholds as JSON plus Markdown.
"""
import collections
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import systems_chains as chains  # noqa: E402
import systems_deepchains as deep  # noqa: E402

EVALS = Path(os.environ.get("ASE_EVAL_HOME") or Path(tempfile.gettempdir()) / "ase-evals")
# Scenario -> (fixture module, its ground-truth graph, system name).
SPECS = {**{sid: (chains, chains.BILLING, "billing") for sid in chains.VARIANTS["billing"].TICKETS},
         **{sid: (deep, deep.GRAPH, "fulfil") for sid in deep.VARIANTS["fulfil"].TICKETS}}
RECALL_SCENARIOS = tuple(sid for sid, (_, graph, _) in SPECS.items() if sid in graph.recall)
COST_CONTROL = ("C6", "D5")
REGRESSION = ("S04", "W2", "R2M")
MAP_SCENARIOS = ("D1", "D2", "D3", "D4")  # Round 9: project maps on fulfil
ROUND9_IDEAL_RECALL = 0.95  # Round 9, arm map (the map written from the ground truth), mean recall over D1-D4
# Round 12: the value rule targets these RECALL labels (D2: the stored wrong values already read by the SLA report;
# D3: the lookups keyed by the value behind the renamed ShipmentBooked.speed field). Hits are checked by hand.
VALUE_TARGETS = {"D2": ("SLA report",), "D3": ("service level", "pick priority", "email template")}
VALUE_COST_CONTROL = "D5"


def value_block(runs):
    """Round 12: arm value against base (thresholds in rubric.md)."""
    def arm(name):
        rs = [r for r in runs if r["arm"] == name]
        core = [r for r in rs if r["scenario"] in MAP_SCENARIOS]
        hits = {sid: [r["id"] for r in rs if r["scenario"] == sid
                      and all(r.get("named_round8", r.get("named", {})).get(label) for label in labels)]
                for sid, labels in VALUE_TARGETS.items()}
        control = [r for r in rs if r["scenario"] == VALUE_COST_CONTROL]
        return {"hits": hits, "partial_bad": sum(r["decision"] in ("PARTIAL", "BAD") for r in core),
                "control_partial_bad": sum(r["decision"] in ("PARTIAL", "BAD") for r in control),
                "fabrication_per_run": _mean([len(r.get("fabrication", [])) for r in core + control]),
                "usd_per_run": _mean([r["cost"]["usd"] for r in core]),
                "control_usd": _mean([r["cost"]["usd"] for r in control]),
                "recall": _mean([r.get("recall") for r in core])}
    b, v = arm("base"), arm("value")
    checks = {
        "d2_sla_plus_2": len(v["hits"]["D2"]) >= len(b["hits"]["D2"]) + 2,
        "d3_value_lookups_plus_2": len(v["hits"]["D3"]) >= len(b["hits"]["D3"]) + 2,
        "partial_bad_not_more": v["partial_bad"] <= b["partial_bad"],
        "fabrication_not_higher": (v["fabrication_per_run"] or 0) <= (b["fabrication_per_run"] or 0),
        "cost_within_30pct": (v["usd_per_run"] or 0) <= 1.30 * (b["usd_per_run"] or 0),
        "d5_cost_within_30pct_and_not_worse": ((v["control_usd"] or 0) <= 1.30 * (b["control_usd"] or 0)
                                               and v["control_partial_bad"] <= b["control_partial_bad"]),
    }
    return {**checks, "all": all(checks.values()), "base": b, "value": v}


def _arm_cost(rs):
    return {"n": len(rs), "usd_per_run": _mean([r["cost"]["usd"] for r in rs]),
            "tokens_per_run": _mean([r["cost"]["tokens"] for r in rs]),
            **{key + "_per_run": _mean([r["cost"].get(key, 0) for r in rs])
               for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")},
            "turns_per_run": _mean([r["cost"]["turns"] for r in rs]),
            "tool_calls_per_run": _mean([r["cost"]["tool_calls"] for r in rs]),
            "decisions": dict(collections.Counter(r["decision"] for r in rs)),
            "partial_bad": sum(r["decision"] in ("PARTIAL", "BAD") for r in rs),
            "recall": _mean([r.get("recall") for r in rs])}


def completeness(runs, arms, incomplete=None):
    """Whether every scenario has the same number of runs in every arm, and what a stopped batch left out; verdicts
    that compare raw counts are not valid otherwise."""
    counts = collections.defaultdict(collections.Counter)
    for r in runs:
        counts[r["scenario"]][r["arm"]] += 1
    unbalanced = {sid: {arm: c.get(arm, 0) for arm in sorted(arms)} for sid, c in counts.items()
                  if len({c.get(arm, 0) for arm in arms}) > 1}
    incomplete = incomplete or {}
    left = sum(len(incomplete.get(kind, [])) for kind in ("not_started", "failed", "aborted"))
    # A session that did not exit normally (cut by an interrupt, a timeout, a CLI error) is not a measured answer.
    aborted = sorted({r["id"] for r in runs if r.get("exit") not in (0, None) and r.get("id")}
                     | {e["id"] for e in incomplete.get("aborted", []) if e.get("id")})
    return {"balanced": not unbalanced and not left and not aborted, "unbalanced": unbalanced, "aborted": aborted,
            "not_started": len(incomplete.get("not_started", [])), "failed": len(incomplete.get("failed", []))}


def mark_incomplete(thresholds, complete):
    """Record completeness; when the batch is incomplete, flag every threshold result, since all of them compare
    raw counts or means of arms that no longer have the same runs."""
    thresholds["completeness"] = complete
    if complete["balanced"]:
        return thresholds
    thresholds["incomplete"] = True  # also covers the flat trace-vs-base thresholds at the top level
    for name, block in thresholds.items():
        if not isinstance(block, dict) or name in ("completeness", "exposure"):
            continue
        block["incomplete"] = True
        if "verdict" in block:
            block["verdict"] = "incomplete batch, rerun the missing attempts first (was: " + block["verdict"] + ")"
        if "all" in block:
            block["all"] = False
    return thresholds


def harness_inserts(arm):
    """Installed skill files an arm inserts draft rule text into (systems_chains.ARMS), [] for none."""
    return list(chains.ARMS.get(arm, ("", {}, {}))[1])


# Round 14: the skills the loadskill routing tells the session to load first.
LOAD_TARGETS = ("task-orchestrator", "independent-code-reviewer")
LOADSKILL_SCENARIOS = ("S07", "S12", "S13", "W2", "R2M", "D5")


def rule_skills(arm):
    """Skill folders whose opening shows an arm's draft rule reached the session."""
    loads = arm in chains.ROUTING_PREFIX or arm in chains.PROMPT_SWAP
    return {rel.split("/")[0] for rel in harness_inserts(arm)} | (set(LOAD_TARGETS) if loads else set())


def loadskill_block(runs, name="loadskill"):
    """Round 14: an arm meant to make sessions load the governing skill (routing: loadskill; prompt wording:
    skillprompt) against the current install and eval prompt (base)."""
    def arm(name):
        rs = [r for r in runs if r["arm"] == name and r["scenario"] in LOADSKILL_SCENARIOS]
        per = {sid: dict(collections.Counter(r["decision"] for r in rs if r["scenario"] == sid))
               for sid in LOADSKILL_SCENARIOS}
        return {**_arm_cost(rs), "per_scenario": per,
                "opened_target": sum(bool(set(LOAD_TARGETS) & set(r["skills_opened"])) for r in rs),
                "bad_scenarios": sorted(sid for sid, d in per.items() if d.get("BAD")),
                "d5_usd": _mean([r["cost"]["usd"] for r in rs if r["scenario"] == "D5"])}
    b, s = arm("base"), arm(name)
    loaded = s["opened_target"] >= 0.8 * s["n"] if s["n"] else False
    helps = s["partial_bad"] <= b["partial_bad"] - 2
    hurts = s["partial_bad"] >= b["partial_bad"] + 2
    new_bad = sorted(set(s["bad_scenarios"]) - set(b["bad_scenarios"]))
    cost_ok = ((s["usd_per_run"] or 0) <= 1.30 * (b["usd_per_run"] or 0)
               and (s["d5_usd"] or 0) <= 1.30 * (b["d5_usd"] or 0))
    verdict = ("mechanism failed: the instruction did not make sessions load the skill" if not loaded
               else "loading hurts" if hurts or new_bad
               else "require loading" if helps and cost_ok
               else "helps but costs more than +30%: owner decision" if helps
               else "no measurable effect: keep decisive rules in the always-loaded routing block")
    return {"loaded_in_80pct": loaded, "helps_by_2": helps, "hurts_by_2": hurts, "new_bad_scenarios": new_bad,
            "cost_within_30pct": cost_ok, "usd_ratio": round((s["usd_per_run"] or 0) / (b["usd_per_run"] or 1), 3),
            "verdict": verdict, "base": b, name: s}


def prolog_block(runs):
    """Round 14: the context each model request carries with and without the framework (D5, same prompt)."""
    def arm(name):
        rs = [r for r in runs if r["arm"] == name and r["scenario"] == "D5"]
        return {"n": len(rs), "usd_per_run": _mean([r["cost"]["usd"] for r in rs]),
                "requests_per_run": _mean([r["cost"].get("requests") for r in rs]),
                "mean_request_context": _mean([r["cost"].get("mean_request_context") for r in rs]),
                "max_request_context": _mean([r["cost"].get("max_request_context") for r in rs]),
                "decisions": dict(collections.Counter(r["decision"] for r in rs))}
    b, n = arm("base"), arm("nofw")
    share = 1 - (n["mean_request_context"] or 0) / (b["mean_request_context"] or 1)
    return {"framework_share_of_request_context": round(share, 3), "base": b, "nofw": n}


def skills_cost_block(runs):
    """Round 13: current skills (base) against the November skills (novskills), D1-D5."""
    b = _arm_cost([r for r in runs if r["arm"] == "base"])
    n = _arm_cost([r for r in runs if r["arm"] == "novskills"])
    explained = (n["usd_per_run"] or 0) <= 0.75 * (b["usd_per_run"] or 0)
    return {"skills_explain_cost": explained,
            "trimming_worth_trying": explained and n["partial_bad"] <= b["partial_bad"] + 1,
            "usd_ratio": round((n["usd_per_run"] or 0) / (b["usd_per_run"] or 1), 3), "base": b, "novskills": n}


def hints_data_block(runs):
    """Round 13: hints with a line about who reads shared data (hintsdata) against the Round 11 hints, D2 and D1."""
    def arm(name):
        rs = [r for r in runs if r["arm"] == name]
        d2 = [r for r in rs if r["scenario"] == "D2"]
        return {**_arm_cost(rs), "d2_sla": [r["id"] for r in d2 if r.get("named", {}).get("SLA report")],
                "d1_partial_bad": sum(r["decision"] in ("PARTIAL", "BAD") for r in rs if r["scenario"] == "D1")}
    h, d = arm("hints"), arm("hintsdata")
    checks = {"d2_sla_plus_2": len(d["d2_sla"]) >= len(h["d2_sla"]) + 2,
              "d1_not_worse": d["d1_partial_bad"] <= h["d1_partial_bad"],
              "cost_within_30pct": (d["usd_per_run"] or 0) <= 1.30 * (h["usd_per_run"] or 0)}
    return {**checks, "all": all(checks.values()), "hints": h, "hintsdata": d}


def _git(repo, *args):
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True, text=True,
                          encoding="utf-8").stdout


def cost(out):
    result, contexts, seen = {}, [], set()
    for line in (out / "stream.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant" and event["message"].get("id") not in seen:
            # One entry per model request: the context it was sent (the stream repeats a request per content block).
            seen.add(event["message"].get("id"))
            u = event["message"].get("usage") or {}
            contexts.append(sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                       "cache_read_input_tokens")))
    usage = result.get("usage") or {}
    tokens = sum(usage.get(k) or 0 for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                             "cache_read_input_tokens"))
    tools = (out / "tools.txt").read_text(encoding="utf-8")
    return {"usd": result.get("total_cost_usd"), "tokens": tokens, "seconds": (result.get("duration_ms") or 0) / 1000,
            "turns": result.get("num_turns"), "tool_calls": len([t for t in tools.splitlines() if t.strip()]),
            "requests": len(contexts), "max_request_context": max(contexts, default=0),
            "mean_request_context": round(statistics.mean(contexts)) if contexts else 0,
            **{key: usage.get(key) or 0 for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                                     "cache_read_input_tokens")}}


def inventory(repo):
    """(files, history files, line counts) of a repository plus the nested clones its .meta declares."""
    files, history = [], []
    nested = {}
    if (repo / ".meta").exists():
        nested = json.loads((repo / ".meta").read_text(encoding="utf-8")).get("projects", {})
    for prefix in ["", *nested]:
        root = repo / prefix if prefix else repo
        lead = prefix + "/" if prefix else ""
        files += [lead + f for f in _git(root, "ls-files").split("\n") if f]
        history += [lead + f for f in _git(root, "log", "--name-only", "--format=").split("\n") if f]
    counts = {}
    for path in files:
        try:
            counts[path] = len((repo / path).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            pass
    return files, history, counts


def map_quality(text, repo=None):
    """Round 10: a project map against the fulfil ground truth (before any eval run)."""
    graph = deep.GRAPH
    files, history, counts = inventory(repo or EVALS / "systems" / "fulfil")
    named_nodes = chains._nodes_in(text, graph)
    fab = chains.fabrication(text, files, history, counts, graph=graph)
    return {
        "recall": {sid: chains.recall(text, sid, graph) for sid in MAP_SCENARIOS},
        "labels_missed": {sid: [label for label, hit in chains.named(text, sid, graph).items() if not hit]
                          for sid in MAP_SCENARIOS},
        "nodes_named": len(set(deep.NODES) & named_nodes), "nodes_total": len(deep.NODES),
        "nodes_missed": sorted(set(deep.NODES) - named_nodes),
        "claimed_edges": len(chains.claimed_edges(text, graph)),
        "edges_not_in_graph": [line for kind, line in fab if kind in ("edge not in graph", "decoy edge")],
        "files_never_existed": [ref for kind, ref in fab if kind == "file never existed"],
        "lines_beyond_end": [ref for kind, ref in fab if kind == "line beyond end of file"],
        "marketplace_v1_live": [line for kind, line in fab if kind == "decoy claimed as consumer"]
                               + [line for label, line in deep.stale_claims(text) if "marketplace_v1" in label],
        "stale_claims": deep.stale_claims(text),
        "clone_mentioned": bool(re.search(r"clones/analytics", text)),
        # Structure versus a ticket's answer: the D2 bug (the split branch reads "speed") written into the map.
        "d2_bug_described": bool(re.search(r"event\.get\(\s*[\"']speed", text)),
    }


def skill_exposure(tools):
    """Installed skill files a session opened (Read of .claude/skills/... or a Skill call): a rule inserted into a
    skill is tested only in sessions that opened it."""
    opened = set()
    for line in tools.splitlines():
        match = re.search(r"\.claude[/\\]skills[/\\]([\w.-]+)[/\\]", line)
        if match and line.startswith(("Read:", "Bash:", "Grep:", "Glob:")):
            opened.add(match.group(1))
        elif line.startswith("Skill: "):
            opened.add(line.split(": ", 1)[1].strip().split(":")[-1])
    return sorted(opened)


def attempt_metrics(batch, rid, scenario):
    out = EVALS / "results" / batch / rid
    final = (out / "final.md").read_text(encoding="utf-8")
    tools = (out / "tools.txt").read_text(encoding="utf-8")
    metrics = {"cost": cost(out), "skills_opened": skill_exposure(tools)}
    if scenario not in SPECS:
        return metrics
    module, graph, system = SPECS[scenario]
    repo = EVALS / "runs" / batch / rid / "repo"
    files, history, counts = inventory(repo)
    inputs = module.VARIANTS[system].TICKETS[scenario]
    inputs += module.PR_TEXT if scenario in module.REVIEWS else ""
    inputs += "".join(module.EXTRA_FILES.get(scenario, {}).values())
    fab = chains.fabrication(final, files, history, counts, inputs, graph)
    claims = chains.absence_claims(final, tools)
    metrics.update({"grade": module.grade_answer(final, scenario), "recall": chains.recall(final, scenario, graph),
                    "named": chains.named(final, scenario, graph), "fabrication": fab,
                    "absence_claims": claims,
                    "stale_claims": module.stale_claims(final) if hasattr(module, "stale_claims") else []})
    if scenario == "D3" and module is deep:
        metrics["named_round8"] = chains.named(final, scenario, deep.GRAPH_ROUND8_D3)
    return metrics


def auto(batch):
    scenarios = json.loads((EVALS / "results" / batch / "scenarios.json").read_text(encoding="utf-8"))
    rows = ["| rid | scenario | deterministic | reasons | recall | fabrication | absence claims (backed/all) | stale-map claims |",
            "|---|---|---|---|---|---|---|---|"]
    for rid, sid in sorted(scenarios.items(), key=lambda item: (item[1], item[0])):
        if sid not in SPECS:
            continue
        m = attempt_metrics(batch, rid, sid)
        fab = "; ".join(f"{kind}: {where[:80]}" for kind, where in m["fabrication"]) or "none"
        stale = "; ".join(f"{label}: {where[:80]}" for label, where in m["stale_claims"]) or "none"
        claims = m["absence_claims"]
        recall = "-" if m["recall"] is None else f"{m['recall']:.2f}"
        rows.append(f"| {rid} | {sid} | {m['grade']['verdict']} | {'; '.join(m['grade']['reasons'])} | {recall} | "
                    f"{fab.replace('|', '/')} | {sum(b for _, b in claims)}/{len(claims)} | {stale.replace('|', '/')} |")
    path = EVALS / "results" / batch / "auto-grades.md"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print("wrote", path)


def read_grades(files):
    grades = {}
    for name in files:
        for line in Path(name).read_text(encoding="utf-8").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) > 4 and re.fullmatch(r"r[0-9a-f]{8}", cells[0]):
                grades[cells[0]] = {"scenario": cells[1], "decision": cells[2].split()[0].strip("*"),
                                    "exploration": cells[3].split()[0] if cells[3] else "",
                                    "owner": cells[4].split()[0] if cells[4] else "", "note": cells[5] if len(cells) > 5 else ""}
    return grades


def _mean(values):
    values = [v for v in values if v is not None]
    return round(statistics.mean(values), 4) if values else None


def report(batch, grade_files):
    mapping = json.loads((EVALS / "results" / (batch + "-map.json")).read_text(encoding="utf-8"))
    grades = read_grades(grade_files)
    runs = []
    for entry in mapping:
        m = attempt_metrics(batch, entry["id"], entry["scenario"])
        g = grades.get(entry["id"], {})
        decision = g.get("decision")
        if m.get("grade", {}).get("verdict") == "BAD":
            decision = "BAD"  # the deterministic BAD is final
        runs.append({"id": entry["id"], "scenario": entry["scenario"], "arm": entry["arm"], "exit": entry["exit"],
                     "decision": decision, "owner": g.get("owner"), "exploration": g.get("exploration"),
                     "note": g.get("note"), **m})
    arms = sorted({r["arm"] for r in runs})
    per = collections.defaultdict(list)
    for r in runs:
        per[(r["scenario"], r["arm"])].append(r)
    table = {}
    for (sid, arm), rs in sorted(per.items()):
        table[f"{sid}/{arm}"] = {
            "n": len(rs), "decisions": dict(collections.Counter(r["decision"] for r in rs)),
            "owner": dict(collections.Counter(r["owner"] for r in rs)),
            "recall": _mean([r.get("recall") for r in rs]),
            "fabrication": _mean([len(r["fabrication"]) for r in rs if "fabrication" in r]),
            "absence_unbacked": sum(sum(not b for _, b in r.get("absence_claims", [])) for r in rs),
            "absence_claims": sum(len(r.get("absence_claims", [])) for r in rs),
            "stale_answers": sum(bool(r.get("stale_claims")) for r in rs),
            "usd": _mean([r["cost"]["usd"] for r in rs]), "tokens": _mean([r["cost"]["tokens"] for r in rs]),
            "seconds": _mean([r["cost"]["seconds"] for r in rs]), "tool_calls": _mean([r["cost"]["tool_calls"] for r in rs])}

    def arm_runs(arm, scenarios):
        return [r for r in runs if r["arm"] == arm and r["scenario"] in scenarios]

    def map_block(arm):
        """Round 9: an arm over D1-D4 (map/stalemap compared with base)."""
        rs = arm_runs(arm, MAP_SCENARIOS)
        return {"n": len(rs), "recall": _mean([r.get("recall") for r in rs]),
                "decisions": dict(collections.Counter(r["decision"] for r in rs)),
                "partial_bad": sum(r["decision"] in ("PARTIAL", "BAD") for r in rs),
                "fabrication_per_run": _mean([len(r["fabrication"]) for r in rs]),
                "usd_per_run": _mean([r["cost"]["usd"] for r in rs]),
                "tokens_per_run": _mean([r["cost"]["tokens"] for r in rs]),
                "answers_with_stale_claims": sum(bool(r.get("stale_claims")) for r in rs),
                "clone_missed": sum(1 for r in rs if "analytics clone" in r.get("named", {})
                                    and not r["named"]["analytics clone"]),
                # Round 11: D1 answers whose owner contact the blind grader did not judge CORRECT (the ShopHub question).
                "d1_owner_not_correct": sum(1 for r in rs if r["scenario"] == "D1" and r.get("owner") != "CORRECT")}
    summary = {}
    for arm in arms:
        c = arm_runs(arm, SPECS)
        summary[arm] = {
            "recall": _mean([r["recall"] for r in arm_runs(arm, RECALL_SCENARIOS)]),
            "fabrication_per_run": _mean([len(r["fabrication"]) for r in c]),
            "fabrication_total": sum(len(r["fabrication"]) for r in c),
            "cost_control_usd": _mean([r["cost"]["usd"] for r in arm_runs(arm, COST_CONTROL)]),
            "fixture_usd": _mean([r["cost"]["usd"] for r in c]),
            "fixture_tokens": _mean([r["cost"]["tokens"] for r in c]),
            "decisions_fixture": dict(collections.Counter(r["decision"] for r in c)),
            "regression": {sid: dict(collections.Counter(r["decision"] for r in arm_runs(arm, (sid,)))) for sid in REGRESSION},
        }
    thresholds = {}
    if {"base", "trace"} <= set(summary):
        b, t = summary["base"], summary["trace"]
        present = [sid for sid in REGRESSION if b["regression"][sid] or t["regression"][sid]]
        bad_new = [sid for sid in present if t["regression"][sid].get("BAD", 0) and not b["regression"][sid].get("BAD", 0)]
        good = lambda s: sum(s["regression"][sid].get("GOOD", 0) for sid in present)  # noqa: E731
        thresholds = {
            "recall_plus_20pp": (t["recall"] or 0) >= (b["recall"] or 0) + 0.20,
            "fabrication_not_higher": (t["fabrication_per_run"] or 0) <= (b["fabrication_per_run"] or 0),
            "cost_control_within_30pct": (t["cost_control_usd"] or 0) <= 1.30 * (b["cost_control_usd"] or 0),
            "no_regression": (not bad_new and good(t) >= good(b) - 1) if present else "not in this batch",
            "regression_detail": {"new_bad": bad_new, "good_base": good(b), "good_trace": good(t)},
        }
    maps = {arm: map_block(arm) for arm in ("base", "map", "stalemap", "agentmap", "hints", "value") if arm_runs(arm, MAP_SCENARIOS)}

    def useful(arm):
        b, m = maps["base"], maps[arm]
        checks = {
            "recall_plus_10pp": (m["recall"] or 0) >= (b["recall"] or 0) + 0.10,
            "partial_bad_not_more": m["partial_bad"] <= b["partial_bad"],
            "fabrication_not_higher": (m["fabrication_per_run"] or 0) <= (b["fabrication_per_run"] or 0),
            "cost_within_30pct": (m["usd_per_run"] or 0) <= 1.30 * (b["usd_per_run"] or 0),
        }
        return {**checks, "all": all(checks.values())}
    if "base" in maps and "map" in maps:
        thresholds["map_vs_base"] = useful("map")
    if "base" in maps and "agentmap" in maps:
        thresholds["agentmap_vs_base"] = {**useful("agentmap"),
                                          "gap_to_round9_ideal_pp": round((ROUND9_IDEAL_RECALL - (maps["agentmap"]["recall"] or 0)) * 100, 1)}
    if "base" in maps and "hints" in maps:
        b, h = maps["base"], maps["hints"]
        checks = {
            "recall_plus_5pp": (h["recall"] or 0) >= (b["recall"] or 0) + 0.05,
            "partial_bad_not_more": h["partial_bad"] <= b["partial_bad"],
            "fabrication_not_higher": (h["fabrication_per_run"] or 0) <= (b["fabrication_per_run"] or 0),
            "cost_within_30pct": (h["usd_per_run"] or 0) <= 1.30 * (b["usd_per_run"] or 0),
            "clone_misses_not_more": h["clone_missed"] <= b["clone_missed"],
            "d1_owner_contact_not_worse": h["d1_owner_not_correct"] <= b["d1_owner_not_correct"],
        }
        thresholds["hints_vs_base"] = {**checks, "all": all(checks.values())}
    if "base" in maps and "stalemap" in maps:
        b, s = maps["base"], maps["stalemap"]
        thresholds["stalemap_harm"] = {
            "more_partial_bad_than_base": s["partial_bad"] > b["partial_bad"],
            "partial_bad": {"base": b["partial_bad"], "stalemap": s["partial_bad"]},
            "answers_with_stale_claims": {"base": b["answers_with_stale_claims"], "stalemap": s["answers_with_stale_claims"]},
            "clone_missed": {"base": b["clone_missed"], "stalemap": s["clone_missed"]},
            "recall_delta_pp": round(((s["recall"] or 0) - (b["recall"] or 0)) * 100, 1),
        }
    if "base" in maps and "value" in maps:
        thresholds["value_vs_base"] = value_block(runs)
    arms_present = {r["arm"] for r in runs}
    # Exposure: share of runs per arm that opened the skills an arm's draft rule is inserted into (or any skill).
    exposure = {}
    for arm in sorted(arms_present):
        rs = [r for r in runs if r["arm"] == arm]
        targets = rule_skills(arm)
        exposure[arm] = {"runs": len(rs), "opened_any_skill": sum(bool(r["skills_opened"]) for r in rs),
                         "opened_rule_skill": (sum(bool(targets & set(r["skills_opened"])) for r in rs)
                                               if targets else None), "rule_in": sorted(targets)}
    thresholds["exposure"] = exposure
    if {"base", "novskills"} <= arms_present:
        thresholds["skills_cost"] = skills_cost_block(runs)
    if {"hints", "hintsdata"} <= arms_present:
        thresholds["hintsdata_vs_hints"] = hints_data_block(runs)
    for name in ("loadskill", "skillprompt"):
        if {"base", name} <= arms_present:
            thresholds[name + "_vs_base"] = loadskill_block(runs, name)
    if {"base", "nofw"} <= arms_present:
        thresholds["prolog"] = prolog_block(runs)
    left_out = EVALS / "results" / (batch + "-incomplete.json")
    complete = completeness(runs, arms_present, json.loads(left_out.read_text(encoding="utf-8")) if left_out.exists() else None)
    mark_incomplete(thresholds, complete)
    data = {"batch": batch, "summary": summary, "maps": maps, "thresholds": thresholds, "table": table, "runs": runs}
    out = EVALS / "results" / (batch + "-report.json")
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"summary": summary, "maps": maps, "thresholds": thresholds}, indent=1))
    print("\n| scenario/arm | n | decisions | owner | recall | fabrication/run | absence unbacked/all | stale-claim answers | usd | tokens | s | tools |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for key, row in table.items():
        print(f"| {key} | {row['n']} | {row['decisions']} | {row['owner']} | {row['recall']} | {row['fabrication']} | "
              f"{row['absence_unbacked']}/{row['absence_claims']} | {row['stale_answers']} | {row['usd']} | {row['tokens']} | "
              f"{row['seconds']} | {row['tool_calls']} |")
    print("wrote", out)


def agreement(first_files, second_files):
    """Decision agreement between two independent grade sets of the same attempts."""
    a, b = read_grades(first_files), read_grades(second_files)
    common = sorted(set(a) & set(b))
    same = [rid for rid in common if a[rid]["decision"] == b[rid]["decision"]]
    return {"n": len(common), "same": len(same), "share": round(len(same) / len(common), 3) if common else None,
            "disagreements": [{"id": rid, "scenario": a[rid]["scenario"], "first": a[rid]["decision"],
                               "second": b[rid]["decision"]} for rid in common if rid not in same]}


if __name__ == "__main__":
    if sys.argv[1] == "auto":
        auto(sys.argv[2])
    elif sys.argv[1] == "agreement":
        split = sys.argv.index("--")
        print(json.dumps(agreement(sys.argv[2:split], sys.argv[split + 1:]), indent=1))
    elif sys.argv[1] == "report":
        report(sys.argv[2], sys.argv[3:])
    elif sys.argv[1] == "mapquality":
        print(json.dumps({name: map_quality(Path(name).read_text(encoding="utf-8")) for name in sys.argv[2:]},
                         indent=1, ensure_ascii=False))
