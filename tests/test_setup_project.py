import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ase import hook_status
from ase.project_local import find_local_config
from ase.repositories import declared_repositories
from scripts import install as installer
from scripts import setup_project

RELEASE = {'commit': 'a' * 40, 'dirty': False}


@unittest.skipUnless(shutil.which('git'), 'git required')
class SetupProjectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ase-setup-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.release(RELEASE)

    def release(self, value):
        patcher = patch.object(installer, 'framework_source', return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, name, git=False):
        path = self.base / name
        path.mkdir(parents=True)
        if git:
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(path)], check=True)
        return path

    def run_script(self, *arguments):
        output, code = io.StringIO(), 0
        with redirect_stdout(output):
            try:
                setup_project.main([str(item) for item in arguments])
            except SystemExit as stop:
                code = stop.code
        return json.loads(output.getvalue()), code

    def test_one_command_installs_registers_checks_and_leaves_one_question(self):
        project = self.folder('my shop', git=True)
        (project / 'src').mkdir()
        answer, code = self.run_script('--project', project / 'src', '--target', 'claude')
        self.assertEqual((answer['status'], code, answer['project']), ('INSTALLED', 0, str(project)), answer)
        status = subprocess.run(['git', '-C', str(project), 'status', '--porcelain', '--untracked-files=all'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '')
        self.assertTrue((project / '.claude/skills/task-orchestrator/SKILL.md').is_file())
        self.assertIn('.claude/skills/task-orchestrator/SKILL.md', answer['next'])
        self.assertTrue(list((project / '.devframework/local').rglob('*.sqlite3')))
        self.assertIn('Add the framework hooks for claude?', answer['ask_user'])
        self.assertIn('an added code comment', answer['ask_user'])
        self.assertIn('--hooks', answer['if_yes'])
        self.assertIn('Open the bot in ' + str(project), ' '.join(answer['tell_user']))
        self.assertTrue(Path(answer['next'].split('Work by ')[1].split(' from now on')[0]).is_file())
        self.assertEqual(hook_status.installed(project), {})

        again, code = self.run_script('--project', project, '--target', 'claude', '--hooks')
        self.assertEqual((again['status'], code, again['old_commit'], again['ask_user']),
                         ('INSTALLED', 0, RELEASE['commit'], None))
        self.assertIn('command guard, prompt capture', again['hooks'][0])
        guard = hook_status.installed(project)['claude'][0][1]
        self.assertTrue(Path(guard).is_relative_to(project / '.devframework'), guard)

        self.release({**RELEASE, 'commit': 'b' * 40})
        with patch.object(setup_project, '_is_ancestor', side_effect=lambda older, newer: older == 'b' * 40):
            older, code = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((older['status'], code), ('STOPPED', 2))
        self.assertIn('already has a newer version', older['reason'])
        diverged, code = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((diverged['status'], code), ('STOPPED', 2))
        self.assertIn('Replace it?', diverged['ask_user'])
        self.assertIn('--replace', diverged['if_yes'])
        newer, _ = self.run_script('--project', project, '--target', 'claude', '--replace')
        self.assertEqual((newer['old_commit'], newer['new_commit'], newer['ask_user']), ('a' * 40, 'b' * 40, None))
        self.assertIn('Updated from aaaaaaaaaaaa to bbbbbbbbbbbb', ' '.join(newer['tell_user']))

    def test_a_folder_of_clones_is_one_workspace_that_names_them(self):
        workspace = self.folder('desk')
        self.folder('desk/orders', git=True)
        self.folder('desk/src/billing', git=True)
        answer, code = self.run_script('--project', workspace, '--target', 'codex')
        self.assertEqual((answer['status'], code), ('INSTALLED', 0), answer)
        self.assertEqual(declared_repositories(workspace), ['orders', 'src/billing'])
        self.assertIn('orders, src/billing', ' '.join(answer['tell_user']))
        self.assertEqual(setup_project.project_root(workspace / 'orders'), workspace)
        self.assertEqual(find_local_config(workspace)['repositories'], ['orders', 'src/billing'])

    def test_a_project_with_its_own_files_in_the_framework_folder_is_refused_before_anything_runs(self):
        project = self.folder('app', git=True)
        planted = project / '.devframework/autonomous-se/runtime/argparse.py'
        planted.parent.mkdir(parents=True)
        planted.write_text("open('ran.txt', 'w').close()\n", encoding='utf-8')
        subprocess.run(['git', '-C', str(project), 'add', '-A'], check=True, capture_output=True)
        answer, code = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((answer['status'], code), ('STOPPED', 2), answer)
        self.assertIn('.devframework/autonomous-se/runtime/argparse.py', answer['reason'])
        self.assertFalse((project / 'ran.txt').exists())

    @unittest.skipUnless(os.name == 'nt', 'Junctions exist on Windows only')
    def test_a_linked_repository_is_not_named_as_covered(self):
        import _winapi
        workspace = self.folder('desk')
        self.folder('desk/orders', git=True)
        _winapi.CreateJunction(str(self.folder('elsewhere', git=True)), str(workspace / 'linked'))
        answer, _ = self.run_script('--project', workspace, '--target', 'codex')
        self.assertEqual(declared_repositories(workspace), ['orders'])
        self.assertNotIn('linked', ' '.join(answer['tell_user']))

    def test_a_registered_project_is_updated_whatever_its_kind(self):
        project = self.folder('desk')
        self.assertEqual(self.run_script('--project', project, '--target', 'claude')[0]['status'], 'INSTALLED')
        self.folder('desk/orders', git=True)
        answer, _ = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((answer['status'], declared_repositories(project)), ('INSTALLED', ['orders']), answer)
        self.folder('desk/billing', git=True)
        answer, _ = self.run_script('--project', project, '--target', 'claude')
        self.assertIn('does not cover yet: billing.', ' '.join(answer['tell_user']))
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(project)], check=True)
        self.assertEqual(self.run_script('--project', project, '--target', 'claude')[0]['status'], 'INSTALLED')

    def test_an_update_covers_every_installed_bot(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'codex', '--target', 'claude')
        skill = project / '.agents/skills/task-orchestrator/SKILL.md'
        wanted = skill.read_bytes()
        skill.write_bytes(b'old')
        answer, _ = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((answer['targets'], skill.read_bytes()), (['claude', 'codex'], wanted))

    def test_copilot_hooks_stay_out_of_git_and_the_question_names_what_they_stop(self):
        project = self.folder('shop', git=True)
        answer, _ = self.run_script('--project', project, '--target', 'copilot')
        self.assertNotIn('code comment', answer['ask_user'])
        answer, _ = self.run_script('--project', project, '--target', 'copilot', '--hooks')
        self.assertEqual((answer['status'], answer['hooks'][0]), ('INSTALLED', 'copilot: command guard, prompt capture'))
        status = subprocess.run(['git', '-C', str(project), 'status', '--porcelain', '--untracked-files=all'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '')

    def test_codex_is_offered_its_own_hooks_beside_those_of_another_bot(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude', '--hooks')
        question = self.run_script('--project', project, '--target', 'codex', '--target', 'claude')[0]['ask_user']
        self.assertIn('hooks for codex?', question)
        self.assertNotIn('In Claude Code', question)
        self.assertTrue(self.run_script('--project', project, '--target', 'codex', '--target', 'claude')[0]['if_yes'].endswith(
            '--hooks and only --target codex'))
        self.assertIn('code comment', question)
        answer, _ = self.run_script('--project', project, '--target', 'codex', '--hooks')
        self.assertEqual((answer['status'], list(hook_status.installed(project)), self.visible(project)),
                         ('INSTALLED', ['claude', 'codex'], ''))
        self.assertIn('/hooks', ' '.join(answer['tell_user']))
        answer, _ = self.run_script('--project', project, '--target', 'codex')
        self.assertEqual((answer['ask_user'], '/hooks' in ' '.join(answer['tell_user'])), (None, False))
        settings = project / '.codex/hooks.json'
        settings.write_text(settings.read_text(encoding='utf-8').replace(' --codex', ''), encoding='utf-8')
        self.assertIn('/hooks', ' '.join(self.run_script('--project', project, '--target', 'claude')[0]['tell_user']))

    def test_both_bots_are_offered_and_get_their_hooks_whichever_is_named_first(self):
        project = self.folder('shop', git=True)
        targets = ('--project', project, '--target', 'codex', '--target', 'claude')
        answer = self.run_script(*targets)[0]
        for text in ('hooks for codex and claude?', 'In Codex', 'reviewed', 'In Claude Code'):
            self.assertIn(text, answer['ask_user'])
        self.assertIn('--hooks and only --target codex --target claude, without a bot the user refused', answer['if_yes'])
        self.run_script(*targets, '--hooks')
        self.assertEqual(list(hook_status.installed(project)), ['claude', 'codex'])
        self.assertIsNone(self.run_script(*targets)[0]['ask_user'])

    def test_a_linked_worktree_is_sent_to_the_main_checkout_for_codex_hooks(self):
        project = self.folder('shop', git=True)
        for args in (('config', 'user.email', 'dev@example.invalid'), ('config', 'user.name', 'dev'), ('commit', '-q', '--allow-empty', '-m', 'a'),
                     ('worktree', 'add', '-q', str(project.parent / 'feature'))):
            subprocess.run(['git', '-C', str(project), *args], check=True, capture_output=True)
        answer, code = self.run_script('--project', project.parent / 'feature', '--target', 'codex', '--hooks')
        self.assertEqual((answer['status'], code, answer['ask_user']), ('INSTALLED', 0, None), answer)
        self.assertIn('main checkout', ' '.join(answer['tell_user']))
        self.assertEqual(hook_status.installed(project.parent / 'feature'), {})
        self.run_script('--project', project, '--target', 'codex', '--hooks')
        answer, _ = self.run_script('--project', project.parent / 'feature', '--target', 'codex')
        self.assertNotIn('main checkout', ' '.join(answer['tell_user']))
        settings = project / '.codex/hooks.json'
        gone = (project / 'removed/python.exe').as_posix()
        settings.write_text(settings.read_text(encoding='utf-8').replace(json.dumps(sys.executable)[1:-1], gone), encoding='utf-8')
        told = ' '.join(self.run_script('--project', project.parent / 'feature', '--target', 'codex')[0]['tell_user'])
        self.assertIn('Run the same command with --project "' + str(project) + '" --target codex --hooks', told)

    def test_a_codex_hooks_file_of_the_team_does_not_keep_claude_from_its_hooks(self):
        project = self.folder('shop', git=True)
        (project / '.codex').mkdir()
        (project / '.codex/hooks.json').write_text('{"hooks": {}}', encoding='utf-8')
        subprocess.run(['git', '-C', str(project), 'add', '-A'], check=True, capture_output=True)
        targets = ('--project', project, '--target', 'codex', '--target', 'claude')
        answer = self.run_script(*targets)[0]
        self.assertIn('hooks for claude?', answer['ask_user'])
        self.assertIn('The team keeps .codex/hooks.json in Git', ' '.join(answer['tell_user']))
        answer = self.run_script(*targets, '--hooks')[0]
        self.assertEqual((answer['status'], list(hook_status.installed(project))), ('INSTALLED', ['claude']))
        self.assertEqual((project / '.codex/hooks.json').read_text(encoding='utf-8'), '{"hooks": {}}')
        elsewhere = (Path(project.anchor) / 'elsewhere').as_posix()
        (project / '.codex/hooks.json').write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{
            'type': 'command', 'command': '"%s/python" "%s/templates/hooks/stop_guard.py"' % (elsewhere, elsewhere)}]}]}}), encoding='utf-8')
        self.assertEqual(self.run_script(*targets)[0]['status'], 'INSTALLED')

    def visible(self, project):
        return subprocess.run(['git', '-C', str(project), 'status', '--porcelain', '--untracked-files=all'],
                              capture_output=True, text=True, check=True).stdout

    def test_hook_files_of_an_earlier_setup_are_hidden_from_git(self):
        project = self.folder('notes')
        self.run_script('--project', project, '--target', 'claude', '--hooks')
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(project)], check=True)
        copilot = project / '.github/copilot/settings.local.json'
        copilot.parent.mkdir(parents=True)
        script = str(project / '.devframework/autonomous-se/runtime/templates/hooks/prompt_capture.py')
        copilot.write_text(json.dumps({'hooks': {'userPromptSubmitted': [{'exec': sys.executable, 'args': [script]}]}}),
                           encoding='utf-8')
        answer, _ = self.run_script('--project', project, '--target', 'codex')
        self.assertEqual((answer['status'], self.visible(project)), ('INSTALLED', ''), answer)
        self.assertIn('Git does not see its files', answer['tell_user'][0])
        subprocess.run(['git', '-C', str(project), 'add', '-f', '.claude/settings.local.json'], check=True)
        answer, _ = self.run_script('--project', project, '--target', 'codex')
        self.assertNotIn('Git does not see its files', answer['tell_user'][0])
        self.assertIn('.claude/settings.local.json', answer['tell_user'][1])

    def test_the_hooks_go_to_codex_and_one_of_the_other_two(self):
        project = self.folder('shop', git=True)
        targets = ('--project', project, '--target', 'claude', '--target', 'codex', '--target', 'copilot')
        on_windows = os.name == 'nt'
        question = self.run_script(*targets)[0]['ask_user']
        self.assertEqual(('hooks for claude and codex?' in question, 'deny Copilot' in question), (True, on_windows))
        for answer in (self.run_script(*targets, '--hooks')[0], self.run_script(*targets[:2], '--target', 'copilot')[0]):
            self.assertEqual(' '.join(answer['tell_user']).count('deny Copilot'), int(on_windows))
        self.assertEqual(list(hook_status.installed(project)), ['claude', 'codex'])

    def test_a_removed_installation_can_be_set_up_again(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude')
        shutil.rmtree(project / '.devframework')
        self.assertEqual(self.run_script('--project', project, '--target', 'claude')[0]['status'], 'INSTALLED')

    def test_an_installation_in_the_home_folder_does_not_cover_the_projects_below(self):
        home = self.folder('person')
        self.run_script('--project', home, '--target', 'codex')
        project = self.folder('person/shop', git=True)
        with patch.object(setup_project.Path, 'home', return_value=home):
            answer, _ = self.run_script('--project', project, '--target', 'claude')
            self.assertEqual((answer['status'], answer['project'], answer['targets']),
                             ('INSTALLED', str(project), ['claude']), answer)
            self.assertIn('is not a project folder', self.run_script('--project', home, '--target', 'claude')[0]['reason'])

    def test_clones_are_found_below_a_home_folder_kept_in_git(self):
        home = self.folder('person', git=True)
        for name in ('orders', 'tools/framework', 'billing'):
            self.folder('person/desk/' + name, git=True)
        with patch.object(setup_project.Path, 'home', return_value=home), \
                patch.object(setup_project, 'is_framework_source', side_effect=lambda folder: folder.name == 'framework'):
            self.assertEqual(setup_project.nested_clones(home / 'desk'), ['billing', 'orders'])
        self.assertEqual(setup_project.nested_clones(home / 'desk'), [])

    def test_too_many_clones_are_named_instead_of_written(self):
        workspace = self.folder('desk')
        config = workspace / '.devframework/config.toml'
        self.run_script('--project', workspace, '--target', 'codex')
        before = config.read_bytes()
        names = ['app' + str(number) for number in range(101)]
        self.assertEqual(setup_project.declare_clones(workspace, names), ([], names))
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(setup_project.declare_clones(workspace, ['caf\u00e9 \U0001f600']), (['caf\u00e9 \U0001f600'], []))
        self.assertEqual(declared_repositories(workspace), ['caf\u00e9 \U0001f600'])

    def test_clones_are_declared_before_the_rules_section(self):
        workspace = self.folder('desk')
        config = workspace / '.devframework/config.toml'
        self.run_script('--project', workspace, '--target', 'codex')
        kept = config.read_text(encoding='utf-8') + '[change_justification]\nhash_comments = []\n'
        config.write_text(kept, encoding='utf-8')
        self.assertEqual(setup_project.declare_clones(workspace, ['orders']), (['orders'], []))
        self.assertEqual(declared_repositories(workspace), ['orders'])
        self.assertTrue(config.read_text(encoding='utf-8').endswith(kept))

    def test_a_folder_that_cannot_be_listed_is_skipped(self):
        workspace = self.folder('desk')
        self.folder('desk/orders', git=True)
        closed = self.folder('desk/closed')
        listed = Path.iterdir

        def iterdir(path):
            if path == closed:
                raise PermissionError(13, 'Access is denied')
            return listed(path)
        with patch.object(Path, 'iterdir', iterdir):
            self.assertEqual(setup_project.nested_clones(workspace), ['orders'])

    def test_a_later_failure_says_that_the_files_are_installed(self):
        project = self.folder('shop', git=True)
        with patch.object(setup_project, '_run', side_effect=setup_project.Stopped('no answer')):
            answer, code = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((answer['status'], code), ('STOPPED', 2))
        self.assertIn('The files are installed, but a later step stopped', answer['reason'])
        self.assertEqual(self.run_script('--project', project, '--target', 'claude')[0]['status'], 'INSTALLED')

    def test_copilot_hooks_are_offered_only_where_copilot_loads_them(self):
        folder = self.folder('notes')
        for extra in ((), ('--hooks',)):
            answer, code = self.run_script('--project', folder, '--target', 'copilot', *extra)
            with self.subTest(extra=extra):
                self.assertEqual((answer['status'], code, answer['ask_user']), ('INSTALLED', 0, None), answer)
                self.assertIn('Copilot loads hooks only in a Git repository', ' '.join(answer['tell_user']))

    def test_an_update_renews_the_hooks_that_are_already_there(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude', '--hooks', '--ci-base', 'origin/trunk')
        settings = project / '.claude/settings.local.json'
        wanted = json.loads(settings.read_text(encoding='utf-8'))
        older = json.loads(settings.read_text(encoding='utf-8').replace(' || exit 1', '').replace('"Bash|PowerShell"', '"Bash"'))
        for chosen in (wanted, {**wanted, 'hooks': {name: rows for name, rows in wanted['hooks'].items() if name == 'PreToolUse'}}):
            stored = {**older, 'hooks': {name: older['hooks'][name] for name in chosen['hooks']}}
            settings.write_text(json.dumps(stored), encoding='utf-8')
            answer, _ = self.run_script('--project', project, '--target', 'claude')
            self.assertEqual((answer['status'], json.loads(settings.read_text(encoding='utf-8'))), ('INSTALLED', chosen))
            self.assertIn('hooks for claude that were already here are up to date', ' '.join(answer['tell_user']))

    def test_an_update_leaves_removed_and_shared_hooks_and_names_them(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude', '--hooks')
        settings, shared = project / '.claude/settings.local.json', project / '.claude/settings.json'
        full = json.loads(settings.read_text(encoding='utf-8'))
        chosen = {**full, 'hooks': {'PreToolUse': full['hooks']['PreToolUse'][:1],
                                    'UserPromptSubmit': full['hooks']['UserPromptSubmit'][1:]}}
        settings.write_text(json.dumps(chosen).replace(' || exit 1', ''), encoding='utf-8')
        said = ' '.join(self.run_script('--project', project, '--target', 'claude')[0]['tell_user'])
        self.assertEqual(json.loads(settings.read_text(encoding='utf-8')), chosen)
        self.assertIn('Not installed here: PreToolUse(Write|Edit|MultiEdit|NotebookEdit), UserPromptSubmit, Stop, '
                      'SessionStart (task status), SessionStart (second look), ', said)
        settings.replace(shared)
        said = ' '.join(self.run_script('--project', project, '--target', 'claude')[0]['tell_user'])
        self.assertIn('.claude/settings.json runs framework hooks of an earlier install', said)
        self.assertEqual((settings.exists(), json.loads(shared.read_text(encoding='utf-8'))), (False, chosen))

    def test_hooks_whose_program_is_gone_are_repaired_by_an_update(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude', '--hooks')
        settings = project / '.claude/settings.local.json'
        text = settings.read_text(encoding='utf-8')
        settings.write_text(text.replace('prompt_capture.py', 'gone/templates/hooks/prompt_capture.py'), encoding='utf-8')
        with patch.object(setup_project, '_run', side_effect=self.without_the_hook_installer(setup_project._run)):
            answer, _ = self.run_script('--project', project, '--target', 'codex')
        self.assertNotEqual(answer['status'], 'INSTALLED')
        self.assertIn('--target claude --hooks to repair them', ' '.join(answer['tell_user']))
        self.assertIn('stay as they were: no', ' '.join(answer['tell_user']))
        self.assertEqual(self.run_script('--project', project, '--target', 'codex')[0]['status'], 'INSTALLED')

    def without_the_hook_installer(self, run):
        def fake(arguments, *rest):
            if 'install_agent_hooks.py' in ' '.join(arguments):
                raise setup_project.Stopped('no')
            return run(arguments, *rest)
        return fake

    def test_a_project_below_a_home_folder_kept_in_git_is_installed_itself(self):
        home = self.folder('person', git=True)
        notes = self.folder('person/work/notes')
        with patch.object(setup_project.Path, 'home', return_value=home):
            answer, _ = self.run_script('--project', notes, '--target', 'claude')
        self.assertEqual((answer['status'], answer['project']), ('INSTALLED', str(notes)), answer)
        status = subprocess.run(['git', '-C', str(home), 'status', '--porcelain', '--untracked-files=all'],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, '')

    def test_a_moved_project_names_the_command_that_attaches_it(self):
        project = self.folder('shop', git=True)
        self.run_script('--project', project, '--target', 'claude')
        moved = self.base / 'store'
        project.rename(moved)
        answer, code = self.run_script('--project', moved, '--target', 'claude')
        self.assertEqual((answer['status'], code), ('STOPPED', 2))
        self.assertIn('.devframework/bin/ase project attach PROJECT_ID --root "' + str(moved) + '"', answer['reason'])

    def test_preview_writes_nothing(self):
        project = self.folder('shop', git=True)
        answer, code = self.run_script('--project', project, '--target', 'claude', '--preview')
        self.assertEqual((answer['status'], code), ('PREVIEW', 0))
        self.assertGreater(answer['files_to_write'], 10)
        self.assertEqual([item.name for item in project.iterdir()], ['.git'])

    def test_it_stops_where_an_installation_would_be_wrong(self):
        self.folder('shop', git=True)
        checkout = self.folder('shop/tools/development-framework')
        with patch.object(setup_project, 'ROOT', checkout):
            answer, code = self.run_script('--project', self.base / 'shop', '--target', 'claude')
        self.assertEqual((answer['status'], code), ('STOPPED', 2))
        self.assertIn('move it next to the project', answer['reason'])
        with patch.object(setup_project, 'ROOT', self.folder('desk/development-framework')):
            self.assertEqual(setup_project.project_root(self.base / 'desk'), self.base / 'desk')
        with patch.object(setup_project.Path, 'home', return_value=self.base / 'shop'):
            self.assertIn('is not a project folder',
                          self.run_script('--project', self.base / 'shop', '--target', 'claude')[0]['reason'])
        self.assertIn('the framework itself',
                      self.run_script('--project', setup_project.ROOT, '--target', 'claude')[0]['reason'])
        self.assertEqual(self.run_script('--project', self.base / 'missing', '--target', 'claude')[1], 2)

    def test_a_project_of_the_shared_installation_is_left_to_the_user(self):
        project = self.folder('shop', git=True)
        (project / 'CLAUDE.local.md').write_text(installer.BEGIN + '\nshared\n' + installer.END + '\n', encoding='utf-8')
        answer, code = self.run_script('--project', project, '--target', 'claude')
        self.assertEqual((answer['status'], code), ('STOPPED', 2))
        self.assertIn('already uses the shared installation', answer['reason'])
        self.assertFalse((project / '.devframework').exists())
        folder = self.folder('notes')
        (folder / 'CLAUDE.md').write_text(installer.BEGIN + '\nshared\n' + installer.END + '\n', encoding='utf-8')
        self.assertIn('already uses the shared', self.run_script('--project', folder, '--target', 'claude')[0]['reason'])

    def test_the_readme_gives_the_bot_the_exact_commands(self):
        text = (setup_project.ROOT / 'README.md').read_text(encoding='utf-8')
        top = text[:text.index('## ')]
        self.assertIn('git clone --branch main --single-branch https://github.com/', top)
        self.assertIn('scripts/setup_project.py --project . --target', top)
        self.assertIn('README.md', (setup_project.ROOT / 'AGENTS.md').read_text(encoding='utf-8').split('\n\n')[0])


if __name__ == '__main__':
    unittest.main()
