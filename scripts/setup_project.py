import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

MINIMUM_PYTHON = (3, 11)
if sys.version_info < MINIMUM_PYTHON:
    print(json.dumps({'status': 'STOPPED', 'reason': 'Python 3.11 or newer is needed; this is ' + sys.version.split()[0]
                      + '. Run this script with a newer interpreter, or ask the user to install one.'}, indent=2))
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tomllib
from ase.framework import UNKNOWN
from ase.hook_status import LOCAL, SHARED, _programs, codex_main_checkout, framework_script, installed, local_files, missing_programs, personal, report
from ase.project_local import find_local_config, is_framework_source, validate_local_settings
from scripts import install as installer
from scripts.install_agent_hooks import COPILOT_DENIED, claude_hooks_deny_copilot, codex_refusal, hide_from_git

NESTED_DEPTH = 2
STEP_TIMEOUT_SECONDS = 600
HOOK_QUESTION = (
    'Add the framework hooks for {agents}? They record your messages, so that an approval can point to your own words. {effects} '
    'They are kept in a local file that Git does not see, and can be removed at any time. Recommended, unless your workplace forbids hooks.')
HOOK_EFFECTS = {
    'claude': 'In Claude Code they stop a force push, --no-verify, a merge, closing programs by name and an added code comment, and wait for your click before a push '
              'to the main branch. They also send the bot back to look into the project when it asks, recommends or refuses after opening '
              'almost nothing, and over its own new code; that makes coding tasks longer and asks the haiku model.',
    'codex': 'In Codex they stop a push to the main branch, a force push, --no-verify, a merge, closing programs by name and an added code comment, once you have '
             'reviewed them in its hook settings.',
    'copilot': 'In Copilot they stop a push to the main branch, a force push, --no-verify, a merge and closing programs by name.'}
AGAIN = 'Run the same command again with '
LOCAL_MARKER = '.devframework/config.toml selects project-local configuration'
SKILL_FOLDERS = {'codex': '.agents/skills', 'claude': '.claude/skills', 'copilot': '.github/skills'}


DESCRIPTION = (
    'Install or update DevelopmentFramework in one project with one command: what a bot runs when its user sent the link '
    'to this repository. It finds the project folder, installs the project-local framework (in a Git project nothing of '
    'it can be committed), registers the project, checks the installed files and prints one short JSON answer: what was '
    'done, what to tell the user and the one question to ask. Nothing outside the project folder changes; replaced files '
    'get backups.')


class Stopped(Exception):
    def __init__(self, reason, question=None, answer=None):
        super().__init__(reason)
        self.question, self.answer = question, answer


def _shared_installation(root):
    names = list(installer.PRIVATE_POINTERS.values())
    if installer.git_top(root) is None:
        names += [target[2] for target in installer.TARGETS.values()]
    texts = {name: (root / name).read_text(encoding='utf-8', errors='replace') for name in names if (root / name).is_file()}
    return [name for name, text in texts.items() if installer.BEGIN in text and LOCAL_MARKER not in text]


def _too_wide(folder):
    return (Path(folder.anchor), Path.home().resolve())


def _own_config(folder):
    config = find_local_config(folder)
    root = Path(config['root']) if config else None
    return None if root is None or (root != folder and root in _too_wide(folder)) else config


def project_root(start):
    start = Path(start).expanduser().resolve(strict=True)
    if not start.is_dir():
        raise Stopped('Not a folder: ' + str(start))
    config = _own_config(start)
    root = Path(config['root']) if config else installer.git_top(start) or start
    if not config and root in _too_wide(start):
        root = start
    if root in _too_wide(start):
        raise Stopped(str(root) + ' is not a project folder; open the bot in the project, or pass --project PATH')
    if root == ROOT or is_framework_source(root):
        raise Stopped('This is the framework itself, not a project to install it into; pass --project PATH')
    if ROOT.is_relative_to(root) and installer.git_top(root) is not None:
        raise Stopped('The framework was downloaded inside the project (' + str(ROOT) + '); move it next to the project '
                      'folder and run this again, so that the project never commits it')
    shared = [] if config else _shared_installation(root)
    if shared:
        raise Stopped('This project already uses the shared installation of the user profile (' + ', '.join(shared) + '). '
                      'A project installation would start with an empty memory, so the user decides: update the shared one '
                      '(docs/project-adoption.md), or switch: python "' + str(ROOT / 'scripts/install.py') + '" --project "'
                      + str(root) + '" --project-local --target BOT, then run this command again')
    return root


def _folders(folder):
    try:
        return [child for child in sorted(folder.iterdir())
                if child.is_dir() and not installer._is_link(child) and not child.name.startswith('.') and child != ROOT]
    except OSError:
        return []


def _is_clone(folder):
    try:
        return (folder / '.git').exists()
    except OSError:
        return False


def nested_clones(root):
    top = installer.git_top(root)
    if top is not None and (top == root or top not in _too_wide(root)):
        return []
    found, level = [], [root]
    for _ in range(NESTED_DEPTH):
        level = [child for folder in level for child in _folders(folder)]
        found += [child.relative_to(root).as_posix() for child in level if _is_clone(child) and not is_framework_source(child)]
        level = [child for child in level if not _is_clone(child)]
    return found


def declare_clones(root, names):
    from ase.repositories import declared_repositories
    declared = declared_repositories(root)
    if declared or not names:
        return [], [name for name in names if name not in declared]
    config = root / '.devframework/config.toml'
    text = 'repositories = ' + json.dumps(names, ensure_ascii=False) + '\n' + config.read_text(encoding='utf-8')
    try:
        validate_local_settings(tomllib.loads(text))
    except ValueError:
        return [], names
    config.write_text(text, encoding='utf-8', newline='\n')
    return names, []


def _run(arguments, root, runtime):
    environment = {**os.environ, 'PYTHONPATH': str(runtime), 'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
    done = subprocess.run([sys.executable, *arguments], cwd=root, env=environment, capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=STEP_TIMEOUT_SECONDS)
    if done.returncode != 0:
        raise Stopped('This step failed: ' + ' '.join(arguments[:6]) + ': ' + _error(done))
    return json.loads(done.stdout)


def _error(done):
    for text in (done.stderr, done.stdout):
        try:
            return str(json.loads(text)['error'])
        except (ValueError, KeyError, TypeError):
            continue
    return (done.stderr or done.stdout).strip()[-1500:]


def _is_ancestor(older, newer):
    return subprocess.run(['git', '-C', str(ROOT), 'merge-base', '--is-ancestor', older, newer], capture_output=True,
                          timeout=STEP_TIMEOUT_SECONDS).returncode == 0


def _check_version(previous, new, replace):
    if _is_ancestor(new, previous):
        raise Stopped('The project already has a newer version (' + previous[:12] + ') than this download (' + new[:12]
                      + '): update the download first, git -C "' + str(ROOT) + '" pull --ff-only')
    if not replace and not _is_ancestor(previous, new):
        raise Stopped('This download does not contain the installed version ' + previous[:12] + ': the download is out of date, '
                      'or that version came from another copy of the framework',
                      'The installed framework version ' + previous[:12] + ' may be newer than the downloaded ' + new[:12]
                      + '. Replace it? Memory and settings are kept and replaced files are backed up.',
                      AGAIN + '--replace')


def setup(project, targets, *, hooks=False, ci_base=None, preview=False, replace=False):
    root, opened = project_root(project), Path(project).expanduser().resolve()
    config, requested = _own_config(root), targets
    targets = list(dict.fromkeys([*targets, *(config['targets'] if config else [])]))
    previous = installer.installed_commit({'runtime_home': str(root / '.devframework')})
    manifest = installer.plan_install(targets, root, runtime_home=root / '.devframework', project_local=True)
    known = previous not in (UNKNOWN, manifest['framework_commit'])
    if known:
        _check_version(previous, manifest['framework_commit'], replace)
    clones = nested_clones(root)
    answer = {'status': 'PREVIEW', 'project': str(root), 'targets': targets, 'git_project': manifest['private'],
              'old_commit': previous, 'new_commit': manifest['framework_commit'], 'tell_user': [], 'ask_user': None}
    if preview:
        return {**answer, 'files_to_write': len(manifest['changed']), 'backups': manifest['backup'],
                'instruction_files': manifest['instruction_files'], 'nested_clones': clones}
    result = installer.apply_install(manifest)
    try:
        return _finish_setup(root, opened, requested, manifest, result, answer, clones, previous if known else None, hooks, ci_base)
    except (Stopped, ValueError, OSError, subprocess.SubprocessError) as error:
        raise Stopped('The files are installed, but a later step stopped; run the same command again once this is resolved: '
                      + str(error)) from error


def _hidden_hooks(root):
    try:
        for name in local_files(root):
            hide_from_git(root, root / name)
    except ValueError as error:
        return str(error)
    return None


def _finish_setup(root, opened, requested, manifest, result, answer, clones, previous, hooks, ci_base):
    runtime = Path(manifest['runtime'])
    declared, uncovered = declare_clones(root, clones)
    _run(['-B', '-P', '-m', 'ase', '--repo', str(root), 'project', 'register', '--root', str(root)], root, runtime)
    in_git, warnings = installer.git_top(root) is not None, []
    refusal = codex_refusal(root) if 'codex' in requested else None
    other = next((target for target in requested if target != 'codex' and (in_git or target != 'copilot')), None)
    agents = [target for target in dict.fromkeys(requested) if target == other or target == 'codex' and not refusal]
    if other is None and 'copilot' in requested:
        warnings = ['Copilot loads hooks only in a Git repository, and this folder is none: no hooks for Copilot here.']
    if refusal and 'codex' not in installed(root):
        warnings.append(refusal)
    earlier = {name: {framework_script(script) for _, script in _programs(root / file)} for name, file in LOCAL.items()}
    refreshed = []
    for name, scripts in earlier.items():
        if scripts and not (hooks and name in agents) and not (name == 'codex' and codex_refusal(root)):
            try:
                renewed = _run(['-B', str(runtime / 'scripts/install_agent_hooks.py'), '--repo', str(root), '--target', name,
                                '--renew'], root, runtime)
                absent = renewed['absent']
                refreshed.append('The hooks for ' + name + ' that were already here are up to date with this version.'
                                 + (' Not installed here: ' + ', '.join(absent) + '; the same command with --target ' + name
                                    + ' --hooks adds them.' if absent else ''))
                refreshed += renewed['warnings'] if name == 'codex' else []
            except Stopped as error:
                refreshed.append('The hooks for ' + name + ' stay as they were: ' + str(error))
    if _programs(root / SHARED['claude']) and not earlier['claude'] and not (hooks and 'claude' in agents):
        refreshed.append('The team file ' + SHARED['claude'] + ' runs framework hooks of an earlier install. This update does '
                         'not change that file, so they stay old. The same command with --target claude --hooks puts current '
                         'ones into a local file; removing the old entries is for the owner of the file.')
    for agent in agents if hooks else []:
        warnings += _run(['-B', str(runtime / 'scripts/install_agent_hooks.py'), '--repo', str(root), '--target', agent,
                          *(['--ci-base', ci_base] if ci_base else [])], root, runtime)['warnings']
    denied = claude_hooks_deny_copilot(root)
    if denied and 'claude' in installed(root) and COPILOT_DENIED not in warnings:
        warnings = [*warnings, COPILOT_DENIED]
    visible = _hidden_hooks(root) if manifest['private'] else None
    doctor = installer.post_update_check(manifest, previous or UNKNOWN)
    complete = doctor['status'] == 'COMPLETE'
    tell = ['Installed in ' + str(root) + ' only.' + (' Git does not see its files, so they cannot be committed.'
                                                      if manifest['private'] and not visible else '')]
    if visible:
        tell.append('Git still sees the file with the hooks, so do not commit it: ' + visible)
    if previous:
        tell.append('Updated from ' + previous[:12] + ' to ' + manifest['framework_commit'][:12] + '; memory and settings are kept.')
    if opened != root:
        tell.append('Open the bot in ' + str(root) + ': the skills and hooks there load only in a session opened in that folder.')
    if declared:
        tell.append('Projects inside this folder that it covers: ' + ', '.join(declared) + '.')
    if uncovered:
        tell.append('Git projects inside this folder that it does not cover yet: ' + ', '.join(uncovered[:10])
                    + (' and ' + str(len(uncovered) - 10) + ' more' if len(uncovered) > 10 else '')
                    + '. To cover them, add their paths to `repositories` in .devframework/config.toml.')
    if result['owner_cleanup']:
        tell.append('An earlier install left its text in files of the team: ' + ', '.join(result['owner_cleanup'])
                    + '. Removing it is for the user to decide; do not change them yourself.')
    if result['review_policy_changed']:
        tell.append('The review rules changed with this update: open pull requests of this project need a new review '
                    '(project-bootstrap skill, "Re-review after updating the policy").')
    tell += refreshed + warnings
    if not complete:
        tell.append('The self-check is ' + doctor['status'] + ': ' + ', '.join(doctor['failing'] + doctor['unavailable']))
    for name, file in personal(root).items():
        missing = missing_programs(root, {name: file})
        if missing:
            checkout = codex_main_checkout(root) if name == 'codex' else None
            tell.append('The hooks for ' + name + ' start a program that is no longer there: ' + ', '.join(missing)
                        + '. Run the same command with ' + ('--project "' + str(checkout) + '" ' if checkout else '')
                        + '--target ' + name + ' --hooks to repair them.')
    skill = (root / SKILL_FOLDERS[requested[0]] / 'task-orchestrator/SKILL.md').as_posix()
    present = installed(root).keys()
    offers = [] if hooks else [agent for agent in agents if not present & ({'codex'} if agent == 'codex' else {'claude', 'copilot'})]
    return {**answer, 'status': 'INSTALLED' if complete else doctor['status'], 'backups': manifest['backup'],
            'hooks': doctor.get('hooks') or report(root), 'tell_user': tell,
            'ask_user': HOOK_QUESTION.format(agents=' and '.join(offers), effects=' '.join(HOOK_EFFECTS[offer] for offer in offers))
            + (' ' + COPILOT_DENIED if denied and 'claude' in offers else '') if offers else None,
            'if_yes': AGAIN + '--hooks' + (' and only ' + ' '.join('--target ' + offer for offer in offers) if len(agents) > 1 else '')
            + (', without a bot the user refused' if len(offers) > 1 else '') if offers else None,
            'next': 'Work by ' + skill + ' from now on: read it and continue with the task the user gave. A new session '
                    'loads the skills and hooks by itself' + (', in Codex the hooks only after the review.' if 'codex' in requested else '.')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument('--project', type=Path, default=Path('.'), help='Project folder; default: the current one')
    parser.add_argument('--target', action='append', required=True, choices=sorted(SKILL_FOLDERS),
                        help='The bot that runs this; repeat to add others the user named')
    parser.add_argument('--hooks', action='store_true', help='The user agreed to the hooks')
    parser.add_argument('--ci-base', help='With --hooks: also run `ase ci-check` against this base before a push')
    parser.add_argument('--replace', action='store_true',
                        help='The user agreed to replace an installed version that this download does not contain')
    parser.add_argument('--preview', action='store_true', help='Show what would be written, change nothing')
    args = parser.parse_args(argv)
    try:
        answer = setup(args.project, args.target, hooks=args.hooks, ci_base=args.ci_base, preview=args.preview,
                       replace=args.replace)
    except (Stopped, ValueError, OSError, subprocess.SubprocessError) as error:
        answer = {'status': 'STOPPED', 'reason': str(error), 'ask_user': getattr(error, 'question', None),
                  'if_yes': getattr(error, 'answer', None)}
    print(json.dumps(answer, indent=2))
    if answer['status'] not in {'INSTALLED', 'PREVIEW'}:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
