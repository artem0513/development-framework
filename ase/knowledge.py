"""Dated project knowledge. Append history; never infer present truth or authority."""
from datetime import datetime
import json
import re
from urllib.parse import parse_qsl, urlsplit
import uuid

from .continuity import _strings, _text
from .store import now
from .state import append_event, read_record, text, transaction, write_record


SIMILAR_CLAIMS = 5


def _reference(value):
    text(value, "source reference", limit=2048)
    parsed = urlsplit(value)
    credential_key = re.compile(r"(?i)(?:^|[-_])(?:token|secret|password|authorization|credential|signature|api[-_]?key)(?:$|[-_])|^sig$")
    if parsed.username is not None or any(credential_key.search(key) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("Source references must not contain credentials")
    return value


class Knowledge:
    def __init__(self, store):
        self.store = store

    def record(self, payload):
        allowed = {"topic", "statement", "observed_at", "source_refs", "task_id", "repository", "repository_revision", "supersedes", "kind", "scope"}
        if not isinstance(payload, dict) or set(payload) - allowed:
            raise ValueError("Unknown knowledge fields; allowed: " + ", ".join(sorted(allowed)))
        value = dict(payload)
        for key in ("topic", "statement", "observed_at"):
            _text(value.get(key), key)
        if len(value["topic"]) > 200 or len(value["statement"]) > 4000 or len(value["observed_at"]) > 80:
            raise ValueError("Use a concise topic, statement and observed_at")
        observed = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        if observed.tzinfo is None:
            raise ValueError("observed_at requires a timezone-aware date")
        refs = _strings(value.get("source_refs"), "source_refs")
        if not refs or len(refs) > 20 or any(len(ref) > 2048 for ref in refs):
            raise ValueError("Knowledge needs 1 to20 concise source references")
        for ref in refs:
            _reference(ref)
        metadata = self._new_metadata(value)
        task_id = value.get("task_id")
        if task_id is not None:
            _text(task_id, "task_id")
            self.store.task(task_id)
        repository, repository_revision = value.get("repository"), value.get("repository_revision")
        if repository is not None or repository_revision is not None:
            _reference(repository)
            if not isinstance(repository_revision, str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", repository_revision):
                raise ValueError("Repository observations require a full commit SHA")
        predecessor = value.get("supersedes")
        if predecessor is not None and (type(predecessor) is not int or predecessor <= 0):
            raise ValueError("supersedes must identify a prior claim")
        db = self.store.db
        with transaction(db):
            if predecessor is not None:
                previous = db.execute("SELECT * FROM knowledge_claims WHERE id=?", (predecessor,)).fetchone()
                if previous is None or previous["topic"] != value["topic"]:
                    raise ValueError("Superseded claim must exist in the same project and topic")
                previous_metadata = self._metadata(predecessor)
                if previous_metadata and previous_metadata["workspace_id"] != self.store.workspace_id:
                    raise ValueError("Superseded claim belongs to another workspace; explicit cross-workspace authority is required")
                if db.execute("SELECT 1 FROM knowledge_claims WHERE supersedes=?", (predecessor,)).fetchone():
                    raise ValueError("Claim already superseded; query and reconcile newer history")
                if observed < datetime.fromisoformat(previous["observed_at"]):
                    raise ValueError("Superseding observation cannot predate its predecessor")
            row = db.execute("INSERT INTO knowledge_claims(topic,statement,observed_at,source_refs,task_id,repository,repository_revision,supersedes,created) VALUES(?,?,?,?,?,?,?,?,?)", (
                value["topic"], value["statement"], observed.isoformat(), json.dumps(refs), task_id, repository, repository_revision, predecessor, now()))
            claim_id = row.lastrowid
            write_record(db, "knowledge_claim", str(claim_id), metadata, expected_revision=0)
            from .memory.reverify import stamp_note
            stamp_note(db, "claim:" + str(claim_id))
            self._event("knowledge_claim", {"claim_id": claim_id, "metadata": metadata, "supersedes": predecessor})
        claim = next(claim for claim in self.query(value["topic"])["claims"] if claim["id"] == claim_id)
        return {**claim, **metadata}

    def _event(self, kind, payload):
        append_event(self.store.db, "knowledge:" + str(uuid.uuid4()), kind, None,
                     {"workspace_id": self.store.workspace_id, **payload})

    def _scope(self, scope):
        allowed = {"project_id", "workspace_id", "paths"}
        if not isinstance(scope, dict) or set(scope) - allowed:
            raise ValueError("Unknown knowledge scope fields; allowed: " + ", ".join(sorted(allowed)))
        for key in ("project_id", "workspace_id"):
            if key in scope and scope[key] != getattr(self.store, key):
                raise ValueError("Knowledge scope belongs to another project or workspace")
        result = {"project_id": self.store.project_id, "workspace_id": self.store.workspace_id, **scope}
        if "paths" in result:
            result["paths"] = _strings(result["paths"], "paths")
            for item in result["paths"]:
                text(item, "paths", limit=2048)
                self._local_path("local:" + item)
        return result

    def _new_metadata(self, value):
        return {"kind": text(value.get("kind", "fact"), "kind", limit=80), "scope": self._scope(value.get("scope", {})),
                "workspace_id": self.store.workspace_id}

    def _metadata(self, claim_id):
        return read_record(self.store.db, "knowledge_claim", str(claim_id))["payload"]

    def _local_path(self, locator):
        from .project_local import is_private_path
        if not locator.startswith("local:") or not locator[6:]:
            raise ValueError("File source requires a local: reference")
        if is_private_path(locator[6:]):
            raise ValueError("Private project-local state is not a knowledge source")
        path = (self.store.repo / locator[6:]).resolve()
        if not path.is_relative_to(self.store.repo):
            raise ValueError("Local source is outside the selected workspace")
        if is_private_path(path.relative_to(self.store.repo)):
            raise ValueError("Private project-local state is not a knowledge source")
        return path

    def _local_paths(self, refs):
        paths = set()
        for ref in refs:
            if ref.startswith("local:"):
                try:
                    paths.add(self._local_path(ref))
                except (OSError, ValueError):
                    # Legacy out-of-scope links remain historical
                    # references; they cannot expand a read scope.
                    continue
        return paths

    def query(self, topic=None):
        if topic is not None:
            _text(topic, "topic")
        where, args = (" WHERE k.topic=?", (topic,)) if topic is not None else ("", ())
        rows = self.store.db.execute("SELECT k.*, (SELECT id FROM knowledge_claims WHERE supersedes=k.id) AS superseded_by FROM knowledge_claims k" + where + " ORDER BY k.id", args).fetchall()
        claims = []
        for row in rows:
            claim = dict(row)
            claim["source_refs"] = json.loads(claim["source_refs"])
            claims.append(claim)
        return {"repository": str(self.store.repo), "claims": claims,
                "authority": "Historical recorded claims only; verify current code and user authority before acting"}

    def about(self, resources, task_id=None):
        scope, found = self._local_paths("local:" + name for name in resources), []
        near = scope.union(*(path.parents for path in scope))
        overlaps = lambda paths: paths & near or any(scope.intersection(path.parents) for path in paths)
        for claim in reversed(self.query()["claims"]):
            metadata = self._metadata(claim["id"]) or {}
            if (claim["superseded_by"] is not None or metadata.get("kind") == "task_summary"
                    or metadata.get("workspace_id", self.store.workspace_id) != self.store.workspace_id):
                continue
            paths = self._local_paths([*("local:" + name for name in metadata.get("scope", {}).get("paths", [])),
                                       *(ref.split("#", 1)[0] for ref in claim["source_refs"])])
            if overlaps(paths):
                found.append((2 * (metadata.get("kind") != "user_decision"), not paths & scope,
                              claim["observed_at"][:10] + " " + claim["topic"] + ": " + claim["statement"]))
        for row in self.store.db.execute("SELECT key,payload,updated FROM runtime_records WHERE kind='task' ORDER BY updated DESC"):
            contract = json.loads(row["payload"])["contract"]
            paths = self._local_paths("local:" + name for name in contract["scope"].get("resources", []))
            if row["key"] != task_id and overlaps(paths):
                found.extend((1, not paths & scope, row["updated"][:10] + " task " + row["key"] + ": " + unknown["statement"]
                              + " -> " + str(unknown["resolution"])) for unknown in contract.get("unknowns", [])
                             if unknown.get("resolution") and unknown.get("status", "UNRESOLVED") != "UNRESOLVED")
        lines = [row[2] for row in sorted(found, key=lambda row: row[:2])]
        rest = len(lines) - SIMILAR_CLAIMS
        return lines[:SIMILAR_CLAIMS] + (["and " + str(rest) + " more: `ase knowledge-query`, `ase restore TASK` for a "
                                          "task's answers"] if rest > 0 else [])

    def search(self, topic=None):
        found = self.query(topic)
        if topic is not None and found["claims"]:
            return found
        claims = [claim for claim in self.query()["claims"] if (self._metadata(claim["id"]) or {}).get("kind") != "task_summary"]
        if topic is None:
            return {**found, "claims": claims}
        words = set(re.findall(r"\w{3,}", topic.casefold()))
        current = [claim for claim in claims if claim["superseded_by"] is None]
        ranked = sorted(((sum(word in (claim["topic"] + " " + claim["statement"]).casefold() for word in words), claim)
                         for claim in current), key=lambda row: (-row[0], -row[1]["id"]))
        return {**found, "searched": len(current), "similar": [claim for hits, claim in ranked if hits][:SIMILAR_CLAIMS],
                "note": "No claim has exactly this topic; `similar` holds current claims that share words with it"}

    def lint(self):
        claims = self.query()["claims"]
        findings, topics = [], {}
        for claim in claims:
            if claim["superseded_by"] is None:
                topics.setdefault(claim["topic"], []).append(claim["id"])
            for ref in claim["source_refs"]:
                if ref.startswith("local:"):
                    path = (self.store.repo / ref[6:]).resolve()
                    if not path.is_relative_to(self.store.repo):
                        findings.append({"kind": "out_of_scope_reference", "claim_id": claim["id"], "reference": ref})
                    elif not path.is_file():
                        findings.append({"kind": "missing_local_reference", "claim_id": claim["id"], "reference": ref})
        for topic, ids in topics.items():
            if len(ids) > 1:
                findings.append({"kind": "parallel_claims", "topic": topic, "claim_ids": ids,
                                 "meaning": "Review unsuperseded claims; coexistence does not prove a semantic contradiction"})
        return {"status": "UNCONFIGURED" if not claims else "REVIEW_NEEDED" if findings else "NO_STRUCTURAL_FINDINGS", "findings": findings,
                "semantic_validation": False, "limitation": "Local link structure only; external sources not fetched and current truth not inferred"}
