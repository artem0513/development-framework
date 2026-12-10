import ast
import importlib
from pathlib import Path
import subprocess
import shutil
import tempfile
from unittest.mock import patch
import sys
import unittest


class ModuleBoundaryTests(unittest.TestCase):
    def test_affected_selection_includes_owners_importers_and_declared_dependents(self):
        from ase.modules import affected, MODULES, ROOT, _importers
        names = {m.name for m in affected(['ase/findings.py'])}
        self.assertIn('review', names)
        reached = _importers({'ase/findings.py'}, ROOT)
        self.assertTrue(all(set(m.sources) & reached or set(m.depends_on) & names for m in MODULES if m.name in names))
        self.assertEqual({m.name for m in affected([r'.\ase\store.py'])}, {m.name for m in affected(['ase/store.py'])})
        # gates.py imports core only inside a function; the declared graph alone selected nothing but core's owner.
        self.assertIn('evidence', {m.name for m in affected(['ase/core.py'])})
        # This test runs the CLI only as a process (`-m ase`); nothing imports __main__.py.
        from ase.modules import _selection
        self.assertIn('tests/test_project_local_install.py', _selection(['ase/__main__.py'], ROOT)[1])
        self.assertEqual(affected(['README.md']), [])

    def test_importers_follow_deferred_package_and_bare_name_imports(self):
        from ase.modules import _importers
        with tempfile.TemporaryDirectory(prefix='ase-importers-') as temp:
            root = Path(temp)
            files = {'ase/__init__.py': '', 'ase/base.py': 'X = 1\n',
                     'ase/lazy.py': 'def f():\n    from .base import X\n    return X\n',
                     'ase/pkg/__init__.py': '', 'ase/pkg/deep.py': 'from .. import lazy\n',
                     'ase/other.py': 'import json\n', 'ase/__main__.py': 'from . import other\n',
                     'tests/test_helper.py': 'import ase.pkg.deep\n',
                     'tests/test_uses_helper.py': 'from test_helper import *\n',
                     'tests/test_unrelated.py': 'import unittest\n', 'scripts/tool.py': 'import os\n',
                     'tests/test_tool.py': 'def test():\n    import tool\n',
                     'tests/test_cli.py': "import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'ase'])\n",
                     'tests/test_by_path.py': "import importlib.util\n"
                                              "SPEC = importlib.util.spec_from_file_location('t', 'scripts/tool.py')\n",
                     'tests/test_gone.py': 'from ase import gone\n', 'tests/test_gone_package.py': 'import ase.gonepkg\n',
                     'tests/test_shell.py': "COMMAND = '\"python\" -m ase ci-check --text'\n",
                     'tests/test_names.py': "SERIAL = {'test_helper.py': 'timing'}\n"}
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding='utf-8')
            self.assertEqual(_importers({'ase/base.py'}, root), {'ase/base.py', 'ase/lazy.py', 'ase/pkg/deep.py',
                                                                  'tests/test_helper.py', 'tests/test_uses_helper.py'})
            self.assertEqual(_importers({'ase/pkg/__init__.py'}, root),
                             {'ase/pkg/__init__.py', 'ase/pkg/deep.py', 'tests/test_helper.py', 'tests/test_uses_helper.py'})
            self.assertEqual(_importers({'scripts/tool.py'}, root),
                             {'scripts/tool.py', 'tests/test_tool.py', 'tests/test_by_path.py'})
            # The CLI started as a process or from a shell command line, and a module or package this change deleted.
            self.assertEqual(_importers({'ase/other.py'}, root),
                             {'ase/other.py', 'ase/__main__.py', 'tests/test_cli.py', 'tests/test_shell.py'})
            self.assertEqual(_importers({'ase/gone.py'}, root), {'ase/gone.py', 'tests/test_gone.py'})
            self.assertEqual(_importers({'ase/gonepkg/__init__.py'}, root), {'ase/gonepkg/__init__.py', 'tests/test_gone_package.py'})
            # A test file name in a string (a fixture, a list of names) does not load that test file.
            self.assertNotIn('tests/test_names.py', _importers({'tests/test_helper.py'}, root))
            (root / 'tests' / 'test_broken.py').write_text('def broken(:\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'tests/test_broken.py; run the full suite'):
                _importers({'ase/base.py'}, root)

    def test_affected_lists_tests_importing_an_unowned_script(self):
        result = subprocess.run([sys.executable, '-B', '-m', 'ase.modules', '--affected', 'scripts/check_public_content.py',
                                 '--list-tests'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('test_public_content.py', result.stdout)
        self.assertIn('No module owns these files', result.stderr)

    def test_parallel_affected_run_delegates_the_selected_files_to_the_parallel_runner(self):
        from ase import modules
        selection = ([], ['tests/test_public_content.py'])
        with patch.object(modules.subprocess, 'call', return_value=7) as call, patch('sys.stderr'), \
                patch.object(modules, '_selection', return_value=selection):
            self.assertEqual(modules.main(['--affected', 'scripts/check_public_content.py', '--test', '--parallel', '3']), 7)
        command = call.call_args.args[0]
        self.assertEqual(command[2:], [str(modules.ROOT / 'scripts' / 'run_tests.py'), '--parallel', '3',
                                       'test_public_content.py'])
        self.assertEqual(call.call_args.kwargs['cwd'], str(modules.ROOT))
        for argv in (['--affected', 'ase/core.py', '--parallel', '2'], ['--affected', 'ase/core.py', '--test', '--parallel', '0']):
            with self.subTest(argv=argv), patch('sys.stderr'), self.assertRaises(SystemExit) as raised:
                modules.main(argv)
            self.assertEqual(raised.exception.code, 2)

    def test_feature_services_have_independent_entry_points(self):
        for module,name,method in [('ase.testing.execution','CheckService','check'),
                ('ase.evidence.packets','PacketService','packet'),
                ('ase.review.service','VerificationService','verify'),
                ('ase.execution.actions','ActionService','execute_actions')]:
            with self.subTest(module=module):
                service=getattr(importlib.import_module(module),name)
                self.assertTrue(callable(getattr(service,method)))

    def test_every_runtime_file_and_test_has_an_explicit_functional_owner(self):
        from ase.modules import MODULES
        root=Path(__file__).resolve().parent.parent
        sources=[source for module in MODULES for source in module.sources]
        actual={p.relative_to(root).as_posix() for p in (root/'ase').rglob('*.py')}
        self.assertEqual(set(sources),actual)
        self.assertEqual(len(sources),len(set(sources)))
        declared={test for module in MODULES for test in module.tests}
        self.assertEqual(declared,{p.name for p in (root/'tests').glob('test_*.py')})

    def test_module_test_selection_and_dependency_graph_are_valid(self):
        from ase.modules import MODULES,test_files
        root=Path(__file__).resolve().parent.parent
        by_name={m.name:m for m in MODULES}
        self.assertEqual(len(by_name),len(MODULES))
        visiting,visited=set(),set()
        def visit(name):
            self.assertNotIn(name,visiting)
            if name in visited:return
            visiting.add(name)
            for dependency in by_name[name].depends_on:visit(dependency)
            visiting.remove(name);visited.add(name)
        for module in MODULES:
            visit(module.name)
            self.assertTrue(test_files(module.name,root=root))
            self.assertEqual(len(test_files(module.name,root=root)),len(module.tests))

    def test_reporting_query_modules_cannot_execute_or_approve_work(self):
        import ase.memory.reports as reports
        import ase.memory.repository as repository
        for module in (reports,repository):
            tree=ast.parse(Path(module.__file__).read_text())
            imports={n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)}
            self.assertFalse(imports & {'workflow','runner','gates','credentials','publishing'})

    def test_extracted_engine_changes_invalidate_old_host_policy(self):
        from ase import runtime_policy
        root=Path(runtime_policy.__file__).parent
        with tempfile.TemporaryDirectory(prefix='ase-modular-policy-') as temp:
            copied=Path(temp)/'ase'
            shutil.copytree(root,copied,ignore=shutil.ignore_patterns('__pycache__'))
            with patch.object(runtime_policy,'__file__',str(copied/'runtime_policy.py')):
                before=runtime_policy.policy_fingerprint()
                for relative in ('testing/execution.py','evidence/packets.py','memory/context.py','journal.py','knowledge.py'):
                    file=copied/relative
                    content=file.read_bytes()
                    file.write_bytes(content+b'\n# changed source\n')
                    self.assertNotEqual(runtime_policy.policy_fingerprint(),before,relative)
                    file.write_bytes(content)
                    self.assertEqual(runtime_policy.policy_fingerprint(),before)

    def test_catalogue_cli_rejects_unknown_module_without_running_tests(self):
        result=subprocess.run([sys.executable,'-B','-m','ase.modules','does-not-exist','--test'],capture_output=True,text=True)
        self.assertEqual(result.returncode,2)
        self.assertIn('Unknown module',result.stderr)


if __name__=='__main__':unittest.main(verbosity=2)
