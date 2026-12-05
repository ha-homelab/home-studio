"""Require the nightly acceptance matrix to keep starting, not only to pass.

`platform-acceptance.yml` validates the full tier on a schedule. A scheduler gap
skips that run entirely, and a run that never starts cannot fail, so the missing
nightly would otherwise stay invisible. `acceptance-heartbeat.yml` fails when no
scheduled run has started for more than two days, and these tests pin both that
policy and the read that enforces it.
"""

import contextlib
import importlib.util
import io
import json
import os
import re
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
WORKFLOWS = ROOT / '.github/workflows'
HEARTBEAT = 'acceptance-heartbeat.yml'
ACCEPTANCE = 'platform-acceptance.yml'
CHECKOUT = re.compile(r'\Aactions/checkout@[0-9a-f]{40}\Z')

spec = importlib.util.spec_from_file_location(
    'check_acceptance_schedule', SCRIPTS / 'check-acceptance-schedule.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

NOW = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)


class Frozen(datetime):
    """Give the command one fixed clock so its exit status cannot drift."""

    @classmethod
    def now(cls, tz=None):
        return NOW


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def stamp(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).isoformat().replace('+00:00', 'Z')


def recorded(hours_ago, identifier=1, event='schedule'):
    return {'id': identifier, 'event': event, 'created_at': stamp(hours_ago),
            'html_url': f'https://github.com/o/r/actions/runs/{identifier}'}


def api_error(status=502):
    return urllib.error.HTTPError('https://api.github.com', status, 'Bad Gateway', {}, None)


class Opener:
    """Serve recorded responses and capture the requests that were made."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request.full_url)
        return io.BytesIO(json.dumps(self.pages.pop(0)).encode())


class Flaky:
    """Raise the recorded failures in order, then serve the recorded responses."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.attempts = 0

    def __call__(self, request, timeout):
        self.attempts += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())


class HeartbeatWorkflowTests(unittest.TestCase):
    def document(self):
        return workflow(HEARTBEAT)

    def test_the_heartbeat_runs_daily_and_on_dispatch(self):
        document = self.document()
        self.assertEqual(set(document['on']), {'schedule', 'workflow_dispatch'})
        self.assertEqual(document['on']['schedule'], [{'cron': '43 5 * * *'}])
        self.assertEqual(document['on']['workflow_dispatch'], {})

    def test_the_heartbeat_can_only_read_actions_and_contents(self):
        self.assertEqual(self.document()['permissions'],
                         {'contents': 'read', 'actions': 'read'})

    def test_the_check_cannot_be_skipped_or_softened(self):
        document = self.document()
        self.assertEqual(set(document['jobs']), {'heartbeat'})
        job = document['jobs']['heartbeat']
        self.assertEqual(job['runs-on'], 'ubuntu-24.04')
        self.assertEqual(job['timeout-minutes'], '5')
        for key in ('if', 'continue-on-error', 'strategy'):
            self.assertNotIn(key, job)
        steps = job['steps']
        self.assertEqual(len(steps), 2)
        checkout, check = steps
        self.assertRegex(checkout['uses'], CHECKOUT)
        self.assertEqual(checkout['with'], {'persist-credentials': 'false'})
        self.assertEqual(check['env'], {'GITHUB_TOKEN': '${{ github.token }}'})
        self.assertEqual(check['run'],
                         'python3 scripts/check-acceptance-schedule.py --max-age-hours 48')
        for step in steps:
            for key in ('if', 'continue-on-error'):
                self.assertNotIn(key, step)

    def test_the_heartbeat_reuses_the_acceptance_checkout_pin(self):
        def digests(document):
            return {step['uses'].rsplit('@', 1)[-1] for job in document['jobs'].values()
                    for step in job.get('steps', [])
                    if step.get('uses', '').startswith('actions/checkout@')}

        heartbeat = digests(self.document())
        self.assertEqual(heartbeat, digests(workflow(ACCEPTANCE)))
        self.assertEqual(len(heartbeat), 1)

    def test_the_workflow_and_the_script_agree_on_two_days(self):
        self.assertTrue((WORKFLOWS / checker.WORKFLOW).exists(), checker.WORKFLOW)
        self.assertEqual(checker.WORKFLOW, ACCEPTANCE)
        run = self.document()['jobs']['heartbeat']['steps'][1]['run']
        self.assertEqual(int(re.search(r'--max-age-hours (\d+)', run).group(1)),
                         checker.DEFAULT_MAX_AGE_HOURS)
        self.assertEqual(checker.DEFAULT_MAX_AGE_HOURS, 2 * 24)


class AcceptanceScheduleTests(unittest.TestCase):
    def test_a_recent_scheduled_run_passes(self):
        recent, message = checker.check([recorded(26.7)], NOW)
        self.assertTrue(recent)
        self.assertIn('Scheduled acceptance run 1 started 26.7 hours ago', message)

    def test_exactly_two_days_is_not_yet_stale(self):
        recent, _ = checker.check([recorded(48)], NOW)
        self.assertTrue(recent)

    def test_a_scheduled_run_older_than_two_days_fails(self):
        recent, message = checker.check([recorded(49)], NOW)
        self.assertFalse(recent)
        self.assertTrue(message.startswith('::error::'), message)
        self.assertIn('49.0 hours ago', message)
        self.assertIn('48-hour budget', message)

    def test_no_scheduled_run_at_all_fails(self):
        recent, message = checker.check([], NOW)
        self.assertFalse(recent)
        self.assertIn('No scheduled run of platform-acceptance.yml', message)

    def test_runs_of_other_events_do_not_count(self):
        recent, message = checker.check([recorded(1, event='workflow_dispatch')], NOW)
        self.assertFalse(recent)
        self.assertIn('No scheduled run', message)

    def test_the_newest_scheduled_run_decides(self):
        runs = [recorded(70, identifier=1), recorded(30, identifier=2),
                recorded(60, identifier=3)]
        recent, message = checker.check(runs, NOW)
        self.assertTrue(recent)
        self.assertIn('run 2', message)

    def test_the_read_asks_only_for_scheduled_runs(self):
        opener = Opener([{'workflow_runs': [recorded(1)]}])
        runs = checker.scheduled_runs('owner/repo', 'token', opener)
        self.assertEqual(opener.requests,
                         ['https://api.github.com/repos/owner/repo/actions/workflows/'
                          'platform-acceptance.yml/runs?event=schedule&per_page=20'])
        self.assertEqual(len(runs), 1)

    def test_a_temporary_read_failure_is_retried(self):
        opener = Flaky([api_error(503), {'workflow_runs': [recorded(1)]}])
        runs = checker.read_runs('owner/repo', 'token', opener, timeout=120, interval=0,
                                 clock=iter([0, 1]).__next__, sleep=lambda _: None)
        self.assertEqual(len(runs), 1)
        self.assertEqual(opener.attempts, 2)

    def test_a_refused_read_is_not_retried(self):
        opener = Flaky([api_error(403), {'workflow_runs': [recorded(1)]}])
        with self.assertRaises(urllib.error.HTTPError):
            checker.read_runs('owner/repo', 'token', opener, timeout=120, interval=0,
                              clock=iter([0, 1]).__next__, sleep=lambda _: None)
        self.assertEqual(opener.attempts, 1)


class CommandTests(unittest.TestCase):
    def run_main(self, runs=None, error=None):
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token'}), \
                unittest.mock.patch.object(checker, 'datetime', Frozen), \
                unittest.mock.patch.object(checker, 'scheduled_runs',
                                           return_value=runs or [],
                                           side_effect=error), \
                contextlib.redirect_stdout(output):
            result = checker.main(['--repository', 'owner/repo'])
        return result, output.getvalue()

    def test_the_command_fails_closed_without_identity(self):
        identity = {name: value for name, value in os.environ.items()
                    if name not in {'GITHUB_REPOSITORY', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(checker.main([]), 1)
        self.assertIn('GITHUB_REPOSITORY and GITHUB_TOKEN are required', output.getvalue())

    def test_the_command_passes_with_a_recorded_run(self):
        result, output = self.run_main(runs=[recorded(1)])
        self.assertEqual(result, 0)
        self.assertIn('Scheduled acceptance run 1 started 1.0 hours ago', output)

    def test_the_command_fails_when_the_nightly_stopped_starting(self):
        result, output = self.run_main(runs=[recorded(49)])
        self.assertEqual(result, 1)
        self.assertIn('::error::', output)
        self.assertIn('the nightly full tier is not starting', output)

    def test_a_read_that_never_answered_fails_closed(self):
        result, output = self.run_main(error=urllib.error.HTTPError(
            'https://api.github.com', 403, 'Forbidden', {}, None))
        self.assertEqual(result, 1)
        self.assertIn('Cannot read the scheduled acceptance runs', output)
        self.assertIn('403', output)


if __name__ == '__main__':
    unittest.main()
