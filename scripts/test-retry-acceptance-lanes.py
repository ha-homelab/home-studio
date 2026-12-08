#!/usr/bin/env python3
"""Keep the lost-runner retry honest about what it repeats and what it stops.

A cancelled lane is asked for again through the run's own rerun endpoint, and a
real failure is never asked for again. The fake API below answers the run, its
jobs and that request, so every test reads the same code the workflow runs.
"""
import contextlib
import importlib.util
import io
import json
import os
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('retry_acceptance_lanes',
                                              SCRIPTS / 'retry-acceptance-lanes.py')
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)
MAC = {'lane': 'browser', 'host': 'macos-15',
       'name': 'Browser (macos-15, webkit-27.2-pw1.64.0-desktop)'}
WINDOWS = {'lane': 'browser', 'host': 'windows-2022',
           'name': 'Browser (windows-2022, webkit-27.2-pw1.64.0-desktop)'}
LANES = [MAC, WINDOWS]


def lost(name, attempt=1):
    """A lane that was cancelled before its first step."""
    return {'id': attempt * 100, 'name': name, 'status': 'completed',
            'conclusion': 'cancelled', 'steps': [], 'run_attempt': attempt}


def passed(name, attempt=1):
    """A lane that recorded a real pass."""
    return {'id': attempt * 100 + 1, 'name': name, 'status': 'completed',
            'conclusion': 'success', 'run_attempt': attempt,
            'steps': [{'name': 'Test the generated viewer', 'conclusion': 'success'}]}


def failed(name, attempt=1):
    """A lane whose recorded step did not pass."""
    return {'id': attempt * 100 + 2, 'name': name, 'status': 'completed',
            'conclusion': 'failure', 'run_attempt': attempt,
            'steps': [{'name': 'Test the generated viewer', 'conclusion': 'failure'}]}


class Clock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.value = 0

    def time(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeAPI:
    """Answer the run, its jobs and the rerun request without a network."""

    def __init__(self, jobs=(), attempt=1, rerun_errors=()):
        self.jobs = list(jobs)
        self.attempt = attempt
        self.rerun_errors = list(rerun_errors)
        self.requests = []
        self.reruns = 0
        self.after_rerun = None

    def opener(self, request, timeout):
        url = request.full_url
        self.requests.append((request.get_method(), url))
        if url.endswith('/rerun-failed-jobs'):
            if self.rerun_errors:
                raise urllib.error.HTTPError(url, self.rerun_errors.pop(0), 'failed', {}, None)
            self.reruns += 1
            if self.after_rerun is not None:
                self.after_rerun(self)
            return io.BytesIO(b'')
        if '/jobs?' in url:
            return io.BytesIO(json.dumps({'jobs': self.jobs}).encode())
        return io.BytesIO(json.dumps({'run_attempt': self.attempt, 'status': 'completed',
                                      'conclusion': 'failure'}).encode())


def invoke(api, argv=()):
    """Run the command's own main over fake lanes, fake time and the fake API."""
    clock = Clock()
    real = retry.retry_lost

    def call(repository, run_id, token, max_attempts, wait_timeout, wait_interval, budget,
             settle_timeout, attempt_timeout):
        return real(repository, run_id, token, max_attempts, wait_timeout, wait_interval,
                    budget, settle_timeout, attempt_timeout, lanes=LANES,
                    clock=clock.time, sleep=clock.sleep, opener=api.opener)

    output = io.StringIO()
    with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                               'GITHUB_TOKEN': 'token'}), \
            unittest.mock.patch.object(retry, 'retry_lost', side_effect=call), \
            contextlib.redirect_stdout(output):
        status = retry.main(['--run-id', '42', *argv])
    return status, output.getvalue()


class NoLossTests(unittest.TestCase):
    def test_a_run_that_recorded_every_lane_requests_nothing(self):
        api = FakeAPI([passed(MAC['name']), passed(WINDOWS['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)
        self.assertEqual([method for method, _ in api.requests], ['GET', 'GET'])
        self.assertIn('Every required lane recorded a result at attempt 1', output)
        self.assertNotIn('::warning::', output)


class RetryTests(unittest.TestCase):
    def test_a_lost_macos_lane_is_requested_again_and_its_pass_ends_the_retry(self):
        api = FakeAPI([lost(MAC['name']), passed(WINDOWS['name'])])

        def after_rerun(fake):
            fake.attempt = 2
            fake.jobs = [passed(MAC['name'], 2), passed(WINDOWS['name'], 2)]

        api.after_rerun = after_rerun
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 1)
        posts = [url for method, url in api.requests if method == 'POST']
        self.assertEqual(posts, ['https://api.github.com/repos/owner/repo/actions/runs/42/'
                                 'rerun-failed-jobs'])
        self.assertIn('Attempt 1: Browser (macos-15, webkit-27.2-pw1.64.0-desktop) '
                      'never started on macos-15 (cancelled)', output)
        self.assertIn('Every required lane recorded a result at attempt 2', output)

    def test_a_lane_lost_in_every_attempt_stops_at_the_documented_total(self):
        api = FakeAPI([lost(MAC['name']), passed(WINDOWS['name'])])

        def after_rerun(fake):
            fake.attempt += 1
            fake.jobs = [lost(MAC['name'], fake.attempt), passed(WINDOWS['name'], fake.attempt)]

        api.after_rerun = after_rerun
        status, output = invoke(api, ['--max-attempts', '3'])
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 2)
        self.assertIn('Attempt 3: Browser (macos-15', output)
        self.assertIn('Still without a runner after attempt 3', output)
        self.assertIn('the 3 documented attempts did not obtain the runner', output)
        self.assertEqual(output.count('never started on macos-15'), 3)

    def test_a_repeatable_rerun_failure_is_retried(self):
        api = FakeAPI([lost(MAC['name'])], rerun_errors=[502])

        def after_rerun(fake):
            fake.attempt = 2
            fake.jobs = [passed(MAC['name'], 2)]

        api.after_rerun = after_rerun
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 1)
        self.assertIn('retrying', output)

    def test_a_rerun_request_outside_the_documented_total_is_never_made(self):
        api = FakeAPI([lost(MAC['name'], 10)], attempt=10)
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)
        self.assertIn('the 10 documented attempts did not obtain the runner', output)


class NeverRetriedTests(unittest.TestCase):
    def test_a_lost_windows_lane_is_not_a_documented_capacity_loss(self):
        api = FakeAPI([passed(MAC['name']), lost(WINDOWS['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)
        self.assertNotIn('::warning::', output)

    def test_a_recorded_failure_is_a_result_and_is_never_repeated(self):
        api = FakeAPI([failed(MAC['name']), passed(WINDOWS['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)
        self.assertNotIn('::warning::', output)

    def test_a_lane_with_no_recorded_job_is_not_a_lost_runner(self):
        api = FakeAPI([passed(WINDOWS['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)


class RefusalTests(unittest.TestCase):
    def test_a_refused_rerun_fails_the_command(self):
        api = FakeAPI([lost(MAC['name'])], rerun_errors=[403])
        status, output = invoke(api)
        self.assertEqual(status, 1, output)
        self.assertIn('::error::Cannot request the lost runners of run 42', output)
        self.assertIn('403', output)

    def test_a_missing_run_identity_fails_closed(self):
        identity = {name: value for name, value in os.environ.items()
                    if name not in {'GITHUB_REPOSITORY', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(retry.main([]), 1)
        self.assertIn('are required to request a lost runner again', output.getvalue())

    def test_the_documented_total_must_allow_one_attempt(self):
        api = FakeAPI([lost(MAC['name'])])
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                                   'GITHUB_TOKEN': 'token'}), \
                contextlib.redirect_stdout(output):
            self.assertEqual(retry.main(['--run-id', '42', '--max-attempts', '0']), 1)
        self.assertIn('at least one attempt', output.getvalue())


class SummaryTests(unittest.TestCase):
    def test_the_summary_names_every_attempt_and_its_lost_lanes(self):
        result = {'run_id': 42, 'attempt': 2,
                  'history': [{'attempt': 1, 'lost': [{'name': 'Lane A', 'host': 'macos-15',
                                                       'conclusion': 'cancelled'}]},
                              {'attempt': 2, 'lost': [{'name': 'Lane B', 'host': 'macos-15',
                                                       'conclusion': 'cancelled'}]}],
                  'lost': [{'name': 'Lane B', 'host': 'macos-15', 'conclusion': 'cancelled'}],
                  'reason': 'the 10 documented attempts did not obtain the runner'}
        rendered = retry.render(result)
        self.assertIn('- Attempts recorded: 2', rendered)
        self.assertIn('- Attempt 1: never provisioned on macOS: Lane A', rendered)
        self.assertIn('- Attempt 2: never provisioned on macOS: Lane B', rendered)
        self.assertIn('Still without a runner after attempt 2: Lane B', rendered)


if __name__ == '__main__':
    unittest.main()
