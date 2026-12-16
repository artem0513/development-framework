import os
import sys
from unittest.mock import MagicMock, patch

from test_runner import TransportFixture, UNHURRIED_SECONDS
from ase.adapters.codex import CodexAdapter
from ase.adapters.copilot import CopilotAdapter
from ase.adapters.deepseek import DeepSeekAdapter, worker_args
from ase.adapters.deepseek_worker import KEY_VARIABLE
from ase.review.service import _build_backend_chains, _run_first_available, _run_sessions
from ase.runner import Runner, verify_receipt


class FakeContext:
    def __init__(self, missing=(), broken=()):
        self.missing, self.broken, self.built = set(missing), set(broken), []

    def _runner(self, task_id, role, backend):
        self.built.append(backend)
        if backend in self.missing:
            raise ValueError('CLI_NOT_INSTALLED: ' + backend)
        if backend in self.broken:
            raise ValueError('Absolute host-configured executable required')
        return 'runner:' + backend


def contract(**role_backends):
    return {'execution_policy': {'backend': 'codex', 'role_backends': role_backends}}


class BackendChainTests(TransportFixture):
    def setUp(self):
        super().setUp()
        for keys in (patch.dict('ase.child_environment._HELD', {}, clear=True), patch.dict(os.environ, {})):
            keys.start()
            self.addCleanup(keys.stop)
        os.environ.pop(KEY_VARIABLE, None)

    def runner(self, backend, case='success', **extra):
        return Runner(self.config(backend, case, **extra), self.base / 'artifacts')

    def unavailable(self):
        keyless = {'executable': sys.executable, 'executable_args': worker_args(), 'trusted_cwd': str(self.trusted)}
        return 'deepseek', Runner(keyless, self.base / 'artifacts'), DeepSeekAdapter()

    def test_an_unavailable_backend_hands_the_role_to_the_next(self):
        chain = [('copilot', None, None), self.unavailable(), ('codex', self.runner('codex'), CodexAdapter())]
        outcome = _run_first_available(chain, self.request(), UNHURRIED_SECONDS, lambda: False)
        receipt = outcome['receipt']
        self.assertEqual((receipt['backend'], outcome['result']['status']), ('codex', 'COMPLETE'), outcome)
        skipped = receipt['fallback_from']
        self.assertEqual([(row['backend'], row['blocker']) for row in skipped],
                         [('copilot', 'CLI_NOT_INSTALLED'), ('deepseek', 'API_KEY_MISSING')])
        self.assertTrue(verify_receipt(receipt)['valid'])
        self.assertTrue((self.base / 'artifacts' / skipped[1]['execution_id'] / 'receipt.json').is_file())

    def test_a_single_backend_runs_as_before(self):
        outcome = _run_first_available([('codex', self.runner('codex'), CodexAdapter())], self.request(),
                                       UNHURRIED_SECONDS, lambda: False)
        self.assertEqual(outcome['result']['status'], 'COMPLETE', outcome)
        self.assertNotIn('fallback_from', outcome['receipt'])

    def test_a_session_that_started_is_never_repeated_on_another_backend(self):
        later = MagicMock()
        chain = [('codex', self.runner('codex', 'exit'), CodexAdapter()), ('copilot', later, CopilotAdapter())]
        outcome = _run_first_available(chain, self.request(), UNHURRIED_SECONDS, lambda: False)
        self.assertEqual((outcome['result']['status'], outcome['result']['blocker']), ('BLOCKED', 'PROCESS_FAILED'))
        later.run.assert_not_called()

    def test_with_no_available_backend_the_last_blocker_stays_and_names_the_earlier_ones(self):
        missing = self.runner('codex', executable=str(self.base / 'missing-cli.exe'))
        chain = [self.unavailable(), ('codex', missing, CodexAdapter())]
        receipt = _run_first_available(chain, self.request(), UNHURRIED_SECONDS, lambda: False)['receipt']
        self.assertEqual((receipt['backend'], receipt['status'], receipt['error']), ('codex', 'BLOCKED', 'CLI_NOT_INSTALLED'))
        self.assertEqual([row['backend'] for row in receipt['fallback_from']], ['deepseek'])

    def test_a_stop_request_ends_the_chain(self):
        later = MagicMock()
        chain = [self.unavailable(), ('codex', later, CodexAdapter())]
        outcome = _run_first_available(chain, self.request(), UNHURRIED_SECONDS, lambda: True)
        self.assertEqual((outcome['receipt']['backend'], outcome['result']['status']), ('deepseek', 'BLOCKED'))
        later.run.assert_not_called()

    def test_a_backend_that_used_up_the_time_ends_the_chain(self):
        later = MagicMock()
        slow = ('codex', self.runner('codex', 'slow-probes'), CodexAdapter())
        outcome = _run_first_available([slow, ('copilot', later, CopilotAdapter())], self.request(), 1, lambda: False)
        self.assertEqual((outcome['receipt']['backend'], outcome['result']['status']), ('codex', 'BLOCKED'))
        later.run.assert_not_called()

    def test_parallel_roles_each_fall_back_on_their_own(self):
        class Context:
            def _stop_requested(self, task_id):
                return False
        planned = [(role, [self.unavailable(), ('codex', self.runner('codex'), CodexAdapter())], self.request(role))
                   for role in ('ac', 'review')]
        results, error = _run_sessions(Context(), 'task', planned, UNHURRIED_SECONDS)
        self.assertIsNone(error)
        for role in ('ac', 'review'):
            receipt = results[role]['receipt']
            self.assertEqual((receipt['backend'], receipt['status']), ('codex', 'COMPLETE'), receipt)
            self.assertEqual([row['backend'] for row in receipt['fallback_from']], ['deepseek'])

    def test_an_uninstalled_cli_is_skipped_only_while_another_backend_remains(self):
        context = FakeContext(missing={'claude'})
        chains = _build_backend_chains(context, 'task', contract(review=['claude', 'deepseek'], ac='deepseek'))
        self.assertEqual([(name, runner) for name, runner, _ in chains['review']],
                         [('claude', None), ('deepseek', 'runner:deepseek')])
        self.assertEqual(chains['review'][1][2].name, 'deepseek')
        self.assertEqual([(name, runner) for name, runner, _ in chains['ac']], [('deepseek', 'runner:deepseek')])
        self.assertEqual(sorted(context.built), ['claude', 'deepseek'])
        with self.assertRaisesRegex(ValueError, 'CLI_NOT_INSTALLED: claude'):
            _build_backend_chains(FakeContext(missing={'claude'}), 'task', contract(review=['claude']))
        with self.assertRaisesRegex(ValueError, 'Absolute host-configured'):
            _build_backend_chains(FakeContext(broken={'claude'}), 'task', contract(review=['claude', 'codex']))
