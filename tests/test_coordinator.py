from contextlib import closing
import copy
import json
import tempfile
import subprocess
import sys
from pathlib import Path
import unittest

from test_delegations import prepare
from ase.coordinator import Coordinator


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ase-lead-')
        self.addCleanup(self.temp.cleanup)
        self.store = prepare(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.service = Coordinator(self.store)
        self.endpoint = {'backend': 'codex', 'thread_id': 'original-main', 'host_id': 'local'}

    def bind(self):
        return self.service.bind('delegated', self.endpoint,
            user_message_ref='test:owner-asks-return-to-main', expected_revision=0)

    def test_binding_cannot_silently_redirect_original_chat(self):
        with self.assertRaisesRegex(ValueError, 'not bound'):
            self.service._owner('delegated')
        bound = self.bind()
        for change in ({'thread_id': 'another-chat'}, {'backend': 'claude'}):
            with self.assertRaisesRegex(ValueError, 'immutable'):
                self.service.bind('delegated', {**self.endpoint, **change},
                    user_message_ref='test:unsolicited-redirect', expected_revision=bound['revision'])
        with self.assertRaisesRegex(ValueError, 'Keep the original'):
            self.service.bind_local('delegated', backend='codex', user_message_ref='test:redirect', expected_revision=bound['revision'])
        with self.assertRaisesRegex(ValueError, 'Stale'):
            self.service.bind('delegated', self.endpoint, user_message_ref='test:again', expected_revision=0)
        self.assertEqual(self.service._owner('delegated', 'original-main')['destination'], self.endpoint)
        with self.assertRaisesRegex(ValueError, 'original coordinator thread'):
            self.service._owner('delegated', 'worker')

    def test_a_local_lead_needs_no_provider_chat_id_and_keeps_its_identity(self):
        owner = self.service.bind_local('delegated', backend='copilot',
            user_message_ref='test:original-local-lead', expected_revision=0)
        destination = owner['payload']['destination']
        self.assertEqual((destination['transport'], destination['backend']), ('local', 'copilot'))
        self.assertEqual(self.service.bind_local('delegated', backend='copilot',
            user_message_ref='test:original-local-lead', expected_revision=owner['revision']), owner)
        with self.assertRaisesRegex(ValueError, 'Keep the original'):
            self.service.bind_local('delegated', backend='claude', user_message_ref='test:other', expected_revision=owner['revision'])

    def test_a_child_task_shares_the_lead_of_its_root_and_another_root_or_project_has_its_own(self):
        from ase.tasks import TaskService
        tasks = TaskService(self.store)
        original = tasks.snapshot('delegated')['contract']
        tasks.create({'id': 'other-root', **copy.deepcopy(original)})
        tasks.create({'id': 'child-result', **copy.deepcopy(original), 'parent_task_id': 'delegated', 'parent_stage_id': 'draft'})
        bound = self.bind()
        self.assertEqual(self.service.bind('child-result', self.endpoint, user_message_ref='test:child',
                                           expected_revision=bound['revision']), bound)
        other = {**self.endpoint, 'thread_id': 'other-main'}
        self.service.bind('other-root', other, user_message_ref='test:other-original-lead', expected_revision=0)
        self.assertEqual(self.service._owner('other-root')['destination'], other)
        self.assertEqual(self.service._owner('delegated')['destination'], self.endpoint)
        base = Path(self.temp.name) / 'second-project'
        base.mkdir()
        with closing(prepare(base)) as second:
            with self.assertRaisesRegex(ValueError, 'not bound'):
                Coordinator(second)._owner('delegated')

    def test_legacy_prerequisite_snapshot_keeps_existing_binding_shape(self):
        from ase.tasks import TaskService
        from ase.workflow import WorkflowController
        task = TaskService(self.store).snapshot('delegated')
        controller = WorkflowController(self.store)
        controller._save('stage', 'delegated:draft', {'state': 'COMPLETED',
            'contract_hash': task['contract_hash'], 'proposal_hash': task['proposal_hash']})
        observed = controller._prerequisite_current_inputs(task, 'draft')
        self.assertNotIn('test_adequacy_sha256', observed)

    def test_the_cli_binds_the_chat_with_and_without_a_provider_id(self):
        def run(*args):
            done = subprocess.run([sys.executable, '-B', '-m', 'ase', '--repo', str(self.store.repo), '--home',
                                   str(self.store.state_home), 'events', *args], capture_output=True, text=True)
            return done.returncode, json.loads(done.stdout)
        config = Path(self.temp.name) / 'endpoint.json'
        config.write_text(json.dumps(self.endpoint), encoding='utf-8')
        code, bound = run('bind', 'delegated', '--file', str(config), '--user-message-ref', 'test:original-chat', '--expected-revision', '0')
        self.assertEqual((code, bound['payload']['destination']), (0, self.endpoint))
        from ase.tasks import TaskService
        tasks = TaskService(self.store)
        tasks.create({'id': 'other-root', **copy.deepcopy(tasks.snapshot('delegated')['contract'])})
        code, bound = run('bind-local', 'other-root', '--backend', 'claude', '--user-message-ref', 'test:chat', '--expected-revision', '0')
        self.assertEqual((code, bound['payload']['destination']['transport']), (0, 'local'))


if __name__ == '__main__':
    unittest.main()
