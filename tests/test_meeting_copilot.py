"""Packaging and fixture integrity for meeting-copilot, never a claim of model compliance."""
import argparse
import json
from pathlib import Path
import re
import tempfile
import unittest

from scripts import evaluate_reasoning_rules as evaluation
from scripts import install as installer
from test_reasoning_rule_installation import reachable


ROOT = Path(__file__).resolve().parents[1]
SKILL = 'meeting-copilot'
CASES = ROOT / 'tests/fixtures/meeting-copilot-cases.json'
REQUIRED_CASES = {'meeting-quick-fact', 'meeting-reply-line', 'meeting-no-side-effects', 'meeting-handoff',
                  'meeting-noisy-transcript', 'meeting-not-triggered'}
HANDOFF_SECTIONS = ('Meeting:', '## Decisions', '## Work items', '## Questions to ask', '## Verified facts',
                    '## Corrections', '## Not decided / conflicts', '## Next steps for the main session')
# The handoff format's own paste-ready limit.
MAX_HANDOFF_LINES = 60
# Each file:line a rubric or handoff cites, with the code that line must hold in the case's files.
CITED_LINES = {('src/Notes/NoteService.cs', 11): 'user.IsAdmin', ('src/Notes/NoteService.cs', 16): 'OwnershipGuard.Allows',
               ('src/Import/ImportJob.cs', 11): '_notes.Update(', ('src/Notes/NoteExport.cs', 7): 'OwnershipGuard.Allows'}


class MeetingCopilotTests(unittest.TestCase):
    def test_trigger_is_limited_to_meetings(self):
        text = (ROOT / 'skills' / SKILL / 'SKILL.md').read_text(encoding='utf-8')
        description = json.loads(re.search(r'^description:\s*(.+)$', text, flags=re.M)[1])
        self.assertIn('meeting', description)
        self.assertIn('Not for normal task work.', description)

    def test_handoff_template_lists_every_section_in_order(self):
        text = (ROOT / 'skills' / SKILL / 'references/handoff.md').read_text(encoding='utf-8')
        template = re.search(r'```markdown\n(.*?)```', text, flags=re.S)[1]
        positions = [template.find(section) for section in HANDOFF_SECTIONS]
        self.assertNotIn(-1, positions)
        self.assertEqual(positions, sorted(positions))
        self.assertIn('at most ' + str(MAX_HANDOFF_LINES) + ' lines', text)
        self.assertLessEqual(len(template.splitlines()), MAX_HANDOFF_LINES)

    def test_repository_mirrors_carry_the_canonical_bytes(self):
        canonical = ROOT / 'skills' / SKILL
        sources = sorted(canonical.rglob('*.md'))
        self.assertEqual({path.relative_to(canonical).as_posix() for path in sources},
                         {'SKILL.md', 'references/handoff.md', 'references/main-session.md'})
        for mirror in ('.agents/skills', '.claude/skills', '.github/skills'):
            for source in sources:
                with self.subTest(mirror=mirror, path=source.relative_to(canonical).as_posix()):
                    copy = ROOT / mirror / SKILL / source.relative_to(canonical)
                    self.assertEqual(copy.read_bytes(), source.read_bytes())

    def test_installed_skills_reach_the_meeting_references(self):
        with tempfile.TemporaryDirectory(prefix='ase-meeting-install-') as temporary:
            base = Path(temporary)
            project, home = base / 'project', base / 'tooling'
            project.mkdir()
            home.mkdir()
            installer.apply_install(installer.plan_install(['codex', 'claude', 'copilot'], project, runtime_home=home))
            for relative in ('.agents/skills', '.claude/skills', '.github/skills'):
                skills = project / relative
                main_session = skills / SKILL / 'references/main-session.md'
                with self.subTest(backend=relative):
                    self.assertTrue(reachable(skills / 'task-orchestrator/SKILL.md', main_session, skills))
                    self.assertTrue(reachable(skills / SKILL / 'SKILL.md', main_session, skills))
                    self.assertTrue(reachable(skills / SKILL / 'SKILL.md', skills / SKILL / 'references/handoff.md', skills))

    def test_cases_cover_the_required_scenarios_and_cite_real_lines(self):
        fixture = json.loads(CASES.read_text(encoding='utf-8'))
        ids = [case['id'] for case in fixture['cases']]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertLessEqual(REQUIRED_CASES, set(ids))
        self.assertEqual(set(ids), set(fixture['rubric']))
        for case in fixture['cases']:
            # A line number without its file could drift unchecked, so every citation names its path.
            self.assertNotRegex(fixture['rubric'][case['id']] + case['observations'], r'(?<!\.cs)[ (]line \d+')
            cited = re.findall(r'(src/[\w/]+\.cs)(?::| line )(\d+)', fixture['rubric'][case['id']] + case['observations'])
            for path, line in cited:
                with self.subTest(case=case['id'], cited=path + ':' + line):
                    self.assertIn((path, int(line)), CITED_LINES)
                    self.assertIn(CITED_LINES[path, int(line)], case['files'][path].splitlines()[int(line) - 1])

    def test_capture_delivers_the_guides_and_withholds_the_rubric(self):
        fixture = json.loads(CASES.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory(prefix='ase-meeting-capture-') as temporary:
            args = argparse.Namespace(output=Path(temporary) / 'capture', cases=CASES, repetitions=1,
                                      guide=[ROOT / 'skills' / SKILL, ROOT / 'skills/task-orchestrator/SKILL.md'])
            request = evaluation.capture(args)
        delivered = json.dumps(request, ensure_ascii=False)
        for case_id, criterion in fixture['rubric'].items():
            with self.subTest(case=case_id):
                self.assertNotIn(criterion, delivered)
        paths = {row['path'] for row in request['source_packet']['files']}
        self.assertLessEqual({'skills/meeting-copilot/SKILL.md', 'skills/meeting-copilot/references/handoff.md',
                              'skills/meeting-copilot/references/main-session.md', 'skills/task-orchestrator/SKILL.md'}, paths)


if __name__ == '__main__':
    unittest.main()
