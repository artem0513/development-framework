---
name: task-discovery
description: "Use when task-relevant environment, sources, local knowledge freshness, tools, skills or independent backend capabilities need inspection."
---

# Task discovery

For configured root work, assess complexity from actual requirements, changes
and risks under [original-lead passes](../task-orchestrator/references/lead-critical-passes.md).
Default uncertainty to nontrivial. An explicit current mechanical exemption
needs source/check evidence and independent challenge; low effort is insufficient.

For comparisons, dependencies or potential blockers, read relevant [evidence decisions](../task-orchestrator/references/evidence-decisions.md). Establish target/reference authority; distinguish metadata, usable access, required data and consumer behavior. Bound negative claims to inspected scope and name the required outcome/concrete failed check for each blocker. Use the brief only when it helps keep material facts current.

Before implementation, check the assignment for obvious gaps, restore fresh relevant project/meeting context and read applicable local instructions. Start with named resources. Expand only for a material dependency, task-relevant uncertainty or scoped colleague/project-example search; record the relationship and remaining uninspected dependencies. Reading a location does not adopt it or authorize product changes, installations or external effects.

For compact review, trace material behavior through its actual callers and dependencies. When the reviewer needs the complete method or surrounding code to judge a change, declare the specific file in `scope.dependencies` with `required: true`, the related source in `from` when known, a concrete reason, and `blocking_stage_ids` when the need is stage-specific. The packet keeps those files whole within its existing limits. Lexical caller matches are leads for this investigation.

Do not turn a missing prompt detail into the first owner question. Start with provided artifacts and fresh task-relevant project/meeting context; when needed, actually try the smallest safe authorized read-only environment/source check. An available tool or a planned probe is not an executed observation. Scope probes to the named target and intended account; do not guess credentials, expand privileges or run an environment-wide scan.

Before asking the owner about a retrievable fact, use [answer investigation](references/answer-investigation.md): inspect relevant authorized code/contracts, Git/history, logs/traces, read-only data or related repositories as the question requires. Distinguish observations, the hypothesis about intended behavior and the recommended solution. Continue discriminating checks while actual new information or a credible lead can resolve the uncertainty; there is no default pass count or invented time/cost budget. Respect explicit existing limits. Stop on enough evidence, no useful lead, unavailable required access, an owner-only decision or the user's stop. Code alone does not establish business intent, and every source category need not be visited.

Before proposing implementation, search for similar work in the authorized project by default, including relevant shared packages and sibling microservices. Follow the [project examples](references/project-patterns.md) workflow. Record one outcome: a source-backed example and intended reuse; no suitable example within the inspected scope; or search skipped by the user's explicit instruction. An example sets the form, not what new code computes: reuse a query that answers the new code's question or extend it as its siblings do; fetching more to filter it is not reuse unless siblings that ask the same question do that or the set is already loaded in this flow; a sibling that needs the whole set (a list to show) is no model for a narrower question (whether a match exists, a single item). An unavailable external example does not replace this local search. A known, current, suitable example can satisfy the search without an exhaustive scan.

If the user explicitly says not to use templates/examples or not to search for analogues, skip deliberate example search and reuse for that task, including cached pattern retrieval and delegated searches. Continue necessary target/dependency inspection and applicable mandatory rules. Apply this choice before retrieving example records from memory; do not turn a task-specific opt-out into the next task's default.

Retrieve project context and relevant source-backed knowledge before rescanning. Check source versions and current observations: Git commit alone does not cover dirty/untracked bytes, external settings or non-Git workspaces. Refresh affected records and their transitive dependents; retain historical provenance and explicit unknowns. Memory is local to this computer and project identity, with no automatic cloud synchronization.

Read skill metadata and local resources first, loading bodies/references only for the active step. Choose one leading workflow plus applicable domain tools. For financial analysis or document production use domain capabilities and the corresponding acceptance profile; software checks apply to actual code/config changes. Do not install packages merely to enlarge the catalog.

Record a capability manifest separating executable/tool presence, usable version, permission, structured output, resource access and an actual independent session. Unknown is unavailable until probed. For Codex, Claude and Copilot use their local adapters where authorized. Protocol fixtures and native role files do not prove live execution. Missing independent verification remains an explicit limitation; an optional missing integration does not disable usable local CLI operations.

For task-relevant service authentication, inspect only safe `ase credentials list` metadata and the [credential access workflow](../task-orchestrator/references/local-credentials.md). Match the exact approved origin and intended account; a stored profile or recipe is not proof of live authentication. Do not scan credential files or provider homes for secrets. Resolve supported CLI configuration yourself within existing scope; unresolved account/environment ambiguity or required human interaction is a material blocker.

Check native subagent availability, permission and current capacity separately from formal Runner verification. When independent ready work can benefit, read task-orchestrator's [parallel work](../task-orchestrator/references/parallel-work.md), map prerequisites and ownership, and refresh the ready set as results arrive. Missing optional native delegation selects serial work; it does not by itself block the task.

Re-evaluate understanding and gaps after discovery and each material answer. Report inspected evidence, reuse, remaining uncertainty and actual limitations; refresh only affected assumptions and dependent evidence. Map explicit gaps to affected known stages and their dependents; ambiguous mappings stay conservative. Independent approved work can continue. Use task-intake's material-blocker rule for remaining owner decisions; do not turn routine technical taste into an approval request.
