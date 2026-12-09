#!/usr/bin/env python3
"""Keep the acceptance dispatch bound to one commit and one recorded run."""
import contextlib
import importlib.util
import io
import json
import os
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('start_acceptance_run', SCRIPTS / 'start-acceptance-run.py')
starter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(starter)
COMMIT = 'a' * 40
SINCE = '2026-12-02T00:00:00Z'
CREATED = '2026-12-02T10:00:00Z'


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
        self.sent = []

    def __call__(self, request, timeout):
        self.attempts += 1
        self.sent.append((request.get_method(), request.full_url, request.data))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())


def api_error(status=502):
    return urllib.error.HTTPError('https://api.github.com', status, 'Bad Gateway', {}, None)


def run(title=None, status='completed', created=CREATED, identifier=7):
    title = title or starter.run_title(COMMIT)
    return {'id': identifier, 'name': title, 'display_title': title, 'status': status,
            'conclusion': 'success', 'created_at': created,
            'html_url': f'https://github.com/o/r/actions/runs/{identifier}'}


def wait(opener, **options):
    settings = {'timeout': 60, 'interval': 0, 'sleep': lambda _: None, 'opener': opener}
    settings.update(options)
    return starter.find_run('owner/repo', COMMIT, 'token', SINCE, **settings)


class DispatchTests(unittest.TestCase):
    def test_dispatch_names_the_commit_and_hands_over_its_unfinished_run(self):
        opener = Opener([{}])
        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', opener=opener)
        self.assertEqual(opener.requests[0],
                         'https://api.github.com/repos/owner/repo/actions/workflows/'
                         'platform-acceptance.yml/dispatches')
        # The run is handed over while it is still running: waiting for its lane
        # results belongs to the verdict, which can also end that wait early.
        outcome = wait(Opener([{'workflow_runs': [run(status='in_progress')]}]))
        self.assertEqual(outcome['id'], 7)
        self.assertEqual(outcome['status'], 'in_progress')

    def test_dispatch_request_carries_the_ref_and_the_commit(self):
        captured = {}

        class Body(Opener):
            def __call__(self, request, timeout):
                captured['body'] = json.loads(request.data)
                return super().__call__(request, timeout)

        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', opener=Body([{}]))
        self.assertEqual(captured['body'],
                         {'ref': 'feature', 'inputs': {'commit': COMMIT, 'tier': 'core'}})

    def test_dispatch_names_the_pull_request_that_the_matrix_belongs_to(self):
        captured = {}

        class Body(Opener):
            def __call__(self, request, timeout):
                captured['body'] = json.loads(request.data)
                return super().__call__(request, timeout)

        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', 166, opener=Body([{}]))
        self.assertEqual(captured['body'],
                         {'ref': 'feature', 'inputs': {'commit': COMMIT, 'pr': '166', 'tier': 'core'}})

    def test_dispatch_records_the_reviewed_tier_in_the_run_identity(self):
        captured = {}

        class Body(Opener):
            def __call__(self, request, timeout):
                captured['body'] = json.loads(request.data)
                return super().__call__(request, timeout)

        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', tier='full', opener=Body([{}]))
        self.assertEqual(captured['body'],
                         {'ref': 'feature', 'inputs': {'commit': COMMIT, 'tier': 'full'}})
        self.assertEqual(starter.run_title(COMMIT, 'full'),
                         f'Cross-platform acceptance (full) for {COMMIT}')
        self.assertEqual(starter.run_title(COMMIT), f'Cross-platform acceptance for {COMMIT}')

    def test_a_core_wait_ignores_the_full_run_for_the_same_commit(self):
        pages = [{'workflow_runs': [run(title=starter.run_title(COMMIT, 'full'))]},
                 {'workflow_runs': [run()]}]
        self.assertEqual(wait(Opener(pages), tier='core')['id'], 7)

    def test_wait_ignores_other_commits_and_runs_from_before_the_dispatch(self):
        pages = [
            {'workflow_runs': [run(title=starter.run_title('b' * 40)),
                               run(created='2026-12-01T10:00:00Z', identifier=5)]},
            {'workflow_runs': [run(created=CREATED, identifier=9)]},
        ]
        self.assertEqual(wait(Opener(pages))['id'], 9)

    def test_wait_stops_early_when_no_run_appears(self):
        clock = iter([0, 1, 61])
        pages = [{'workflow_runs': []}, {'workflow_runs': []}]
        with self.assertRaises(TimeoutError) as caught:
            wait(Opener(pages), timeout=60, clock=lambda: next(clock))
        self.assertIn('never appeared within 60s', str(caught.exception))

    def test_command_writes_the_run_id_and_rejects_a_stale_run(self):
        fresh = run(created=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
        stale = run(created='2026-12-02T00:00:00Z')
        for recorded, status in ((fresh, 0), (stale, 1)):
            with self.subTest(status=status):
                output = io.StringIO()
                with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token'}), \
                        unittest.mock.patch.object(starter, 'dispatch'), \
                        unittest.mock.patch.object(starter, 'find_run', return_value=recorded), \
                        contextlib.redirect_stdout(output):
                    result = starter.main(['--repository', 'owner/repo', '--commit', COMMIT,
                                           '--ref', 'feature', '--output', '/dev/stdout'])
                self.assertEqual(result, status)
                if status == 0:
                    self.assertIn(f'Acceptance run 7 for {COMMIT}:', output.getvalue())
                else:
                    self.assertIn('older than this dispatch', output.getvalue())

    def test_missing_identity_fails_closed(self):
        identity = {name: value for name, value in os.environ.items()
                    if name not in {'GITHUB_REPOSITORY', 'GITHUB_SHA', 'DISPATCH_REF', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(starter.main([]), 1)
        self.assertIn('are required to start the acceptance run', output.getvalue())

    def test_transport_failure_fails_closed(self):
        def broken(*args, **kwargs):
            raise urllib.error.URLError('dispatch refused')

        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token'}), \
                unittest.mock.patch.object(starter, 'dispatch', side_effect=broken), \
                contextlib.redirect_stdout(output):
            self.assertEqual(starter.main(['--repository', 'owner/repo', '--commit', COMMIT,
                                           '--ref', 'feature']), 1)
        self.assertIn('Cannot start or read the acceptance run', output.getvalue())
        self.assertIn('dispatch refused', output.getvalue())


class RetryTests(unittest.TestCase):
    def dispatch(self, opener, timeout=60, clock=(0, 1), pr=''):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            starter.dispatch('owner/repo', 'feature', COMMIT, 'token', pr, opener=opener,
                             timeout=timeout, interval=0, clock=iter(clock).__next__,
                             sleep=lambda _: None)
        return output.getvalue()

    def test_a_dispatch_the_api_could_not_accept_is_tried_again(self):
        opener = Flaky([api_error(), {}])
        output = self.dispatch(opener)
        self.assertEqual(opener.attempts, 2)
        self.assertIn('::warning::Dispatching the acceptance run', output)
        self.assertIn('502', output)

    def test_a_repeated_dispatch_sends_the_same_request(self):
        # The workflow keys its concurrency group on the pull request or, when
        # there is none, on the commit, so only an unchanged repeat supersedes
        # the run the first attempt may have started instead of starting a
        # second matrix under another key.
        for pr, inputs in (('181', {'commit': COMMIT, 'pr': '181', 'tier': 'core'}),
                           ('', {'commit': COMMIT, 'tier': 'core'})):
            with self.subTest(group=pr and 'pull request' or 'commit'):
                opener = Flaky([api_error(), {}])
                self.dispatch(opener, pr=pr)
                self.assertEqual(opener.attempts, 2)
                self.assertEqual(len(set(opener.sent)), 1)
                self.assertEqual(json.loads(opener.sent[0][2])['inputs'], inputs)

    def test_a_dispatch_that_keeps_failing_ends_the_gate_after_its_budget(self):
        opener = Flaky([api_error(), api_error(), api_error()])
        with self.assertRaises(urllib.error.HTTPError):
            self.dispatch(opener, timeout=60, clock=(0, 10, 70))
        self.assertEqual(opener.attempts, 2)

    def test_a_refused_dispatch_is_not_retried(self):
        opener = Flaky([api_error(403), {}])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.dispatch(opener)
        self.assertEqual(opener.attempts, 1)
        self.assertEqual(caught.exception.code, 403)

    def test_the_wait_reads_the_runs_again_after_a_gateway_error(self):
        opener = Flaky([api_error(503), {'workflow_runs': [run()]}])
        outcome = wait(opener, clock=iter([0, 1, 2]).__next__)
        self.assertEqual(outcome['id'], 7)
        self.assertEqual(opener.attempts, 2)

    def test_the_wait_ends_when_the_api_never_answered_within_its_budget(self):
        opener = Flaky([api_error(), api_error()])
        with self.assertRaises(urllib.error.HTTPError):
            wait(opener, timeout=60, clock=iter([0, 70]).__next__)
        self.assertEqual(opener.attempts, 1)


if __name__ == '__main__':
    unittest.main()
