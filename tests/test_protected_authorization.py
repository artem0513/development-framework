"""v2 protected-file authorization: exact paths, bound to the current source and contract.

Replaces the v1 receipt tests that went with the retired v1 engine. The authorization is recorded
through the public CLI (`ase task authorize-protected`); the gate is evaluated in process.
"""
import hashlib
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from ase.__main__ import main
from ase.gates import GateService, source_snapshot
from ase.state import read_record
from ase.store import Store
from ase.tasks import TaskService
from ase.workflow import WorkflowController
from test_task_contract_v2 import contract


def link_folder(target, link):
    """A junction on Windows, which needs no extra privilege; a symbolic link elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class ProtectedAuthorizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-protected-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo, self.home = root / "work", root / "state"
        self.repo.mkdir()
        (self.repo / "guide.md").write_text("old content")
        for args in (("init", "-b", "feature/protected"), ("config", "user.email", "test@example.invalid"),
                     ("config", "user.name", "Protected test"), ("add", "."), ("commit", "-m", "baseline")):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.store = Store(self.repo, self.home)
        self.addCleanup(self.store.close)
        c = contract("guarded")
        c["profile"] = "software"
        TaskService(self.store).create(c)
        task = TaskService(self.store).snapshot("guarded")
        WorkflowController(self.store, runner=None)._save("baseline", "guarded", source_snapshot(self.store, task["contract"], task_id="guarded"))

    def change(self, path="AGENTS.md", text="User-authorized instruction\n"):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--repo", str(self.repo), "--home", str(self.home), *args])
        return code, json.loads(out.getvalue())

    def authorize(self, *paths):
        code, result = self.cli("task", "authorize-protected", "guarded", "--reason", "User explicitly requested these files",
                                "--user-message-ref", "chat:protected", *[v for p in paths for v in ("--path", p)])
        self.assertEqual(code, 0, result)
        return result

    def protected_reasons(self):
        return [r for r in GateService(self.store).gate("guarded")["reasons"] if r.startswith("Unauthorized protected file changes")]

    def test_exact_authorization_clears_only_the_named_file(self):
        self.change()
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: AGENTS.md"])
        receipt = self.authorize("AGENTS.md")
        self.assertEqual(receipt["paths"], ["AGENTS.md"])
        self.assertEqual(read_record(self.store.db, "protected_approval", "guarded")["payload"]["paths"], ["AGENTS.md"])
        self.assertEqual(self.protected_reasons(), [])

    def test_verification_starts_no_session_before_the_owner_allowed_the_file(self):
        tasks = TaskService(self.store)
        task = tasks.snapshot("guarded")
        stages = [stage["id"] for stage in task["contract"]["stages"]]
        task = tasks.revise("guarded", {**task["contract"], "unknowns": [], "stages": [
            {**stage, "unknown_ids": []} for stage in task["contract"]["stages"]]}, expected_revision=task["revision"])
        task = tasks.propose("guarded", {"summary": "Change", "stage_ids": stages}, expected_revision=task["revision"])
        tasks.approve("guarded", proposal_hash=task["proposal_hash"], user_message_ref="test:approved", approved_stage_ids=stages)
        controller = WorkflowController(self.store, runner=None)
        self.change()
        with mock.patch("ase.review.service._build_backend_chains", side_effect=RuntimeError("sessions follow")), \
                mock.patch("ase.review.service._refuse_early"):
            for stage in (None, stages[0]):
                with self.assertRaisesRegex(ValueError, "AGENTS.md. No session was started.*`ase task authorize-protected guarded --path"):
                    controller.verify("guarded", stage)
            self.authorize("AGENTS.md")
            for stage in (None, stages[0]):
                with self.assertRaisesRegex(RuntimeError, "sessions follow"):
                    controller.verify("guarded", stage)

    def test_source_change_after_authorization_stales_it(self):
        self.change()
        self.authorize("AGENTS.md")
        self.change("guide.md", "new source revision")
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: AGENTS.md"])

    def test_an_update_of_the_framework_keeps_the_owners_approvals_until_the_project_changes(self):
        def reasons():
            return [reason for reason in GateService(self.store).gate("guarded")["reasons"]
                    if reason.startswith("Unauthorized protected") or reason.startswith("HIGH risk")]

        tasks = TaskService(self.store)
        task = tasks.snapshot("guarded")
        tasks.revise("guarded", {**task["contract"], "risk": "HIGH"}, expected_revision=task["revision"])
        self.change()
        self.assertEqual(len(reasons()), 2)
        self.authorize("AGENTS.md")
        code, result = self.cli("task", "approve-high-risk", "guarded", "--reason", "Reviewed the risk",
                                "--user-message-ref", "chat:high-risk")
        self.assertEqual(code, 0, result)
        self.assertEqual(reasons(), [])
        with mock.patch("ase.runtime_policy.policy_fingerprint", return_value="b" * 64):
            self.assertEqual(reasons(), [])
            self.change("guide.md", "new source revision")
            self.assertEqual(len(reasons()), 2)

    def test_exact_scope_leaves_other_protections(self):
        self.change()
        self.change(".github/workflows/new.yml", "on: push\n")
        self.authorize("AGENTS.md")
        reasons = self.protected_reasons()
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn(".github/workflows/new.yml", reasons[0])
        self.assertNotIn("AGENTS.md", reasons[0])

    def test_paths_outside_the_repository_are_refused(self):
        self.change()
        for path in ("../AGENTS.md", "/AGENTS.md", "C:/AGENTS.md"):
            with self.subTest(path=path):
                code, result = self.cli("task", "authorize-protected", "guarded", "--path", path,
                                        "--reason", "explicit user authorization", "--user-message-ref", "chat:protected")
                self.assertEqual((code, result["status"]), (3, "BLOCKED"), result)
        self.assertIsNone(read_record(self.store.db, "protected_approval", "guarded")["payload"])


class NonSoftwareProtectedTests:
    """A document task has no repository snapshot; its protected files are observed on their own."""
    git = True

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ase-protected-doc-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo, self.home = root / "work", root / "state"
        self.repo.mkdir()
        self.write("guide.md", "old content")
        self.write("AGENTS.md", "Project rules\n")
        self.write("src/app.py", "print('app')\n")
        self.write(".agents/skills/local/SKILL.md", "skill\n")
        if self.git:
            self.write(".gitignore", ".agents/cache/\n")
            for args in (("init", "-b", "feature/document"), ("config", "user.email", "test@example.invalid"),
                         ("config", "user.name", "Protected test"), ("add", "."), ("commit", "-m", "baseline")):
                subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.store = Store(self.repo, self.home)
        self.addCleanup(self.store.close)
        TaskService(self.store).create(contract("guarded"))
        self.record_baseline()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def snapshot(self):
        return source_snapshot(self.store, TaskService(self.store).snapshot("guarded")["contract"], task_id="guarded")

    def record_baseline(self, **drop):
        baseline = self.snapshot()
        for key in drop:
            baseline.pop(key)
        WorkflowController(self.store, runner=None)._save("baseline", "guarded", baseline)

    def protected_reasons(self):
        return [r for r in GateService(self.store).gate("guarded")["reasons"] if r.startswith("Unauthorized protected file changes")]

    def authorize(self, *paths):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--repo", str(self.repo), "--home", str(self.home), "task", "authorize-protected", "guarded",
                         "--reason", "User explicitly requested these files", "--user-message-ref", "chat:protected",
                         *[v for p in paths for v in ("--path", p)]])
        self.assertEqual(code, 0, out.getvalue())

    def test_baseline_records_only_the_protected_files(self):
        baseline = read_record(self.store.db, "baseline", "guarded")["payload"]
        self.assertEqual(sorted(baseline["protected_files"]), [".agents/skills/local/SKILL.md", "AGENTS.md"])
        self.assertEqual(sorted(baseline["files"]), ["guide.md"])

    def test_protected_edit_and_addition_reject_until_authorized(self):
        self.write("AGENTS.md", "Changed rules\n")
        self.write(".github/workflows/new.yml", "on: push\n")
        reasons = self.protected_reasons()
        self.assertEqual(len(reasons), 1, reasons)
        self.assertEqual(sorted(reasons[0].split(": ", 1)[1].split(", ")), [".github/workflows/new.yml", "AGENTS.md"])
        self.authorize("AGENTS.md")
        reasons = self.protected_reasons()
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn(".github/workflows/new.yml", reasons[0])
        self.assertNotIn("AGENTS.md", reasons[0])

    def test_deleting_a_protected_file_rejects(self):
        (self.repo / "AGENTS.md").unlink()
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: AGENTS.md"])

    def test_authorization_binds_the_protected_content(self):
        self.write("AGENTS.md", "Changed rules\n")
        self.authorize("AGENTS.md")
        self.assertEqual(self.protected_reasons(), [])
        self.write("AGENTS.md", "Changed again after the authorization\n")
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: AGENTS.md"])

    def test_declared_source_edit_after_authorization_stales_it(self):
        self.write("AGENTS.md", "Changed rules\n")
        self.authorize("AGENTS.md")
        self.write("guide.md", "new source revision")
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: AGENTS.md"])

    def test_other_files_leave_the_fingerprint_unchanged(self):
        before = self.snapshot()["fingerprint"]
        self.write("src/app.py", "print('changed')\n")
        self.write("notes/new.md", "unrelated\n")
        self.write(".agents/skills/local/__pycache__/helper.cpython-311.pyc", "bytecode")
        self.write(".devframework/local/cache.json", "{}")
        self.assertEqual(self.snapshot()["fingerprint"], before)
        self.assertEqual(self.protected_reasons(), [])

    def test_protected_edit_changes_the_fingerprint(self):
        before = self.snapshot()["fingerprint"]
        self.write(".agents/skills/local/SKILL.md", "changed skill\n")
        self.assertNotEqual(self.snapshot()["fingerprint"], before)

    def test_pattern_added_after_the_baseline_has_no_before_state(self):
        self.write("docs/shared.md", "shared\n")
        self.record_baseline()
        self.write(".devframework/protected-paths.txt", "docs/\n")
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: .devframework/protected-paths.txt"])
        self.write("docs/shared.md", "changed\n")
        self.assertEqual(self.protected_reasons(), ["Unauthorized protected file changes: .devframework/protected-paths.txt"])

    def test_private_state_is_never_observed(self):
        from ase import gates
        self.write(".devframework/local/cache.json", "{}")
        self.write("settings.json", "{}")
        self.assertEqual(sorted(gates._protected_files(self.repo.resolve(), ["*.json"])), ["settings.json"])

    def test_a_linked_protected_folder_stops_the_snapshot(self):
        outside = self.repo.parent / "shared-agents"
        shutil.copytree(self.repo / ".agents", outside)
        shutil.rmtree(self.repo / ".agents")
        link_folder(outside, self.repo / ".agents")
        # Git for Windows lists the files behind a junction; elsewhere the folder link itself is found.
        with self.assertRaisesRegex(ValueError, "^(Directory/broken symlink needs explicit verification support: .agents"
                                                "|Source escapes repository: .agents/skills/local/SKILL.md)$"):
            self.snapshot()

    def test_a_link_into_private_state_stops_the_snapshot(self):
        self.write(".devframework/local/cache.json", "{}")
        link_folder(self.repo / ".devframework" / "local", self.repo / ".agents" / "state")
        with self.assertRaisesRegex(ValueError, "^(Directory/broken symlink needs explicit verification support: .agents/state"
                                                "|Private project-local state cannot be source through an alias)$"):
            self.snapshot()

    def test_a_hardlinked_protected_file_stops_the_snapshot(self):
        os.link(self.repo / "AGENTS.md", self.repo / "notes.md")
        with self.assertRaisesRegex(ValueError, "^Hardlinked source cannot be fingerprinted or included in packets$"):
            self.snapshot()

    def test_links_and_folders_outside_the_protected_paths_are_not_inputs(self):
        target = self.repo.parent / "docs-target"
        target.mkdir()
        link_folder(target, self.repo / "linked-docs")
        os.link(self.repo / "src" / "app.py", self.repo / "src" / "copy.py")
        self.assertEqual(sorted(self.snapshot()["protected_files"]), [".agents/skills/local/SKILL.md", "AGENTS.md"])

    def test_a_file_link_out_of_the_workspace_stops_the_snapshot(self):
        outside = self.repo.parent / "outside-rules.md"
        outside.write_text("outside\n")
        (self.repo / "AGENTS.md").unlink()
        try:
            (self.repo / "AGENTS.md").symlink_to(outside)
        except OSError as error:
            self.skipTest("file symbolic links unavailable: " + type(error).__name__)
        with self.assertRaisesRegex(ValueError, "^Source escapes repository: AGENTS.md$"):
            self.snapshot()

    def test_a_file_link_records_its_target_and_the_content(self):
        from ase import gates
        rules = self.repo.resolve() / "AGENTS.md"
        with mock.patch.object(gates, "_linked", lambda path: path == rules), \
                mock.patch.object(gates.os, "readlink", return_value="docs/rules.md"):
            files = gates._protected_files(self.repo.resolve(), ["AGENTS.md"])
        self.assertEqual(files, {"AGENTS.md": "link:docs/rules.md:" + hashlib.sha256(rules.read_bytes()).hexdigest()})

    def test_a_baseline_without_the_record_is_not_compared(self):
        self.record_baseline(protected_files=True, protected_patterns=True)
        self.write("AGENTS.md", "Changed rules\n")
        self.assertEqual(self.protected_reasons(), [])


class GitWorkspaceProtectedTests(NonSoftwareProtectedTests, unittest.TestCase):
    def test_ignored_files_are_not_observed(self):
        before = self.snapshot()
        self.write(".agents/cache/state.json", "{}")
        after = self.snapshot()
        self.assertEqual(after["protected_files"], before["protected_files"])
        self.assertEqual(self.protected_reasons(), [])

    def test_tracked_bytecode_is_observed_as_the_repository_snapshot_does(self):
        self.write(".agents/skills/local/__pycache__/kept.cpython-311.pyc", "tracked bytecode")
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", "."], check=True, capture_output=True)
        self.assertIn(".agents/skills/local/__pycache__/kept.cpython-311.pyc", self.snapshot()["protected_files"])

    def test_a_folder_link_git_lists_as_one_entry_stops_the_snapshot(self):
        from ase import gates
        outside = self.repo.parent / "shared-agents"
        shutil.copytree(self.repo / ".agents", outside)
        shutil.rmtree(self.repo / ".agents")
        link_folder(outside, self.repo / ".agents")
        with mock.patch("ase.inspection.safe_git_bytes", return_value=b".agents\0AGENTS.md\0guide.md\0"):
            with self.assertRaisesRegex(ValueError, "^Directory/broken symlink needs explicit verification support: .agents$"):
                gates._protected_files(self.repo.resolve(), [".agents/*", "AGENTS.md"])

    def test_a_submodule_in_a_protected_path_stops_the_snapshot(self):
        from ase import gates
        commit = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True,
                                capture_output=True, text=True).stdout.strip()
        (self.repo / "vendor" / "lib").mkdir(parents=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--add", "--cacheinfo", "160000," + commit + ",vendor/lib"],
                       check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "^Git submodule/directory source requires separate verified project: vendor/lib$"):
            gates._protected_files(self.repo.resolve(), ["vendor/*"])
        self.assertEqual(sorted(gates._protected_files(self.repo.resolve(), ["AGENTS.md", "docs/*"])), ["AGENTS.md"])

    def test_another_repository_in_a_protected_path_stops_the_snapshot(self):
        cloned = self.repo / ".agents" / "skills" / "cloned"
        cloned.mkdir(parents=True)
        (cloned / "SKILL.md").write_text("cloned skill\n")
        subprocess.run(["git", "-C", str(cloned), "init"], check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "^Git submodule/directory source requires separate verified project: "
                                                ".agents/skills/cloned/$"):
            self.snapshot()


class PlainWorkspaceProtectedTests(NonSoftwareProtectedTests, unittest.TestCase):
    git = False

    def test_walk_reads_exact_names_and_only_the_folders_before_a_wildcard(self):
        from ase import gates
        self.write("deep/tree/file.txt", "unrelated\n")
        outside = self.repo.parent / "outside"
        outside.mkdir()
        (outside / "rules.md").write_text("outside the workspace\n")
        seen = []
        original = Path.iterdir

        def iterdir(path):
            seen.append(path.relative_to(self.repo.resolve()).as_posix())
            return original(path)

        with mock.patch.object(Path, "iterdir", iterdir):
            files = gates._protected_files(self.repo.resolve(), ["AGENTS.md", ".agents/*", "../outside/*", "/abs/*"])
        self.assertEqual(sorted(files), [".agents/skills/local/SKILL.md", "AGENTS.md"])
        self.assertEqual(sorted(seen), [".agents", ".agents/skills", ".agents/skills/local"])

    def test_a_linked_folder_below_a_protected_folder_stops_the_snapshot(self):
        from ase import gates
        target = self.repo.parent / "linked-target"
        target.mkdir()
        link_folder(target, self.repo / ".agents" / "linked")
        with self.assertRaisesRegex(ValueError, "^Directory/broken symlink needs explicit verification support: .agents/linked$"):
            gates._protected_files(self.repo.resolve(), [".agents/*"])

    def test_a_linked_folder_a_wildcard_reaches_stops_the_snapshot(self):
        from ase import gates
        target = self.repo.parent / "docs-target"
        target.mkdir()
        (target / "hidden.md").write_text("behind the link\n")
        link_folder(target, self.repo / "linked-docs")
        with self.assertRaisesRegex(ValueError, "^Directory/broken symlink needs explicit verification support: linked-docs$"):
            gates._protected_files(self.repo.resolve(), ["*.md"])

    def test_a_linked_folder_on_an_exact_name_path_stops_the_snapshot(self):
        from ase import gates
        target = self.repo.parent / "config-target"
        target.mkdir()
        (target / "config.toml").write_text("x = 1\n")
        (self.repo / ".devframework").mkdir(exist_ok=True)
        link_folder(target, self.repo / ".devframework" / "linked")
        with self.assertRaisesRegex(ValueError, "^Directory/broken symlink needs explicit verification support: .devframework/linked$"):
            gates._protected_files(self.repo.resolve(), [".devframework/linked/config.toml"])

    def test_a_wildcard_at_the_start_walks_the_whole_workspace(self):
        from ase import gates
        files = gates._protected_files(self.repo.resolve(), ["*.md"])
        self.assertEqual(sorted(files), [".agents/skills/local/SKILL.md", "AGENTS.md", "guide.md"])

    def test_untracked_bytecode_is_not_an_input_even_when_named_exactly(self):
        from ase import gates
        self.write(".agents/x/__pycache__/m.cpython-311.pyc", "bytecode")
        name = ".agents/x/__pycache__/m.cpython-311.pyc"
        self.assertNotIn(name, gates._protected_files(self.repo.resolve(), [name, "AGENTS.md"]))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes are POSIX only")
    def test_a_pipe_in_a_protected_folder_is_not_read(self):
        from ase import gates
        pipe = self.repo / ".agents" / "pipe"
        if self.git:
            # Git stages only files and links: a tracked file replaced by a pipe is still listed.
            self.write(".agents/pipe", "file first\n")
            subprocess.run(["git", "-C", str(self.repo), "add", "-f", "."], check=True, capture_output=True)
            pipe.unlink()
        os.mkfifo(pipe)

        def release():
            # A read of the pipe would block; a writer ends it so the test fails instead of hanging.
            try:
                os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass

        timer = threading.Timer(5, release)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertNotIn(".agents/pipe", gates._protected_files(self.repo.resolve(), [".agents/*"]))

    @unittest.skipIf(os.name == "nt", "Windows has no executable bit")
    def test_the_executable_bit_is_observed(self):
        before = self.snapshot()["protected_files"]["AGENTS.md"]
        (self.repo / "AGENTS.md").chmod(0o755)
        self.assertEqual(self.snapshot()["protected_files"]["AGENTS.md"], before + ":x")

    def test_inventory_limit(self):
        from ase import gates
        with mock.patch.object(gates, "PROTECTED_INVENTORY_LIMIT", 2):
            with self.assertRaisesRegex(ValueError, "Protected path inventory exceeds limit"):
                gates._protected_files(self.repo.resolve(), ["*"])


if __name__ == "__main__":
    unittest.main()
