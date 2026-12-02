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


def run(title=starter.TITLE.format(commit=COMMIT), status='completed', created=CREATED,
        identifier=7):
    return {'id': identifier, 'name': title, 'display_title': title, 'status': status,
            'conclusion': 'success', 'created_at': created,
            'html_url': f'https://github.com/o/r/actions/runs/{identifier}'}


def wait(opener, **options):
    settings = {'timeout': 60, 'interval': 0, 'discover': 300,
                'sleep': lambda _: None, 'opener': opener}
    settings.update(options)
    return starter.await_run('owner/repo', COMMIT, 'token', SINCE, **settings)


class DispatchTests(unittest.TestCase):
    def test_dispatch_names_the_commit_and_waits_for_its_run(self):
        opener = Opener([{}, {'workflow_runs': [run(status='in_progress')]},
                         run(status='completed')])
        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', opener=opener)
        self.assertEqual(opener.requests[0],
                         'https://api.github.com/repos/owner/repo/actions/workflows/'
                         'platform-acceptance.yml/dispatches')
        outcome = wait(Opener([{'workflow_runs': [run(status='in_progress')]},
                               run(status='completed')]))
        self.assertEqual(outcome['status'], 'completed')

    def test_dispatch_request_carries_the_ref_and_the_commit(self):
        captured = {}

        class Body(Opener):
            def __call__(self, request, timeout):
                captured['body'] = json.loads(request.data)
                return super().__call__(request, timeout)

        starter.dispatch('owner/repo', 'feature', COMMIT, 'token', opener=Body([{}]))
        self.assertEqual(captured['body'], {'ref': 'feature', 'inputs': {'commit': COMMIT}})

    def test_wait_ignores_other_commits_and_runs_from_before_the_dispatch(self):
        pages = [
            {'workflow_runs': [run(title=starter.TITLE.format(commit='b' * 40)),
                               run(created='2026-12-01T10:00:00Z', identifier=5)]},
            {'workflow_runs': [run(created=CREATED, identifier=9)]},
            run(status='completed', identifier=9),
        ]
        self.assertEqual(wait(Opener(pages))['id'], 9)

    def test_completion_comes_from_the_run_itself_not_the_stale_list(self):
        # The list keeps reporting `queued` while the run's jobs already finished.
        pages = [{'workflow_runs': [run(status='queued')]}, run(status='completed')]
        self.assertEqual(wait(Opener(pages))['status'], 'completed')

    def test_wait_fails_when_the_run_never_completes(self):
        clock = iter([0, 1, 61])
        pages = [{'workflow_runs': [run()]}, run(status='in_progress'), run(status='in_progress')]
        with self.assertRaises(TimeoutError) as caught:
            wait(Opener(pages), clock=lambda: next(clock))
        self.assertIn('did not complete', str(caught.exception))

    def test_wait_stops_early_when_no_run_appears(self):
        clock = iter([0, 1, 301])
        pages = [{'workflow_runs': []}, {'workflow_runs': []}]
        with self.assertRaises(TimeoutError) as caught:
            wait(Opener(pages), timeout=4200, clock=lambda: next(clock))
        self.assertIn('never appeared', str(caught.exception))

    def test_command_writes_the_run_id_and_rejects_a_stale_run(self):
        fresh = run(created=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
        stale = run(created='2026-12-02T00:00:00Z')
        for recorded, status in ((fresh, 0), (stale, 1)):
            with self.subTest(status=status):
                output = io.StringIO()
                with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token'}), \
                        unittest.mock.patch.object(starter, 'dispatch'), \
                        unittest.mock.patch.object(starter, 'await_run', return_value=recorded), \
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
        def broken(repository, reference, commit, token, opener=None):
            raise urllib.error.URLError('dispatch refused')

        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token'}), \
                unittest.mock.patch.object(starter, 'dispatch', side_effect=broken), \
                contextlib.redirect_stdout(output):
            self.assertEqual(starter.main(['--repository', 'owner/repo', '--commit', COMMIT,
                                           '--ref', 'feature']), 1)
        self.assertIn('Cannot start or read the acceptance run', output.getvalue())
        self.assertIn('dispatch refused', output.getvalue())


if __name__ == '__main__':
    unittest.main()
