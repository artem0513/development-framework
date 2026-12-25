"""Functional module boundaries and independently runnable regression suites.

This catalogue is developer tooling, not the task acceptance/evidence gate.
Run ``python -B -m ase.modules`` or ``python -B -m ase.modules memory --test``.
While iterating, ``python -B -m ase.modules --affected FILE... --test --parallel 4`` runs, in parallel
groups, the suites of the modules owning those files or any file that imports them (also inside a
function), every module declared to depend on those, and each test file that imports a changed file;
run the full suite before push.
"""
import argparse
import ast
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parent.parent
# Tests and scripts import files of these folders by bare name: they put the folders on sys.path.
BARE_IMPORT_FOLDERS = ('tests', 'scripts', 'scripts/eval')
# Scripts are also loaded by path (spec_from_file_location, a subprocess). Test file names in strings are mostly
# fixtures or lists such as SERIAL_TEST_FILES, so those are not followed.
PATH_LOADED_FOLDERS = ('scripts', 'scripts/eval')
# The CLI started from a shell command line or through the installed launcher.
CLI_COMMAND = re.compile(r'(?:^|[\s"\'])-m\s+ase(?:\s|$)|ase\.ps1')


@dataclass(frozen=True)
class Module:
    name: str
    responsibility: str
    sources: tuple[str, ...]
    tests: tuple[str, ...]
    depends_on: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()


def _module(name, responsibility, sources, tests, depends=(), skills=()):
    return Module(name, responsibility, tuple('ase/'+p for p in sources.split()),
        tuple('test_'+p+'.py' for p in tests.split()), tuple(depends), tuple(skills))


MODULES = (
    _module('storage', 'Local project identity, SQLite schema and transaction unit of work.',
        'store.py state.py projects.py project_local.py native_paths.py timezones.py',
        'state schema_v5 projects project_local project_local_state timezones'),
    _module('tasks', 'Versioned commands/queries, original scope, approval and obligations.',
        'tasks.py', 'task_contract_v2 task_effects audit_authority scope_audit partial_progress mixed_profiles', ('storage', 'backends'), ('task-intake',)),
    _module('discovery', 'Relevant sources, existing examples, capabilities and blocker investigation.',
        'discovery.py source_coverage.py binary_formats.py inspection.py repositories.py',
        'discovery binary_formats discovery_policy_freshness discovery_refresh_retention directory_sources inspection scoped_readiness progress_sources audit_source_evidence nested_repositories',
        ('storage','tasks'), ('task-discovery',)),
    _module('test-design', 'Bot-owned test design from requirements, project patterns and domain skills; no automatic generator.',
        'testing/adequacy.py testing/bugfix.py', 'production_reasoning_scenarios reasoning_rule_evaluation adequacy_policy test_adequacy execution_evidence bugfix_evidence native_bugfix_evidence', ('tasks','discovery','backends','implementation'), ('task-orchestrator','quality-gate')),
    _module('implementation', 'Persist/apply scoped edits with before-image and crash reconciliation.',
        'edit_application.py local_edit_intent.py candidate_capture.py',
        'edit_application local_edit_authority local_edit_inventory local_edit_recovery candidate_capture candidate_capture_recovery audit_candidate_authority binary_asset_recovery',
        ('storage','tasks','backends')),
    _module('testing', 'Execute approved checks, capture logs and actual test counts.',
        'testing/__init__.py testing/execution.py', 'bun_counts command_log_paths secret_execution ci_runner',
        ('storage','tasks','discovery','execution')),
    _module('review', 'Run independent acceptance and review sessions against current evidence.',
        'review/__init__.py review/service.py review/schema.py review/blind.py review/examples.py review/hunks.py review/justification.py review/justification_sessions.py review/tracing.py review/ablation.py review/complexity.py review/existing_code.py review/comments.py usage.py findings.py ci_check.py prompts.py report_md.py finish.py quick.py', 'stage_history revision_history audit_prerequisite usage findings ci_check agent_hooks readiness_hooks second_look report_md eval_suite replica_eval_fixture scope_eval_fixture helper_eval_fixture chain_eval_fixture deepchain_eval_fixture placement_eval_fixture screens_eval_fixture backtest_eval finish review_schema quick blind_review change_justification backend_fallback comment_prohibition simplification existing_code',
        ('tasks','evidence','backends','test-design'), ('independent-ac-verifier','independent-code-reviewer')),
    _module('lead-review', 'Original-main-bot whole-task critiques, approved requirements and capture recovery.',
        'lead_review.py lead_inputs.py', 'lead_review lead_review_crash lead_review_integration lead_inputs lead_inventory',
        ('storage','tasks','backends','discovery'), ('task-orchestrator','quality-gate')),
    _module('evidence', 'Current proof/coverage, blocker evidence, policy and deterministic gate.',
        'evidence/__init__.py evidence/packets.py evidence/compact.py evidence/impact.py evidence/check_inputs.py evidence/representation.py evidence/dotnet_packages.py evidence/guarded_additions.py evidence/efcore_schema.py evidence/arm_resources.py gates.py obligations.py remote_work.py workspace_state.py profiles.py action_evidence.py runtime_policy.py model_limits.py framework.py',
        'obligations remote_work action_packet_evidence change_impact context_transport review_packet model_limits packet_baseline_reads gate_regression profiles runtime_policy runtime_boundaries protected_authorization dotnet_package_approval guarded_additions framework_update binary_asset_recovery',
        ('storage','tasks','discovery','backends','test-design','implementation'), ('quality-gate',)),
    _module('memory', 'Dated knowledge, dependency freshness, alternatives and durable task context.',
        'knowledge.py continuity.py memory/__init__.py memory/context.py memory/conflicts.py memory/reverify.py',
        'knowledge knowledge_refresh knowledge_conflicts knowledge_scope_isolation continuity context_modules',
        ('storage','tasks'), ('project-context-manager',)),
    _module('reporting', 'Append-only work history, atomic closure and effective dated meeting projections.',
        'journal.py memory/repository.py memory/reports.py', 'journal report_projection',
        ('storage','tasks','memory'), ('time-reporter',)),
    _module('delegation', 'Native-worker registry, prerequisite DAG, exact attempts and sealed results.',
        'delegations.py delegation_artifacts.py', 'delegations delegation_artifacts delegation_crash delegation_integration',
        ('storage','tasks','evidence')),
    _module('recovery', 'Progress-based stopping, diagnostic leads and durable effect reconciliation.',
        'recovery.py operations.py', 'progress_recovery stopping stopping_operations operation_alias_gate operation_reconciliation operations process_ownership audit_recovery_identity',
        ('storage','tasks')),
    _module('execution', 'Approved command/access effects, ownership and operation observations.',
        'execution/__init__.py execution/actions.py execution/ports.py', 'access_revalidation', ('storage','tasks','recovery','access')),
    _module('backends', 'Codex/Claude/Copilot/DeepSeek/OpenAI-compatible adapters, process capture, protocol and receipts.',
        'adapters/__init__.py adapters/codex.py adapters/claude.py adapters/copilot.py adapters/deepseek.py '
        'adapters/deepseek_worker.py adapters/openai_compatible.py child_environment.py runner.py protocol.py',
        'adapter_security codex_adapter claude_adapter copilot_adapter deepseek_adapter runner', ('storage',)),
    _module('access', 'Encrypted local credential profiles and approved authenticated access.',
        'access.py credentials.py _http_worker.py', 'access credentials credential_cli credential_integration', ('storage','tasks')),
    _module('delivery', 'Publication fence, observed Git state, transfer and project installation.',
        'publishing.py transfer.py doctor.py hook_status.py', 'publishing_v2 publishing_observed_inputs transfer portable_install project_install project_local_install setup_project private_install ci_inspector public_content',
        ('storage','tasks','evidence','memory'), ('project-bootstrap','gh-fix-ci')),
    _module('coordination', 'CLI and workflow manager joining modules in the approved stage order.',
        '__init__.py __main__.py workflow.py modules.py coordinator.py', 'cli_v2 workflow_v2 workflow_scenarios module_boundaries reasoning_rule_installation coordinator_events binary_asset_recovery bugfix_evidence meeting_copilot',
        ('tasks','discovery','implementation','testing','review','reporting','delegation','recovery'), ('task-orchestrator','meeting-copilot')),
    # core.py holds shared runtime used by v2 (execute, redact, protected paths, test counts, command
    # validation) plus LocalRecords (time, decisions, session summaries, read-only v1 history). The v1
    # execution engine was retired; new v2 features go elsewhere, only shared helpers stay here.
    _module('legacy', 'Shared executable receipts/redaction/protected paths plus time/decision records and read-only v1 history.',
        'core.py', 'system', ('storage','backends')),
)


def get_module(name):
    for module in MODULES:
        if module.name == name:
            return module
    raise ValueError('Unknown module: '+name)


def test_files(name, *, root=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parent.parent
    paths = [root/'tests'/file for file in get_module(name).tests]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise ValueError('Module tests unavailable in this checkout: '+', '.join(missing))
    return sorted(set(paths))


def _python_files(root):
    """The runtime package, the top-level test files and the scripts they import."""
    files = list((root/'ase').rglob('*.py'))
    for folder in BARE_IMPORT_FOLDERS:
        files += (root/folder).glob('*.py')
    return sorted({p.relative_to(root).as_posix() for p in files if p.is_file()})


def _module_file(dotted, root, folders):
    parts = dotted.split('.')
    for folder in folders:
        base = root/folder if folder else root
        for candidate in (base.joinpath(*parts).with_suffix('.py'), base.joinpath(*parts, '__init__.py')):
            if candidate.is_file():
                return candidate.relative_to(root).as_posix()
    return None


def _imports(rel, root):
    """Repository files that loading `rel` loads: any import statement, also one inside a function, a module it
    starts as a process (`-m ase`, runpy, a shell command line or launcher) and a script it names by path
    (spec_from_file_location, a subprocess)."""
    try:
        tree = ast.parse((root/rel).read_text(encoding='utf-8-sig'), rel)
    except (OSError, SyntaxError, ValueError) as error:
        raise ValueError('Cannot read the imports of ' + rel + '; run the full suite') from error
    package = rel.removesuffix('.py').split('/')[:-1]
    names, constants, called = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            module = '.'.join([*base, *([node.module] if node.module else [])])
            names.add(module)
            names.update(module + '.' + alias.name for alias in node.names if alias.name != '*')
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            constants.add(node.value)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            called.add(node.id if isinstance(node, ast.Name) else node.attr)
    started = {c for c in constants if c == 'ase' or c.startswith('ase.')} if '-m' in constants or 'run_module' in called else set()
    if any(CLI_COMMAND.search(c) for c in constants):
        started.add('ase')
    names |= started
    folders = ('',) if rel.startswith('ase/') else ('', *BARE_IMPORT_FOLDERS)
    found = set()
    for name in names:
        if not name or name.startswith('.'):
            continue
        pieces = name.split('.')
        # Importing a.b.c first runs the package files a/__init__.py and a/b/__init__.py.
        for end in range(1, len(pieces) + 1):
            file = _module_file('.'.join(pieces[:end]), root, folders)
            if file:
                found.add(file)
        if file and name in started and file.endswith('/__init__.py') and (root/file).with_name('__main__.py').is_file():
            found.add(file.removesuffix('__init__.py') + '__main__.py')
        if not file and (pieces[0] == 'ase' or name.startswith('test_')):
            # A module or package deleted or renamed in this change still has importers under its old path. An
            # imported attribute (`from ase.tasks import name`) also lands here, as a path no file has: harmless.
            found.update((('/'.join(pieces) + '.py', '/'.join(pieces) + '/__init__.py') if pieces[0] == 'ase'
                          else ('tests/' + name + '.py',)))
    for constant in constants:
        if constant.endswith('.py'):
            file_name = constant.replace('\\', '/').rsplit('/', 1)[-1]
            found.update(folder + '/' + file_name for folder in PATH_LOADED_FOLDERS if (root/folder/file_name).is_file())
    if rel.startswith('ase/'):
        # A package's own files load only after its __init__.py and those of the packages above it.
        found.update(init for init in ('/'.join(package[:end]) + '/__init__.py' for end in range(1, len(package) + 1))
                     if (root/init).is_file())
    found.discard(rel)
    return found


def _importers(changed, root):
    """The changed files plus every file that imports one of them, directly or through other files."""
    users = {}
    for rel in _python_files(root):
        for used in _imports(rel, root):
            users.setdefault(used, set()).add(rel)
    reached, pending = set(changed), list(changed)
    while pending:
        for user in users.get(pending.pop(), ()):
            if user not in reached:
                reached.add(user)
                pending.append(user)
    return reached


def _selection(paths, root):
    normalized = {str(p).replace('\\', '/').removeprefix('./') for p in paths}
    changed_python = {p for p in normalized if p.endswith('.py')}
    reached = normalized | (_importers(changed_python, root) if changed_python else set())
    owners = {m.name for m in MODULES if reached & set(m.sources)
              or any(t in normalized for t in ('tests/' + name for name in m.tests))
              or any(p.startswith('skills/' + s + '/') for s in m.skills for p in normalized)}
    selected, grew = set(owners), True
    while grew:
        grew = False
        for m in MODULES:
            if m.name not in selected and selected & set(m.depends_on):
                selected.add(m.name)
                grew = True
    importing_tests = sorted(p for p in reached if p.startswith('tests/test_') and (root/p).is_file())
    return [m for m in MODULES if m.name in selected], importing_tests


def affected(paths, *, root=None):
    """Modules owning the given files or any file importing them, plus all declared dependents; tests and skills map by name."""
    return _selection(paths, Path(root) if root is not None else ROOT)[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', nargs='?')
    parser.add_argument('--test', action='store_true', help='Run this module\'s real unittest suite')
    parser.add_argument('--list-tests', action='store_true', help='List test files without executing them')
    parser.add_argument('--affected', nargs='+', metavar='FILE', help='Select modules owning these files or importing them, their dependents and importing tests')
    parser.add_argument('--parallel', type=int, metavar='N', help='With --test: run the selected test files in N processes at a time (scripts/run_tests.py)')
    args = parser.parse_args(argv)
    if (args.test or args.list_tests) and not (args.module or args.affected):
        parser.error('--test/--list-tests requires a module or --affected')
    if args.parallel is not None and (not args.test or args.list_tests):
        parser.error('--parallel requires --test')
    if args.parallel is not None and args.parallel < 1:
        parser.error('--parallel must be at least 1')
    try:
        modules, importing_tests = (_selection(args.affected, ROOT) if args.affected else
                   ([get_module(args.module)] if args.module else list(MODULES), []))
        if args.affected and not modules and not importing_tests:
            raise ValueError('No module owns these files; run the full suite')
        unowned = sorted({p.replace('\\', '/').removeprefix('./') for p in args.affected or []}
                         - {s for m in MODULES for s in m.sources} - {'tests/' + t for m in MODULES for t in m.tests})
        unowned = [p for p in unowned if not any(p.startswith('skills/' + s + '/') for m in MODULES for s in m.skills)]
        if unowned:
            print(json.dumps({'warning': 'No module owns these files; cover them with the full suite', 'files': unowned}),
                  file=sys.stderr)
        if args.test or args.list_tests:
            paths = sorted({p for m in modules for p in test_files(m.name)} | {ROOT/p for p in importing_tests})
            if not paths:
                # Without file names the parallel runner would run every test file.
                raise ValueError('No test file selected; run the full suite')
            if args.list_tests:
                print(json.dumps([str(p) for p in paths], indent=2))
                return 0
            if args.parallel:
                runner = ROOT/'scripts'/'run_tests.py'
                if not runner.is_file():
                    raise ValueError('--parallel needs scripts/run_tests.py of the framework checkout')
                return subprocess.call([sys.executable, '-B', str(runner), '--parallel', str(args.parallel),
                                        *(p.name for p in paths)], cwd=str(ROOT))
            suite = unittest.TestSuite()
            for path in paths:
                suite.addTests(unittest.TestLoader().discover(str(path.parent), pattern=path.name))
            if not suite.countTestCases():
                raise ValueError('Selected module has zero executable tests')
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            return 0 if result.wasSuccessful() else 1
        print(json.dumps([asdict(module) for module in modules], indent=2))
        return 0
    except ValueError as error:
        print(json.dumps({'error':str(error)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
