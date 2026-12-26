"""Protocol-only subprocess fixtures; these are not independent model judgments."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import ase.runner
from ase.runner import Runner, verify_receipt
from ase.adapters.codex import CodexAdapter
from ase.protocol import validate_payload


SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["PASS", "FAIL"]}},
          "required": ["verdict"], "additionalProperties": False}


# Modules whose import runs `from .runner import ... verify_receipt`; several are imported lazily.
COPIES_VERIFY_RECEIPT_AT_IMPORT = ('ase.action_evidence', 'ase.candidate_capture', 'ase.evidence.packets', 'ase.gates',
                                   'ase.lead_inputs', 'ase.lead_review', 'ase.local_edit_intent', 'ase.testing.adequacy',
                                   'ase.workflow')


@contextmanager
def patched_verify_receipt(**double):
    """Patch ase.runner.verify_receipt without leaving the double in modules imported meanwhile.

    A module first imported inside the patch binds the double through `from ..runner import
    verify_receipt` and kept it for the rest of the process, so later tests in that process
    saw protocol-only receipts as independent ones. Loading those modules first keeps every one
    of them on the real function inside the patch too, whatever ran earlier in the process;
    calls that import verify_receipt when they run still see the double.
    """
    import importlib
    for name in COPIES_VERIFY_RECEIPT_AT_IMPORT:
        importlib.import_module(name)
    real = ase.runner.verify_receipt
    with patch('ase.runner.verify_receipt', **double) as replaced:
        try:
            yield replaced
        finally:
            for module in list(sys.modules.values()):
                if getattr(module, '__name__', '').startswith('ase.') and getattr(module, 'verify_receipt', None) is replaced:
                    module.verify_receipt = real


# A probe the deadline must cut short: a runner that waited for it to end would take this long, far beyond what a
# loaded machine adds to a cut launch.
SLOW_PROBE_SECONDS = 30
FIXTURE = f'SLOW_PROBE_SECONDS = {SLOW_PROBE_SECONDS}\n' + r'''
import json, os, pathlib, subprocess, sys, time, uuid
case, backend, *args = sys.argv[1:]
with pathlib.Path('invocations.jsonl').open('a') as log:
 log.write(json.dumps(args) + '\n')
def dump(value):
 return json.dumps(value).replace('"OVERFLOW_EXPONENT"', '1e999')
flags = {
 "codex": "--ignore-user-config --ephemeral --sandbox --skip-git-repo-check --cd --output-schema --output-last-message --json",
 "claude": "--safe-mode --tools --strict-mcp-config --mcp-config --no-session-persistence --output-format --json-schema",
 "copilot": "--output-format --no-custom-instructions --disable-builtin-mcps --no-auto-update --no-ask-user --no-experimental --no-bash-env --deny-tool"
}
if args == ['--version']:
 if case in {'cancel-version','slow-probes','shared-budget','fitting-budget'}:
  if case == 'cancel-version': pathlib.Path('probe.ready').touch()
  time.sleep(SLOW_PROBE_SECONDS if case == 'slow-probes' else 0.35 if case == 'cancel-version' else 0.1 if case == 'shared-budget' else 0.02)
 print(backend + ' protocol-fixture-1'); sys.exit()
if args == (['exec','--help'] if backend == 'codex' else ['--help']):
 if case in {'cancel-help','slow-probes','shared-budget','fitting-budget'}:
  if case == 'cancel-help': pathlib.Path('probe.ready').touch()
  time.sleep(SLOW_PROBE_SECONDS if case == 'slow-probes' else 0.35 if case == 'cancel-help' else 0.1 if case == 'shared-budget' else 0.02)
 print(flags[backend]); sys.exit()
if case == 'close-stdin':
 sys.stdin.close(); os.close(0); time.sleep(0.5); input_text = 'REQUEST (unread)'
else:
 input_text = sys.stdin.read()
stdin_backend = backend == 'codex' or (backend == 'claude' and case != 'legacy-argv')
assert bool(input_text) == stdin_backend, 'inherited or missing input'
if stdin_backend: assert 'REQUEST' in input_text, 'prompt not on stdin'
canary = pathlib.Path('.backend-startup.py')
if canary.exists(): exec(canary.read_text())
if case == 'sleep':
 child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
 pathlib.Path('descendant.pid').write_text(str(child.pid))
 time.sleep(30)
if case == 'flood':
 while True: print('x' * 4096, flush=True)
if case in {'shared-budget','fitting-budget'}: time.sleep(0.15 if case == 'shared-budget' else 0.02)
payload = {'verdict':'PASS'}
if case == 'large-integer': payload = {'verdict':10**400}
if case == 'overflow-float': payload = {'verdict':'OVERFLOW_EXPONENT'}
if case == 'schema': payload = {'verdict':True}
if case == 'numeric-mismatch': payload = {'count':1}
if case == 'coverage': payload = {'verdict':'PASS','missing_coverage':['service integration not observed']}
if case == 'plain': print('PASS'); sys.exit()
sid = str(uuid.uuid4())
if backend == 'codex':
 expected = ['exec','--ignore-user-config','--ephemeral','--sandbox','read-only','--skip-git-repo-check','--cd',os.getcwd(),'--output-schema',args[9],'--output-last-message',args[11],'--json','-']
 assert args == expected, repr(args)
 assert json.loads(pathlib.Path(args[9]).read_text())['type'] == 'object'
 pathlib.Path(args[11]).write_text(dump(payload))
 if case == 'overfinal': pathlib.Path(args[11]).write_bytes(b'x' * 65536)
 print(json.dumps({'type':'thread.started','thread_id':sid}))
 print(json.dumps({'type':'turn.started'}))
 malformed = {'malformed-item-null':{'type':'item.completed','item':None},
              'malformed-item-list':{'type':'item.completed','item':[]},
              'malformed-item-type':{'type':'item.completed','item':{'type':[]}},
              'malformed-event-null':{'type':None}, 'malformed-event-list':{'type':[]}}
 if case in malformed: print(json.dumps(malformed[case]))
 if case == 'tool': print(json.dumps({'type':'item.completed','item':{'type':'command_execution','command':'echo unsafe','exit_code':0}}))
 message = {'verdict':'FAIL'} if case == 'mismatch' else {'count':True} if case == 'numeric-mismatch' else payload
 print(dump({'type':'item.completed','item':{'type':'agent_message','text':dump(message)}}))
 if case != 'truncated': print(json.dumps({'type':'turn.completed','usage':{}}))
elif backend == 'claude':
 expected = ['--safe-mode','--tools','','--strict-mcp-config','--mcp-config','{"mcpServers":{}}','--no-session-persistence','--output-format','json','--json-schema',args[10],'-p', *(args[-1:] if case == 'legacy-argv' else [])]
 assert args == expected, repr(args)
 result = {'type':'result','subtype':'success','is_error':False,'session_id':sid,'result':'PASS','permission_denials':[]}
 if case != 'missing': result['structured_output'] = payload
 if case == 'denied': result['permission_denials'] = [{'tool_name':'Bash','tool_input':{'command':'write'}}]
 print(dump(result))
else:
 expected = ['--output-format','json','--no-custom-instructions','--disable-builtin-mcps','--no-auto-update','--no-ask-user','--no-experimental','--no-bash-env','--deny-tool','shell,write,read,url,memory','-p',args[-1]]
 assert args == expected, repr(args)
 print(json.dumps({'type':'assistant.message','data':{'content':json.dumps(payload)}}))
 if case != 'truncated': print(dump({'type':'unknown.result' if case == 'unknown' else 'result','subtype':'success','is_error':False,'session_id':sid,'result':dump(payload)}))
 if case == 'malformed': print('{bad json')
if case == 'exit': sys.exit(9)
'''


# Budget for a fixture run whose outcome is not a timeout. The runner spends one budget on three Python launches
# (version probe, help probe, role); a loaded machine has stretched them past three seconds. Tests of the timeout
# itself keep their own short budgets.
UNHURRIED_SECONDS = 20


class SessionFailureTests(unittest.TestCase):
    def failure(self, result, stdout='', stderr='', **receipt):
        with tempfile.TemporaryDirectory(prefix='ase-failure-') as folder:
            for name, text in (('result.json', json.dumps(result)), ('stdout.jsonl', stdout), ('stderr.log', stderr)):
                if text is not None:
                    Path(folder, name).write_text(text, encoding='utf-8')
            with self.assertRaises(ValueError) as refused:
                verify_receipt({'receipt_version': 2, 'status': 'BLOCKED', 'artifact_root': str(Path(folder).resolve()), **receipt})
        return str(refused.exception).removeprefix('The session did not complete: ')

    def test_a_failed_session_is_refused_with_the_words_of_its_backend(self):
        limit = 'You have reached your limit, try again at 3:10 PM.'
        started, noise = json.dumps({'type': 'thread.started', 'thread_id': 't'}), 'WARN plugin sync failed'
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': True, 'result': 'The login has ended.', 'session_id': 's'}
        refusal = {'type': 'result', 'is_error': True, 'error': json.dumps({'error': {'message': 'Invalid key', 'code': 'x'}})}
        answer = {'type': 'result', 'is_error': False, 'result': '{"verdict": true}'}
        several = {'type': 'result', 'subtype': 'error_max_turns', 'is_error': True, 'errors': ['No valid answer', 'Gave up']}
        spoken = {'type': 'item.completed', 'message': 'The code is fine.'}
        for result, stdout, stderr, expected in (
                ({'blocker': 'PROCESS_FAILED', 'terminal': None}, '\n'.join([
                    started, json.dumps({'type': 'error', 'message': limit}),
                    json.dumps({'type': 'turn.failed', 'error': {'message': limit}})]), noise, 'PROCESS_FAILED: ' + limit),
                ({'blocker': 'PROCESS_FAILED', 'terminal': None}, '\n'.join([started, json.dumps({'type': 'error', 'message': limit})]), noise,
                 'PROCESS_FAILED: ' + limit),
                ({'blocker': 'PROCESS_FAILED', 'terminal': None}, started, noise + '\nError: Input  is too long\n\n',
                 'PROCESS_FAILED: Error: Input is too long'),
                ({'blocker': 'PROCESS_FAILED', 'terminal': envelope}, json.dumps(envelope), noise, 'PROCESS_FAILED: The login has ended.'),
                ({'blocker': 'BACKEND_ERROR', 'terminal': refusal}, json.dumps(refusal), '', 'BACKEND_ERROR: Invalid key'),
                ({'blocker': 'BACKEND_ERROR', 'terminal': several}, json.dumps(several), '', 'BACKEND_ERROR: No valid answer; Gave up'),
                ({'blocker': 'PROCESS_FAILED', 'terminal': None}, '\n'.join([
                    json.dumps({'type': 'error', 'message': 'Reconnecting'}), json.dumps({'type': 'error', 'message': limit}),
                    json.dumps(spoken), '[1]', '"text"', '{broken']), noise, 'PROCESS_FAILED: ' + limit),
                ({'blocker': 'SCHEMA_INVALID', 'terminal': answer}, json.dumps(answer), noise, 'SCHEMA_INVALID'),
                ({'blocker': 'PROCESS_CANCELLED', 'terminal': None}, started, noise, 'PROCESS_CANCELLED'),
                ({'blocker': 'API_KEY_MISSING', 'terminal': None}, None, None, 'API_KEY_MISSING'),
                ({'blocker': 'PROCESS_FAILED', 'terminal': None}, 'plain text', '', 'PROCESS_FAILED')):
            with self.subTest(expected=expected, stdout=stdout):
                self.assertEqual(self.failure(result, stdout, stderr), expected)

    def test_the_words_are_short_and_hold_no_secret_and_an_unreadable_session_keeps_the_plain_refusal(self):
        failed = {'blocker': 'PROCESS_FAILED', 'terminal': None}
        self.assertNotIn('ghp_', self.failure(failed, '', 'refused for ghp_' + 'a1' * 20))
        self.assertEqual(len(self.failure(failed, '', 'x' * 5000)), len('PROCESS_FAILED: ') + 300)
        self.assertEqual(self.failure({}, '', 'x'), 'No completed v2 subprocess receipt')
        self.assertEqual(self.failure({'blocker': 'PROCESS_FAILED'}, '', 'x'), 'PROCESS_FAILED')
        self.assertEqual(self.failure(failed, error='The paging file is too small'), 'PROCESS_FAILED: The paging file is too small')
        self.assertEqual(self.failure(failed, error='PROCESS_FAILED'), 'PROCESS_FAILED')
        for receipt in (None, {}, {'receipt_version': 1, 'status': 'COMPLETE'}):
            with self.subTest(receipt=receipt), self.assertRaisesRegex(ValueError, 'No completed v2 subprocess receipt'):
                verify_receipt(receipt)


    def test_no_words_of_a_backend_can_stop_the_record_that_quotes_them(self):
        from ase.state import encode, text
        failed = {'blocker': 'PROCESS_FAILED', 'terminal': None}
        for stdout, stderr, expected in (
                ('', 'E\0r\0r\0o\0r\0', 'PROCESS_FAILED: Error'), ('', 'a\x1b[31mred', 'PROCESS_FAILED: a [31mred'),
                (json.dumps({'type': 'error', 'message': 'broken \ud83d sign'}), '', 'PROCESS_FAILED: broken sign'),
                ('', '401 invalid token: Bearer ' + 'eyJhbGciOiJIUzI1NiJ9.abc', 'PROCESS_FAILED: 401 invalid [REDACTED]'),
                ('', 'Unexpected token: "<html" in the answer', 'PROCESS_FAILED: Unexpected token: <html in the answer'),
                ('', 'refused {"access_token":"' + 'abcdEFGH1234ijkl5678' + '"}', 'PROCESS_FAILED: refused {access_[REDACTED]'),
                ('', 'password: token: secret: ' + 'abcdefgh12345', 'PROCESS_FAILED'),
                ('{"error":' * 3000 + '1' + '}' * 3000, '', 'PROCESS_FAILED')):
            with self.subTest(stdout=stdout[:60], stderr=stderr):
                named = self.failure(failed, stdout, stderr)
                self.assertEqual(text(named, 'summary'), named)
                self.assertEqual(text(encode({'summary': named}), 'record'), encode({'summary': named}))
                self.assertEqual(named, expected)


class TransportFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ase-transport-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.trusted = self.base / "trusted"
        self.trusted.mkdir()
        self.target = self.base / "target"
        self.target.mkdir()
        self.fixture = self.base / "fixture.py"
        self.fixture.write_text(FIXTURE, encoding="utf-8")

    def config(self, backend="codex", case="success", **extra):
        return {"executable": sys.executable, "executable_args": [str(self.fixture), case, backend],
                "trusted_cwd": str(self.trusted), "protocol_only": True, **extra}

    def request(self, role="ac"):
        return {"role": role, "project": {"root": str(self.target)}, "schema": SCHEMA,
                "bindings": {"fingerprint": "a" * 64, "contract_sha256": "b" * 64,
                             "proposal_sha256": "c" * 64, "plan_sha256": "d" * 64, "check_sha256": "e" * 64},
                "source_packet": {"requirements": ["Return one real verdict"],
                    "files": [{"path": "app.py", "content": "value = 1\n",
                               "sha256": "585c93666fcb046b7b264d3fa73202aa2a38254ae82a4b3ba19e873c2d5a9886"}],
                    "coverage": {"scope": "app.py fixture", "included": ["app.py"], "missing": []}}}

    def run_backend(self, adapter=None, backend="codex", case="success", *, timeout=UNHURRIED_SECONDS, **config):
        return Runner(self.config(backend, case, **config), self.base / "artifacts").run(
            adapter or CodexAdapter(), self.request(), timeout=timeout)

    def request_with_prompt_length(self, characters):
        """A request whose complete policy-bound prompt has exactly the given length."""
        from ase.protocol import packet_prompt
        from ase.runtime_policy import bind_policy
        def sized(body):
            request = self.request()
            request["source_packet"]["files"][0].update(content=body, sha256=hashlib.sha256(body.encode()).hexdigest())
            return request
        base = len(packet_prompt(bind_policy(sized(""))))
        request = sized("x" * (characters - base))
        self.assertEqual(len(packet_prompt(bind_policy(request))), characters)
        return request

    def assert_no_execution_artifacts(self, artifacts):
        self.assertEqual([path for path in artifacts.rglob("*") if path.is_dir()] if artifacts.exists() else [], [])
        self.assertEqual(list(artifacts.rglob("request.json")) if artifacts.exists() else [], [])


class RunnerTests(TransportFixture):
    def test_verified_identity_comes_from_captured_purpose_schema_stage_and_plan(self):
        request = self.request('review')
        request['project']['project_id'] = 'fixture-project'
        request['handoff'] = {'purpose': 'test_adequacy', 'stage_id': 'implement', 'test_plan_sha256': 'f' * 64}
        run = Runner(self.config(), self.base / 'artifacts').run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)
        identity = verify_receipt(run['receipt']).get('request_identity')
        self.assertEqual(identity, {'role': 'review', 'purpose': 'test_adequacy', 'stage_id': 'implement',
            'schema_sha256': hashlib.sha256(json.dumps(SCHEMA, sort_keys=True, ensure_ascii=False,
                separators=(',', ':')).encode()).hexdigest(), 'project_id': 'fixture-project', 'test_plan_sha256': 'f' * 64})

    def test_receipt_requires_real_subprocess(self):
        outcome = self.run_backend()
        self.assertEqual(outcome["result"]["status"], "COMPLETE", outcome)
        receipt = outcome["receipt"]
        self.assertGreater(receipt["pid"], 0)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["evidence_kind"], "protocol_only")
        self.assertTrue(verify_receipt(receipt, expected_bindings=self.request()["bindings"])["valid"])
        with self.assertRaises(ValueError): verify_receipt({"status":"PASS"})

    def test_two_fresh_roles_and_current_inputs(self):
        runner = Runner(self.config(), self.base / "artifacts")
        runs = [runner.run(CodexAdapter(), self.request(role), timeout=UNHURRIED_SECONDS) for role in ("implementation", "ac", "review")]
        self.assertEqual(len({r["receipt"]["execution_id"] for r in runs}), 3)
        self.assertEqual(len({r["receipt"]["session_id"] for r in runs}), 3)
        wrong = {**self.request()["bindings"], "fingerprint": "f" * 64}
        with self.assertRaises(ValueError): verify_receipt(runs[1]["receipt"], expected_bindings=wrong)

    def test_changed_output_or_request_hash_is_rejected(self):
        receipt = self.run_backend()["receipt"]
        path = Path(receipt["artifacts"]["stdout"]["path"])
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaises(ValueError): verify_receipt(receipt)
        receipt = self.run_backend()["receipt"]
        request_path = Path(receipt["artifacts"]["request"]["path"])
        request_path.write_text('{}', encoding="utf-8")
        with self.assertRaises(ValueError): verify_receipt(receipt)

    def test_plain_pass_nonzero_schema_and_truncated_stream_block(self):
        for case in ("plain", "exit", "schema", "truncated", "mismatch", "tool"):
            with self.subTest(case=case):
                outcome = self.run_backend(case=case)
                self.assertEqual(outcome["result"]["status"], "BLOCKED", outcome)
                with self.assertRaises(ValueError): verify_receipt(outcome["receipt"])

    def test_timeout_and_output_cap_bound_real_children(self):
        # The sleep role and its descendant sleep 30 s. Its 10 s budget leaves the probes room on a loaded machine and
        # still ends both well before that; 15 s allows 5 s to kill the tree. Flood must stop on its cap before that.
        for case, config, timeout in (("sleep", {}, 10), ("flood", {"max_output_bytes": 8192}, UNHURRIED_SECONDS)):
            with self.subTest(case=case):
                result = self.run_backend(case=case, timeout=timeout, **config)
                receipt = result["receipt"]
                self.assertEqual(result["result"]["status"], "BLOCKED")
                self.assertTrue(receipt["timed_out"] if case == "sleep" else receipt["output_limited"])
                self.assertLess(receipt["duration_seconds"], 15)
                self.assertLessEqual(Path(receipt["artifacts"]["stdout"]["path"]).stat().st_size, config.get("max_output_bytes", 1048576))
                if case == 'sleep':
                    pid = int((self.trusted / 'descendant.pid').read_text())
                    if os.name == 'nt':
                        import ctypes
                        from ctypes import wintypes
                        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                        kernel.OpenProcess.restype = wintypes.HANDLE
                        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                        handle = kernel.OpenProcess(0x1000, False, pid)
                        if handle:
                            try:
                                code = wintypes.DWORD()
                                self.assertTrue(kernel.GetExitCodeProcess(handle, ctypes.byref(code)))
                                self.assertNotEqual(code.value, 259, 'timed out descendant remains active')
                            finally: kernel.CloseHandle(handle)
                    else:
                        status = Path(f'/proc/{pid}/stat')
                        if status.exists(): self.assertEqual(status.read_text().split()[2], 'Z')

    def test_source_packet_hash_coverage_and_size_are_required(self):
        for change in ("hash", "coverage", "size"):
            request = self.request()
            if change == "hash": request["source_packet"]["files"][0]["sha256"] = "0" * 64
            if change == "coverage": del request["source_packet"]["coverage"]
            if change == "size": request["handoff"] = "x" * 3000000
            with self.subTest(change=change), self.assertRaises(ValueError):
                Runner(self.config(), self.base / "artifacts").run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)

    def test_large_codex_packet_uses_owned_input_and_preserves_exact_hash(self):
        request = self.request()
        content = 'value = 1\n' * 6000
        request['source_packet']['files'][0].update(content=content, sha256=hashlib.sha256(content.encode()).hexdigest())
        result = Runner(self.config(), self.base / 'artifacts').run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)
        self.assertEqual(result['result']['status'], 'COMPLETE', result)
        receipt = result['receipt']
        prompt = Path(receipt['artifacts']['stdin']['path']).read_bytes()
        self.assertGreater(len(prompt), 40000)
        self.assertEqual(receipt['stdin_sha256'], hashlib.sha256(prompt).hexdigest())
        self.assertEqual(receipt['argv'][-1], '-')

    def test_schema_rejects_unsupported_constraints_and_bool_integer(self):
        self.assertEqual(validate_payload({"verdict":"PASS"}, SCHEMA)["status"], "VALID")
        self.assertEqual(validate_payload(1, {"type":"integer", "multipleOf":2})["status"], "BLOCKED")
        self.assertEqual(validate_payload(True, {"type":"integer"})["status"], "INVALID")
        self.assertEqual(validate_payload({}, {"type":"object", "properties":{"optional":{"$ref":"somewhere"}}})["status"], "BLOCKED")

    def test_diagnostic_role_uses_a_fresh_bounded_process(self):
        try:
            result = Runner(self.config(), self.base / 'artifacts').run(CodexAdapter(), self.request('diagnostic'), timeout=UNHURRIED_SECONDS)
        except ValueError as error:
            self.fail('Diagnostic role must be supported: ' + str(error))
        self.assertEqual(result['result']['status'], 'COMPLETE')
        self.assertEqual(result['receipt']['role'], 'diagnostic')

    def test_missing_absolute_cli_is_a_typed_blocker_without_role_process(self):
        config = self.config(executable=str(self.base / 'missing.exe'))
        try:
            result = Runner(config, self.base / 'artifacts').run(CodexAdapter(), self.request(), timeout=UNHURRIED_SECONDS)
        except ValueError as error:
            self.fail('Absent CLI must produce a typed unavailable result: ' + str(error))
        self.assertEqual(result['result']['blocker'], 'CLI_NOT_INSTALLED')
        self.assertIsNone(result['receipt']['pid'])

    def test_terminal_metadata_cannot_be_overridden(self):
        receipt = self.run_backend()['receipt']
        receipt['terminal'] = {'type':'turn.completed','fake':True}
        (Path(receipt['artifact_root']) / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')
        with self.assertRaises(ValueError): verify_receipt(receipt)

    def test_structured_final_and_stream_cannot_disagree_on_json_type(self):
        request = self.request()
        request['schema'] = {'type':'object','properties':{'count':{'type':'integer'}},'required':['count'],'additionalProperties':False}
        result = Runner(self.config(case='numeric-mismatch'), self.base / 'artifacts').run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)
        self.assertEqual(result['result']['status'], 'BLOCKED')
        self.assertEqual(result['result']['blocker'], 'OUTPUT_MISMATCH')

    def test_model_missing_coverage_is_exposed_without_synthesizing_semantic_pass(self):
        request = self.request()
        request['schema'] = {'type':'object','properties':{'verdict':{'type':'string'},'missing_coverage':{'type':'array','items':{'type':'string'}}},'required':['verdict','missing_coverage'],'additionalProperties':False}
        result = Runner(self.config(case='coverage'), self.base / 'artifacts').run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)
        self.assertEqual(result['result']['missing_coverage'], ['service integration not observed'])
        self.assertEqual(result['result']['payload']['verdict'], 'PASS')
        # COMPLETE is a protocol result. Only the parent semantic gate may approve.
        self.assertEqual(result['result']['status'], 'COMPLETE')

    def test_oversized_final_artifact_is_bounded_even_after_fast_exit(self):
        result = self.run_backend(case='overfinal', max_output_bytes=8192)
        self.assertEqual(result['result']['status'], 'BLOCKED')
        self.assertTrue(result['receipt']['output_limited'])
        raw = Path(result['receipt']['artifact_root']) / 'final.json'
        self.assertLessEqual(raw.stat().st_size, 8192)


class RunnerCaptureRegressionTests(TransportFixture):
    """Actual provider-shaped subprocesses, never semantic model judgments."""
    def assert_captured(self, outcome, status):
        receipt = outcome['receipt']
        root = Path(receipt['artifact_root'])
        self.assertEqual(outcome['result']['status'], status, outcome['result']['blocker'])
        self.assertEqual(json.loads((root / 'receipt.json').read_bytes()), receipt)
        self.assertEqual(json.loads((root / 'result.json').read_bytes()), outcome['result'])
        for artifact in receipt['artifacts'].values():
            raw = Path(artifact['path']).read_bytes()
            self.assertEqual(len(raw), artifact['bytes'])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), artifact['sha256'])
        if status == 'COMPLETE':
            self.assertTrue(verify_receipt(receipt)['valid'])
        else:
            with self.assertRaises(ValueError): verify_receipt(receipt)

    def adapters(self):
        from ase.adapters.claude import ClaudeAdapter
        from ase.adapters.copilot import CopilotAdapter
        return [('codex', CodexAdapter()), ('claude', ClaudeAdapter()), ('copilot', CopilotAdapter())]

    def test_child_that_closes_stdin_early_is_never_credited(self):
        for backend, adapter in (('codex', CodexAdapter()), ('claude', self.adapters()[1][1])):
            with self.subTest(backend=backend):
                request = self.request()
                body = 'y' * 600000
                request['source_packet']['files'][0].update(content=body, sha256=hashlib.sha256(body.encode()).hexdigest())
                outcome = Runner(self.config(backend, 'close-stdin'), self.base / ('artifacts-' + backend)).run(adapter, request, timeout=UNHURRIED_SECONDS)
                self.assertEqual(outcome['result']['status'], 'BLOCKED', outcome['result'])
                self.assertIn('not fully delivered', outcome['receipt']['error'] or '')

    def test_malformed_codex_shapes_keep_raw_and_blocked_receipts(self):
        for case in ('malformed-item-null', 'malformed-item-list', 'malformed-item-type',
                     'malformed-event-null', 'malformed-event-list'):
            with self.subTest(case=case):
                outcome = self.run_backend(case=case)
                self.assert_captured(outcome, 'BLOCKED')
                self.assertEqual(outcome['result']['blocker'], 'SESSION_PROTOCOL_INVALID')
                self.assertIn(b'turn.completed', Path(outcome['receipt']['artifacts']['stdout']['path']).read_bytes())

    def test_large_integer_and_large_bounds_round_trip_without_float_conversion(self):
        request = self.request()
        request['schema'] = {'type':'object', 'properties':{'verdict':{'type':'integer',
            'minimum':10**399, 'maximum':10**401}}, 'required':['verdict'], 'additionalProperties':False}
        outcome = Runner(self.config(case='large-integer'), self.base / 'artifacts').run(CodexAdapter(), request, timeout=UNHURRIED_SECONDS)
        self.assert_captured(outcome, 'COMPLETE')
        self.assertEqual(outcome['result']['payload']['verdict'], 10**400)

    def test_large_integer_wrong_type_is_a_captured_schema_failure(self):
        outcome = self.run_backend(case='large-integer')
        self.assert_captured(outcome, 'BLOCKED')
        self.assertEqual(outcome['result']['blocker'], 'SCHEMA_INVALID')

    def test_exponent_overflow_is_rejected_with_raw_output_and_receipt(self):
        for backend, adapter in self.adapters():
            with self.subTest(backend=backend):
                outcome = self.run_backend(adapter, backend, 'overflow-float')
                self.assert_captured(outcome, 'BLOCKED')
                self.assertIn(b'1e999', Path(outcome['receipt']['artifacts']['stdout']['path']).read_bytes())

    def test_pre_cancelled_capture_never_launches(self):
        from ase.runner import capture_process
        marker = self.trusted / 'unexpected-launch'
        outcome = capture_process([sys.executable, '-c', f'from pathlib import Path;Path({str(marker)!r}).touch()'],
            self.trusted, timeout=3, max_output_bytes=4096, cancel_requested=lambda: True)
        self.assertIsNone(outcome['pid'])
        self.assertTrue(outcome['cancelled'])
        self.assertFalse(marker.exists())

    def test_pre_cancelled_runner_never_probes_or_launches_role(self):
        for backend, adapter in self.adapters():
            with self.subTest(backend=backend):
                outcome = Runner(self.config(backend), self.base / 'artifacts').run(adapter, self.request(),
                    timeout=UNHURRIED_SECONDS, cancel_requested=lambda: True)
                self.assert_captured(outcome, 'BLOCKED')
                self.assertEqual(outcome['result']['blocker'], 'PROCESS_CANCELLED')
                self.assertIsNone(outcome['receipt']['pid'])
                self.assertTrue(outcome['receipt']['cancelled'])
                self.assertFalse((self.trusted / 'invocations.jsonl').exists())

    def test_copilot_live_guard_preserves_probe_cancellation(self):
        from ase.adapters.copilot import CopilotAdapter
        outcome = Runner(self.config('copilot', protocol_only=False), self.base / 'artifacts').run(
            CopilotAdapter(), self.request(), timeout=UNHURRIED_SECONDS, cancel_requested=lambda: True)
        self.assert_captured(outcome, 'BLOCKED')
        self.assertEqual(outcome['result']['blocker'], 'PROCESS_CANCELLED')
        self.assertIsNone(outcome['receipt']['pid'])

    def test_codex_prompt_over_native_limit_blocks_before_any_artifact(self):
        artifacts = self.base / 'artifacts'
        config = self.config(max_packet_bytes=2097152)
        with self.assertRaisesRegex(ValueError, '^CODEX_INPUT_TOO_LARGE'):
            Runner(config, artifacts).run(CodexAdapter(), self.request_with_prompt_length(1048577), timeout=UNHURRIED_SECONDS)
        self.assert_no_execution_artifacts(artifacts)
        self.assertFalse((self.trusted / 'invocations.jsonl').exists())

    def test_codex_prompt_at_native_limit_proceeds(self):
        config = self.config(max_packet_bytes=2097152)
        outcome = Runner(config, self.base / 'artifacts').run(CodexAdapter(), self.request_with_prompt_length(1048576), timeout=UNHURRIED_SECONDS)
        self.assertEqual(outcome['result']['status'], 'COMPLETE', outcome['result'])
        self.assertEqual(outcome['receipt']['artifacts']['stdin']['bytes'], 1048576)
        self.assertTrue(verify_receipt(outcome['receipt'])['valid'])

    def test_probe_deadline_blocks_before_help_or_role_launch(self):
        for backend, adapter in self.adapters():
            with self.subTest(backend=backend):
                log = self.trusted / 'invocations.jsonl'
                log.unlink(missing_ok=True)
                began = time.monotonic()
                outcome = Runner(self.config(backend, 'slow-probes'), self.base / 'artifacts').run(adapter,
                    self.request(), timeout=0.2)
                self.assert_captured(outcome, 'BLOCKED')
                self.assertEqual(outcome['result']['blocker'], 'PROCESS_TIMEOUT')
                self.assertIsNone(outcome['receipt']['pid'])
                self.assertTrue(outcome['receipt']['timed_out'])
                # The deadline may kill startup before the fixture writes its first log.
                calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
                self.assertIn(calls, ([], [['--version']]))
                # The deadline cut the probe: waiting for it would take SLOW_PROBE_SECONDS.
                self.assertLess(time.monotonic() - began, SLOW_PROBE_SECONDS / 2)

    def test_cancel_during_version_or_help_never_launches_next_process(self):
        for backend, adapter in self.adapters():
            for case in ('cancel-version', 'cancel-help'):
                with self.subTest(backend=backend, case=case):
                    ready = self.trusted / 'probe.ready'
                    ready.unlink(missing_ok=True)
                    log = self.trusted / 'invocations.jsonl'
                    log.unlink(missing_ok=True)
                    outcome = Runner(self.config(backend, case), self.base / 'artifacts').run(adapter,
                        self.request(), timeout=UNHURRIED_SECONDS, cancel_requested=ready.exists)
                    self.assert_captured(outcome, 'BLOCKED')
                    self.assertEqual(outcome['result']['blocker'], 'PROCESS_CANCELLED')
                    self.assertIsNone(outcome['receipt']['pid'])
                    calls = [json.loads(line) for line in log.read_text().splitlines()]
                    self.assertEqual(len(calls), 1 if case == 'cancel-version' else 2)

    def test_probes_and_role_share_one_remaining_timeout(self):
        for backend, adapter in self.adapters():
            with self.subTest(backend=backend):
                outcome = Runner(self.config(backend, 'shared-budget'), self.base / 'artifacts').run(adapter,
                    self.request(), timeout=0.35)
                self.assert_captured(outcome, 'BLOCKED')
                self.assertEqual(outcome['result']['blocker'], 'PROCESS_TIMEOUT')

    def test_small_successful_calls_and_legacy_probe_config_still_work(self):
        for backend, adapter in self.adapters():
            with self.subTest(backend=backend):
                self.assertTrue(adapter.probe(self.config(backend))['available'])
                outcome = Runner(self.config(backend, 'fitting-budget'), self.base / 'artifacts').run(adapter,
                    self.request(), timeout=UNHURRIED_SECONDS)
                self.assert_captured(outcome, 'COMPLETE')

    def test_workflow_preflight_uses_and_charges_remaining_active_budget(self):
        from ase.store import Store
        from ase.tasks import TaskService
        from ase.workflow import WorkflowController
        from ase.discovery import discover_capabilities, record_discovery
        from ase.state import read_record
        from test_task_contract_v2 import contract
        store = Store(self.target, self.base / 'state')
        self.addCleanup(store.close)
        tasks = TaskService(store)
        spec = contract()
        spec['execution_policy'] = {'active_time_budget_seconds':1}
        task = tasks.create(spec)
        task = tasks.propose(task['task_id'], {'summary':'Draft only', 'stage_ids':['draft']}, expected_revision=task['revision'])
        tasks.approve(task['task_id'], proposal_hash=task['proposal_hash'], user_message_ref='chat:approved', approved_stage_ids=['draft'])
        record_discovery(store, task['task_id'], discover_capabilities(store.project,
            scope={'resources':['guide.md']}, backend_config={}), expected_revision=0)
        controller = WorkflowController(store, Runner(self.config(case='slow-probes'), self.base / 'artifacts'))
        controller.charge_time(task['task_id'], 0.9)
        outcome = controller.run(task['task_id'])
        self.assertEqual(outcome['status'], 'BLOCKED')
        self.assertGreaterEqual(read_record(store.db, 'budget', task['task_id'])['payload']['active_seconds'], 1)
        self.assertEqual(outcome['blocked_reasons'], ['PROCESS_TIMEOUT'])
        log = self.trusted / 'invocations.jsonl'
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertIn(calls, ([], [['--version']]))


class AwaitExitTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'the recorded-without-waiting exit code is a Windows Popen behaviour')
    def test_exit_code_recorded_without_waiting_does_not_end_the_wait(self):
        from ase.runner import await_exit
        process = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'])
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        self.addCleanup(setattr, process, 'returncode', None)
        # Popen.kill() on a process a closed job is still ending records the code this way, without waiting.
        process.returncode = 0
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            await_exit(process, 0.5)
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        process.returncode = None
        process.kill()
        self.assertEqual(await_exit(process, 10), 1)  # Popen.kill() ends a Windows process with exit code 1

    def test_cancelled_execute_and_capture_wait_for_the_real_exit(self):
        from unittest import mock
        from ase import runner
        from ase.core import execute
        waited, original = [], runner.await_exit
        def recording(process, timeout):
            waited.append(process.pid)
            return original(process, timeout)
        code = "from pathlib import Path;import time;Path('ready').write_text('ready');time.sleep(30)"
        with tempfile.TemporaryDirectory() as name, mock.patch.object(runner, 'await_exit', recording):
            root = Path(name)
            marker = root / 'ready'
            self.assertTrue(execute([sys.executable, '-c', code], root, root / 'check.log', 20, cancel_requested=marker.exists)['cancelled'])
            marker.unlink()
            self.assertTrue(runner.capture_process([sys.executable, '-c', code], root, timeout=20, max_output_bytes=4096,
                                                   cancel_requested=marker.exists)['cancelled'])
        self.assertEqual(len(set(waited)), 2)


class PatchedVerifyReceiptTests(unittest.TestCase):
    def test_module_imported_inside_the_patch_gets_the_real_function_back(self):
        import types
        probe = types.ModuleType('ase.verify_receipt_probe')
        self.addCleanup(sys.modules.pop, probe.__name__, None)
        with patched_verify_receipt(return_value={'evidence_kind': 'independent_cli'}) as replaced:
            sys.modules[probe.__name__] = probe
            probe.verify_receipt = ase.runner.verify_receipt  # what a first `from ..runner import verify_receipt` binds
            self.assertIs(probe.verify_receipt, replaced)
            # Loaded before the patch, so its copy is the real function whatever ran earlier.
            self.assertIs(sys.modules['ase.testing.adequacy'].verify_receipt, verify_receipt)
        self.assertIs(probe.verify_receipt, verify_receipt)
        self.assertIs(ase.runner.verify_receipt, verify_receipt)

    def test_every_module_that_copies_verify_receipt_at_import_is_loaded_first(self):
        import re
        package = Path(ase.runner.__file__).parent
        copying = set()
        for path in package.rglob('*.py'):
            for names in re.findall(r'^from \.{1,2}runner import (\([^)]*\)|.*)', path.read_text(encoding='utf-8'), re.M):
                if re.search(r'\bverify_receipt\b', names):
                    copying.add('.'.join(('ase', *path.relative_to(package).with_suffix('').parts)))
        self.assertEqual(copying, set(COPIES_VERIFY_RECEIPT_AT_IMPORT))
