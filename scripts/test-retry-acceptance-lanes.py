#!/usr/bin/env python3
"""Keep the lost-runner retry to one attempt per dispatch.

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
RERUN_URL = ('https://api.github.com/repos/owner/repo/actions/runs/42/'
             'rerun-failed-jobs')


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

    def opener(self, request, timeout):
        url = request.full_url
        self.requests.append((request.get_method(), url))
        if url.endswith('/rerun-failed-jobs'):
            if self.rerun_errors:
                raise urllib.error.HTTPError(url, self.rerun_errors.pop(0), 'failed', {}, None)
            self.reruns += 1
            # GitHub starts the next attempt once it accepts the request.
            self.attempt += 1
            return io.BytesIO(b'')
        if '/jobs?' in url:
            return io.BytesIO(json.dumps({'jobs': self.jobs}).encode())
        return io.BytesIO(json.dumps({'run_attempt': self.attempt, 'status': 'completed',
                                      'conclusion': 'failure'}).encode())


def invoke(api, argv=()):
    """Run the command's own main over fake lanes, fake time and the fake API."""
    clock = Clock()
    real = retry.request_next_attempt

    def call(repository, run_id, token, max_attempts, settle_timeout, wait_interval,
             attempt_timeout):
        return real(repository, run_id, token, max_attempts, settle_timeout,
                    wait_interval, attempt_timeout, lanes=LANES,
                    clock=clock.time, sleep=clock.sleep, opener=api.opener)

    output = io.StringIO()
    with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                               'GITHUB_TOKEN': 'token'}), \
            unittest.mock.patch.object(retry, 'request_next_attempt', side_effect=call), \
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


class SingleAttemptTests(unittest.TestCase):
    def test_a_lost_macos_lane_is_requested_once_and_the_driver_ends(self):
        api = FakeAPI([lost(MAC['name']), passed(WINDOWS['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 1)
        posts = [url for method, url in api.requests if method == 'POST']
        self.assertEqual(posts, [RERUN_URL])
        self.assertIn('Attempt 1: Browser (macos-15, webkit-27.2-pw1.64.0-desktop) '
                      'never started on macos-15 (cancelled)', output)
        self.assertIn('- Attempt inspected: 1', output)
        self.assertIn('- Requested attempt 2', output)
        # One attempt per dispatch: the driver reads the new attempt number and
        # stops, and the verdict of that attempt decides the next request.
        self.assertEqual(api.requests[-1], ('GET', 'https://api.github.com/repos/owner/'
                                                  'repo/actions/runs/42'))

    def test_a_lane_lost_again_needs_the_next_verdict_to_dispatch_a_driver(self):
        api = FakeAPI([lost(MAC['name'])])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 1)
        self.assertNotIn('Still without a runner', output)

    def test_the_driver_requests_nothing_at_the_documented_total(self):
        api = FakeAPI([lost(MAC['name'], 10)], attempt=10)
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 0)
        self.assertIn('the 10 documented attempts did not obtain the runner', output)
        self.assertNotIn('Requested attempt', output)

    def test_a_repeatable_rerun_failure_is_retried(self):
        api = FakeAPI([lost(MAC['name'])], rerun_errors=[502])
        status, output = invoke(api)
        self.assertEqual(status, 0, output)
        self.assertEqual(api.reruns, 1)
        self.assertIn('retrying', output)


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
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                                   'GITHUB_TOKEN': 'token'}), \
                contextlib.redirect_stdout(output):
            self.assertEqual(retry.main(['--run-id', '42', '--max-attempts', '0']), 1)
        self.assertIn('at least one attempt', output.getvalue())


class SummaryTests(unittest.TestCase):
    def test_the_summary_names_the_attempt_and_the_request(self):
        rendered = retry.render({'run_id': 42, 'attempt': 1,
                                 'lost': [{'name': 'Lane A', 'host': 'macos-15',
                                           'conclusion': 'cancelled'}],
                                 'requested': 2, 'reason': ''})
        self.assertIn('- Attempt inspected: 1', rendered)
        self.assertIn('- Never provisioned on macOS: Lane A', rendered)
        self.assertIn('- Requested attempt 2', rendered)
        self.assertIn('its verdict decides whether another attempt is needed', rendered)

    def test_the_summary_names_the_reason_no_request_was_made(self):
        rendered = retry.render({'run_id': 42, 'attempt': 10,
                                 'lost': [{'name': 'Lane B', 'host': 'macos-15',
                                           'conclusion': 'cancelled'}],
                                 'requested': None,
                                 'reason': 'the 10 documented attempts did not obtain '
                                           'the runner'})
        self.assertIn('- Attempt inspected: 10', rendered)
        self.assertIn('the 10 documented attempts did not obtain the runner', rendered)
        self.assertIn('The run keeps its red conclusion.', rendered)


if __name__ == '__main__':
    unittest.main()
