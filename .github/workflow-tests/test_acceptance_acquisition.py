"""Pin the runner-acquisition retry a lost acceptance lane needs.

A GitHub-hosted macOS arm64 runner is sometimes never provisioned, so a lane of
`platform-acceptance.yml` is cancelled before its first step and the run keeps
that cancellation as its own failure, although its `Acceptance verdict` passed.
`acceptance-acquisition.yml` therefore watches each completed acceptance run and
asks GitHub for the same runner again by re-running that run's failed jobs, up to
ten attempts. These tests pin the trigger, the write permission it needs, the one
driver per run, the attempt cap the script itself declares, and that the retry
job keeps the reviewed matrix out of its own hands: it re-runs the recorded
lanes, it never redefines them.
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
SHA_PIN = re.compile(r'\A[^@\s]+@[0-9a-f]{40}\Z')
CHECKOUT = re.compile(r'\Aactions/checkout@[0-9a-f]{40}\Z')
# The workflow-run title of the workflow it watches: GitHub matches this name
# exactly, so a rename of that workflow must move this trigger with it.
WATCHED = 'Cross-platform acceptance'


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def retry_job():
    jobs = workflow(RETRY)['jobs']
    assert list(jobs) == ['retry'], list(jobs)
    return jobs['retry']


def step_commands(job):
    return [step for step in job['steps'] if 'run' in step]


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
    def test_the_driver_reacts_to_a_completed_acceptance_run_only(self):
        document = workflow(RETRY)
        self.assertEqual(set(document['on']), {'workflow_run'})
        self.assertEqual(document['on']['workflow_run'],
                         {'workflows': [WATCHED], 'types': ['completed']})
        for trigger in ('pull_request', 'pull_request_target', 'push', 'schedule',
                        'workflow_dispatch', 'workflow_call'):
            self.assertNotIn(trigger, document['on'])

    def test_the_watched_name_is_the_acceptance_workflow_name(self):
        self.assertEqual(workflow(ACCEPTANCE)['name'], WATCHED)

    def test_a_successful_run_is_never_retried(self):
        self.assertEqual(retry_job()['if'],
                         "${{ github.event.workflow_run.conclusion != 'success' }}")

    def test_one_driver_per_run_waits_instead_of_cancelling(self):
        document = workflow(RETRY)
        self.assertEqual(document['concurrency'],
                         {'group': 'acceptance-acquisition-${{ github.event.workflow_run.id }}',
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
        for option in ('--max-attempts', '--budget'):
            self.assertNotIn(option, command)

    def test_the_job_outlives_every_attempt_it_may_request(self):
        job = retry_job()
        self.assertEqual(job['timeout-minutes'], '300')
        self.assertEqual(job['runs-on'], 'ubuntu-24.04')
        budget = script_defaults('budget')
        self.assertLess(budget, 300 * 60, 'the script must stop before the job timeout')

    def test_the_job_has_no_matrix_or_called_acceptance_workflow(self):
        job = retry_job()
        for key in ('strategy', 'uses', 'needs', 'continue-on-error'):
            self.assertNotIn(key, job)
        references = [step.get('uses', '') for step in job['steps']]
        self.assertFalse(any('platform-acceptance' in reference for reference in references))


class CommandTests(unittest.TestCase):
    def test_the_step_asks_for_the_run_that_lost_its_runner(self):
        commands = step_commands(retry_job())
        self.assertEqual(len(commands), 1)
        step = commands[0]
        self.assertEqual(step['env'],
                         {'GITHUB_TOKEN': '${{ github.token }}',
                          'RUN_ID': '${{ github.event.workflow_run.id }}'})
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


if __name__ == '__main__':
    unittest.main()
