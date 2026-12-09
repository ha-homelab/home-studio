"""Pin the runner-acquisition retry a lost acceptance lane needs.

A GitHub-hosted macOS arm64 runner is sometimes never provisioned, so a lane of
`platform-acceptance.yml` is cancelled before its first step and the run keeps
that cancellation as its own failure, although its `Acceptance verdict` passed.
That run is started with the repository token, and events raised by that token
start no workflow run, so a `workflow_run` driver never fires: the verdict
dispatches `acceptance-acquisition.yml` explicitly when it tolerated the loss.
The driver then asks GitHub for the same runner again by re-running that run's
failed jobs, up to ten attempts.

These tests pin the dispatch trigger and its input, the write permission the
driver needs, one driver per run, the attempt cap the script itself declares,
and both sides of the handover: the verdict must request the driver and the
driver must call the script with the run it was given. The retry job keeps the
reviewed matrix out of its own hands: it re-runs the recorded lanes, it never
redefines them.
"""

import ast
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
WORKFLOWS = ROOT / '.github/workflows'
ACCEPTANCE = 'platform-acceptance.yml'
RETRY = 'acceptance-acquisition.yml'
SCRIPT = 'retry-acceptance-lanes.py'
VERDICT = 'acceptance-capacity.py'
SHA_PIN = re.compile(r'\A[^@\s]+@[0-9a-f]{40}\Z')
CHECKOUT = re.compile(r'\Aactions/checkout@[0-9a-f]{40}\Z')


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def retry_job():
    jobs = workflow(RETRY)['jobs']
    assert list(jobs) == ['retry'], list(jobs)
    return jobs['retry']


def step_commands(job):
    return [step for step in job['steps'] if 'run' in step]


def verdict_commands():
    """Every command of the acceptance verdict job that judges the matrix."""
    job = workflow(ACCEPTANCE)['jobs']['acceptance']
    return [step for step in job['steps'] if VERDICT in step.get('run', '')]


def script_defaults(option):
    """The default one option declares in the retry script itself.

    A default may be written as a literal or through the module constant that
    holds it, so both spellings are read instead of restating the number here.
    """
    tree = ast.parse((SCRIPTS / SCRIPT).read_text(encoding='utf-8'))
    constants = {node.targets[0].id: node.value.value
                 for node in tree.body
                 if isinstance(node, ast.Assign) and len(node.targets) == 1
                 and isinstance(node.targets[0], ast.Name)
                 and isinstance(node.value, ast.Constant)
                 and isinstance(node.value.value, int)}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'add_argument'):
            continue
        declared = next((argument.value for argument in node.args
                         if isinstance(argument, ast.Constant)
                         and argument.value == '--' + option), None)
        if declared is None:
            continue
        default = next((keyword.value for keyword in node.keywords
                        if keyword.arg == 'default'), None)
        if isinstance(default, ast.Name) and default.id in constants:
            return constants[default.id]
        assert isinstance(default, ast.Constant), option
        return default.value
    raise AssertionError(f'{SCRIPT} declares no --{option}')


class TriggerTests(unittest.TestCase):
    def test_the_driver_is_dispatched_and_never_reacts_to_another_event(self):
        document = workflow(RETRY)
        self.assertEqual(set(document['on']), {'workflow_dispatch'})
        for trigger in ('workflow_run', 'pull_request', 'pull_request_target', 'push',
                        'schedule', 'workflow_call'):
            with self.subTest(trigger=trigger):
                self.assertNotIn(trigger, document['on'])

    def test_the_dispatch_names_the_acceptance_run_it_retries(self):
        inputs = workflow(RETRY)['on']['workflow_dispatch']['inputs']
        self.assertEqual(list(inputs), ['run-id'])
        self.assertEqual(inputs['run-id']['required'], 'true')
        self.assertEqual(inputs['run-id']['type'], 'string')
        self.assertIn('Acceptance run', inputs['run-id']['description'])

    def test_one_driver_per_run_waits_instead_of_cancelling(self):
        document = workflow(RETRY)
        self.assertEqual(document['concurrency'],
                         {'group': 'acceptance-acquisition-${{ inputs.run-id }}',
                          'cancel-in-progress': 'false'})


class PermissionTests(unittest.TestCase):
    def test_the_workflow_reads_the_repository(self):
        self.assertEqual(workflow(RETRY)['permissions'], {'contents': 'read'})

    def test_only_the_retry_job_may_write_actions(self):
        self.assertEqual(retry_job()['permissions'],
                         {'contents': 'read', 'actions': 'write'})


class AttemptTests(unittest.TestCase):
    def test_the_retry_script_declares_the_ten_attempt_cap(self):
        self.assertTrue((SCRIPTS / SCRIPT).exists(), SCRIPT)
        self.assertEqual(script_defaults('max-attempts'), 10)

    def test_the_workflow_leaves_the_attempt_cap_to_the_script(self):
        command = step_commands(retry_job())[0]['run']
        self.assertNotIn('--max-attempts', command)

    def test_the_job_holds_one_attempt_and_the_wait_for_it_to_appear(self):
        job = retry_job()
        # One attempt per dispatch: the next driver is started by the verdict of
        # the attempt this job requests, so no job waits for the whole chain.
        self.assertEqual(job['timeout-minutes'], '30')
        self.assertEqual(job['runs-on'], 'ubuntu-24.04')
        settle = script_defaults('settle-timeout')
        self.assertLess(settle, 30 * 60, 'the script must stop before the job timeout')

    def test_the_job_has_no_matrix_or_called_acceptance_workflow(self):
        job = retry_job()
        for key in ('strategy', 'uses', 'needs', 'continue-on-error', 'if'):
            self.assertNotIn(key, job)
        references = [step.get('uses', '') for step in job['steps']]
        self.assertFalse(any('platform-acceptance' in reference for reference in references))


class CommandTests(unittest.TestCase):
    def test_the_step_asks_for_the_run_it_was_dispatched_for(self):
        commands = step_commands(retry_job())
        self.assertEqual(len(commands), 1)
        step = commands[0]
        self.assertEqual(step['env'],
                         {'GITHUB_TOKEN': '${{ github.token }}',
                          'RUN_ID': '${{ inputs.run-id }}'})
        self.assertEqual(step['run'],
                         'python3 scripts/retry-acceptance-lanes.py --run-id "$RUN_ID"')
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)

    def test_the_checkout_keeps_its_credentials_out_of_the_job(self):
        steps = retry_job()['steps']
        self.assertEqual(len(steps), 2)
        self.assertRegex(steps[0]['uses'], CHECKOUT)
        self.assertEqual(steps[0]['with'], {'persist-credentials': 'false'})

    def test_every_action_reference_is_a_full_commit(self):
        for step in retry_job()['steps']:
            reference = step.get('uses', '')
            if reference:
                with self.subTest(reference=reference):
                    self.assertRegex(reference, SHA_PIN)


class HandoverTests(unittest.TestCase):
    """The verdict requests this driver, and the driver retries that verdict's run."""

    def test_the_acceptance_verdict_requests_the_driver(self):
        commands = verdict_commands()
        self.assertEqual(len(commands), 1, commands)
        command = commands[0]['run']
        self.assertTrue(command.startswith('python3 scripts/' + VERDICT), command)
        self.assertIn('--start-acquisition', command)
        self.assertIn('--acquisition-ref main', command)

    def test_the_verdict_dispatch_dispatches_this_workflow_by_name(self):
        source = (SCRIPTS / VERDICT).read_text(encoding='utf-8')
        self.assertIn(RETRY, source)

    def test_the_verdict_keeps_the_token_the_dispatch_needs(self):
        commands = verdict_commands()
        self.assertEqual(commands[0]['env'], {'GITHUB_TOKEN': '${{ github.token }}'})
        job = workflow(ACCEPTANCE)['jobs']['acceptance']
        self.assertEqual(job['permissions'], {'contents': 'read', 'actions': 'write'})


if __name__ == '__main__':
    unittest.main()
