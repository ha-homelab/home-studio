#!/usr/bin/env python3
"""Keep the capacity verdict truthful about lost runners and real failures."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('acceptance_capacity', SCRIPTS / 'acceptance-capacity.py')
capacity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capacity)
CHAIN = 'checks / check-0 / platforms / '


def passing_job(name):
    return {'name': CHAIN + name, 'status': 'completed', 'conclusion': 'success',
            'steps': [{'name': 'Test both viewers and the 256-item planner', 'conclusion': 'success'}]}


def never_started(name, conclusion='cancelled'):
    return {'name': CHAIN + name, 'status': 'completed', 'conclusion': conclusion, 'steps': []}


def macos_lane(lanes, lane='safari'):
    return next(item for item in lanes if item['host'] == 'macos-15' and item['lane'] == lane)


class InventoryTests(unittest.TestCase):
    def test_inventory_names_every_required_lane_once(self):
        lanes = capacity.required_lanes()
        self.assertEqual(len(lanes), 77)
        self.assertEqual(len({lane['name'] for lane in lanes}), 77)
        self.assertEqual({lane['lane'] for lane in lanes},
                         {'install', 'browser', 'native-browser', 'safari'})
        self.assertIn({'lane': 'safari', 'host': 'macos-15',
                       'name': 'Safari (macos-15, installed stable)'}, lanes)

    def test_every_lane_records_a_pass_when_all_steps_succeed(self):
        lanes = capacity.required_lanes()
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes])
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['passed']), 77)

    def test_a_job_is_attributed_to_the_one_lane_whose_name_it_ends_with(self):
        lanes = capacity.named_lanes('Browser (macos-15, chromium)\nchromium')
        job = passing_job('Browser (macos-15, chromium)')
        job['name'] = 'Browser (macos-15, chromium)'
        outcome = capacity.evaluate(lanes, [job])
        self.assertEqual(outcome['passed'], ['Browser (macos-15, chromium)'])
        self.assertEqual(outcome['failures'], ['chromium: no recorded job for this required lane'])

    def test_unprefixed_names_attribute_to_the_lane(self):
        lanes = capacity.required_lanes()[:1]
        job = passing_job(lanes[0]['name'])
        job['name'] = lanes[0]['name']
        outcome = capacity.evaluate(lanes, [job])
        self.assertEqual(len(outcome['passed']), 1)


class CoreTierTests(unittest.TestCase):
    def test_core_tier_requires_the_reviewed_subset(self):
        lanes = capacity.required_lanes(tier='core')
        self.assertEqual(len(lanes), 25)
        self.assertEqual(len({lane['name'] for lane in lanes}), 25)
        self.assertEqual({lane['lane'] for lane in lanes},
                         {'install', 'browser', 'native-browser', 'safari'})
        self.assertLess({lane['name'] for lane in lanes},
                        {lane['name'] for lane in capacity.required_lanes()})

    def test_core_tier_keeps_every_engine_and_both_firefox_versions_on_every_host(self):
        lanes = capacity.required_lanes(tier='core')
        names = {lane['name'] for lane in lanes}
        for host in ('ubuntu-24.04', 'windows-2022', 'macos-15'):
            for target in ('chromium-156.0.8078.4-pw1.64.0-desktop',
                           'firefox-157.0-pw1.64.0-desktop',
                           'webkit-27.2-pw1.64.0-desktop', 'chrome-desktop'):
                self.assertIn(f'Browser ({host}, {target})', names)
            for target in ('firefox-153.5.0esr', 'firefox-158.0', 'waterfox-6.7.6'):
                self.assertIn(f'Native browser ({host}, {target})', names)
        self.assertIn('Safari (macos-15, installed stable)', names)
        self.assertIn('Package and install (windows-2022)', names)

    def test_full_only_lane_never_decides_a_core_verdict(self):
        core = capacity.required_lanes(tier='core')
        extra = next(lane for lane in capacity.required_lanes() if lane not in core)
        failing = {**passing_job(extra['name']), 'conclusion': 'failure',
                   'steps': [{'name': 'Test both synthetic viewers and the 256-item planner',
                              'conclusion': 'failure'}]}
        outcome = capacity.evaluate(core, [passing_job(lane['name']) for lane in core] + [failing])
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(len(outcome['passed']), 25)

    def test_command_line_core_tier_reports_its_own_inventory(self):
        lanes = capacity.required_lanes(tier='core')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'jobs.json'
            path.write_text(json.dumps([passing_job(lane['name']) for lane in lanes]), encoding='utf-8')
            result = subprocess.run([sys.executable, str(SCRIPTS / 'acceptance-capacity.py'),
                                     '--jobs-from', str(path), '--tier', 'core'],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Required lanes: 25', result.stdout)


class CapacityToleranceTests(unittest.TestCase):
    def test_lost_macos_lane_is_tolerated_while_the_host_records_results(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not lost] + [never_started(lost['name'])]
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['capacity'],
                         [{'name': lost['name'], 'host': 'macos-15', 'conclusion': 'cancelled'}])
        self.assertEqual(len(outcome['passed']), 76)

    def test_losing_every_lane_on_a_host_fails_the_verdict(self):
        lanes = capacity.required_lanes()
        macos = [lane for lane in lanes if lane['host'] == 'macos-15']
        jobs = ([passing_job(lane['name']) for lane in lanes if lane not in macos]
                + [never_started(lane['name']) for lane in macos])
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('macos-15: every recorded lane on this host was lost', outcome['failures'][0])

    def test_lost_lane_outside_macos_is_a_failure(self):
        lanes = capacity.required_lanes()
        lost = next(lane for lane in lanes if lane['host'] == 'windows-2022')
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not lost] + [never_started(lost['name'])]
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('which has no known capacity constraint', outcome['failures'][0])

    def test_lost_lane_with_an_impossible_conclusion_is_a_failure(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        jobs = ([passing_job(lane['name']) for lane in lanes if lane is not lost]
                + [never_started(lost['name'], conclusion='success')])
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(outcome['capacity'], [])
        self.assertIn('no steps recorded but the job concluded success', outcome['failures'][0])


class AttemptTests(unittest.TestCase):
    """A re-run repeats every lane, so one attempt cannot hide another."""

    def test_a_rerun_result_replaces_the_lost_earlier_attempt(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not lost]
        jobs.append({**never_started(lost['name']), 'run_attempt': 1, 'id': 10})
        recovered = {**passing_job(lost['name']), 'run_attempt': 2, 'id': 20}
        outcome = capacity.evaluate(lanes, jobs + [recovered])
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['passed']), 77)

    def test_a_lane_lost_in_every_attempt_reports_one_capacity_loss(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not lost]
        jobs += [{**never_started(lost['name']), 'run_attempt': attempt, 'id': attempt}
                 for attempt in (1, 2, 3)]
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(outcome['failures'], [])
        self.assertEqual([item['name'] for item in outcome['capacity']], [lost['name']])

    def test_a_later_attempt_failure_is_not_replaced_by_an_earlier_pass(self):
        lanes = capacity.required_lanes()[:1]
        early = {**passing_job(lanes[0]['name']), 'run_attempt': 1, 'id': 10}
        later = {**passing_job(lanes[0]['name']), 'run_attempt': 2, 'id': 20,
                 'conclusion': 'failure',
                 'steps': [{'name': 'Test both viewers and the 256-item planner',
                            'conclusion': 'failure'}]}
        outcome = capacity.evaluate(lanes, [early, later])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)

    def test_two_jobs_of_one_attempt_are_still_ambiguous(self):
        lanes = capacity.required_lanes()[:1]
        jobs = [{**passing_job(lanes[0]['name']), 'run_attempt': 2, 'id': 10},
                {**passing_job(lanes[0]['name']), 'run_attempt': 2, 'id': 20}]
        self.assertEqual(len(capacity.index_jobs(lanes, jobs)[lanes[0]['name']]), 2)
        self.assertIn('no single result can be attributed',
                      capacity.evaluate(lanes, jobs)['failures'][0])

    def test_a_job_without_an_attempt_is_not_narrowed(self):
        lanes = capacity.required_lanes()[:1]
        jobs = [{**passing_job(lanes[0]['name']), 'id': 10},
                {**passing_job(lanes[0]['name']), 'run_attempt': 2, 'id': 20}]
        self.assertEqual(len(capacity.index_jobs(lanes, jobs)[lanes[0]['name']]), 2)


class RecordedFailureTests(unittest.TestCase):
    def test_failed_step_still_fails_the_verdict(self):
        lanes = capacity.required_lanes()
        failed = macos_lane(lanes)
        job = passing_job(failed['name'])
        job.update(conclusion='failure')
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner', 'conclusion': 'failure'},
                        {'name': 'Preserve synthetic browser diagnostics and toolchain identity',
                         'conclusion': 'success'}]
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes if lane is not failed]
                                    + [job])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('recorded step(s) did not pass: Test both viewers and the 256-item planner',
                      outcome['failures'][0])

    def test_cancellation_after_startup_is_a_failure_not_capacity(self):
        lanes = capacity.required_lanes()
        cancelled = macos_lane(lanes)
        job = passing_job(cancelled['name'])
        job.update(conclusion='cancelled')
        job['steps'] = [{'name': 'Install and verify the isolated pinned browser toolchain',
                         'conclusion': 'cancelled'}]
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes if lane is not cancelled]
                                    + [job])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)

    def test_masked_job_conclusion_does_not_hide_a_recorded_failure(self):
        lanes = capacity.required_lanes()
        failed = macos_lane(lanes)
        job = passing_job(failed['name'])
        # `continue-on-error` can report the job itself as successful.
        job['conclusion'] = 'success'
        job['steps'] = [{'name': 'Test drawing and 3D preview with 2 floors and 256 items',
                         'conclusion': 'failure'}]
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes if lane is not failed]
                                    + [job])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('Test drawing and 3D preview', outcome['failures'][0])

    def test_missing_duplicate_and_incomplete_jobs_fail_closed(self):
        lanes = capacity.required_lanes()[:2]
        missing = capacity.evaluate(lanes, [passing_job(lanes[0]['name'])])
        self.assertIn('no recorded job', missing['failures'][0])
        duplicated = capacity.evaluate(lanes, [passing_job(lanes[0]['name']),
                                              passing_job(lanes[0]['name']),
                                              passing_job(lanes[1]['name'])])
        self.assertIn('no single result can be attributed', duplicated['failures'][0])
        running = passing_job(lanes[0]['name'])
        running['status'] = 'in_progress'
        incomplete = capacity.evaluate(lanes, [running, passing_job(lanes[1]['name'])])
        self.assertIn('did not complete', incomplete['failures'][0])
        unknown = passing_job(lanes[0]['name'])
        unknown.pop('status')
        unstated = capacity.evaluate(lanes[:1], [unknown])
        self.assertIn('did not complete', unstated['failures'][0])


class WatchTests(unittest.TestCase):
    def pending_job(self, name):
        job = passing_job(name)
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner', 'conclusion': None}]
        return job

    def failing_job(self, name):
        job = passing_job(name)
        job['conclusion'] = 'failure'
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner',
                         'conclusion': 'failure'}]
        return job

    def test_unfinalised_steps_are_not_a_verdict(self):
        lanes = capacity.required_lanes()[:1]
        kind, detail = capacity.classify([self.pending_job(lanes[0]['name'])])
        self.assertEqual(kind, 'pending')
        self.assertIn('not final yet', detail)
        self.assertTrue(capacity.pending(lanes, [self.pending_job(lanes[0]['name'])]))

    def test_watch_ends_when_every_lane_has_a_final_step(self):
        lanes = capacity.required_lanes()[:1]
        pages = iter([[self.pending_job(lanes[0]['name'])], [passing_job(lanes[0]['name'])]])
        jobs, state = capacity.watch(lanes, lambda: next(pages), timeout=60, interval=0,
                                     clock=lambda: 0, sleep=lambda _: None)
        self.assertEqual(state, 'settled')
        self.assertFalse(capacity.pending(lanes, jobs))
        self.assertEqual(capacity.evaluate(lanes, jobs)['failures'], [])

    def test_a_settled_inventory_ends_the_wait_without_the_run_wrapper(self):
        # Only recorded steps decide, so the run's own verdict job and its
        # completion are never part of the gate's wait.
        lanes = capacity.required_lanes()[:2]
        jobs, state = capacity.watch(lanes, lambda: [passing_job(lane['name']) for lane in lanes],
                                     timeout=6000, interval=0, clock=lambda: 0,
                                     sleep=lambda _: None)
        self.assertEqual(state, 'settled')

    def test_queued_and_uncreated_lanes_are_waited_for_not_failed(self):
        lanes = capacity.required_lanes()[:2]
        queued = {'name': CHAIN + lanes[0]['name'], 'status': 'queued',
                  'conclusion': None, 'steps': []}
        jobs, state = capacity.watch(lanes, lambda: [queued], timeout=0, interval=0,
                                     clock=lambda: 0, sleep=lambda _: None)
        self.assertIsNone(state)
        # Only the wait bound turns an unrecorded lane into a failure.
        self.assertTrue(capacity.evaluate(lanes, jobs)['failures'])

    def test_an_ambiguous_lane_is_final_and_not_awaited(self):
        lanes = capacity.required_lanes()[:1]
        duplicate = [passing_job(lanes[0]['name']), passing_job(lanes[0]['name'])]
        self.assertEqual(capacity.lane_state(duplicate), 'final')
        self.assertEqual(capacity.decided(lanes, duplicate), 'failed')

    def test_a_decided_failure_ends_the_wait_at_once(self):
        lanes = capacity.required_lanes()[:2]
        reads = []

        def read():
            reads.append(1)
            return [self.failing_job(lanes[0]['name']), self.pending_job(lanes[1]['name'])]

        jobs, state = capacity.watch(lanes, read, timeout=6000, interval=0,
                                     clock=lambda: 0, sleep=lambda _: None)
        self.assertEqual(state, 'failed')
        self.assertEqual(len(reads), 1)
        self.assertTrue(capacity.evaluate(lanes, jobs)['failures'])

    def test_steps_that_never_finalise_fail_closed(self):
        lanes = capacity.required_lanes()[:1]
        clock = iter([0, 61])
        jobs, state = capacity.watch(lanes, lambda: [self.pending_job(lanes[0]['name'])],
                                     timeout=60, interval=0, clock=lambda: next(clock),
                                     sleep=lambda _: None)
        self.assertIsNone(state)
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('not final yet', outcome['failures'][0])

    def test_a_repeatable_read_failure_is_not_a_verdict(self):
        lanes = capacity.required_lanes()[:1]
        pages = iter([urllib.error.HTTPError('url', 502, 'Bad Gateway', {}, None),
                      [passing_job(lanes[0]['name'])]])

        def read():
            page = next(pages)
            if isinstance(page, Exception):
                raise page
            return page

        jobs, state = capacity.watch(lanes, read, timeout=60, interval=0,
                                     clock=lambda: 0, sleep=lambda _: None)
        self.assertEqual(state, 'settled')
        self.assertEqual(capacity.evaluate(lanes, jobs)['failures'], [])

    def test_a_refused_read_fails_closed_without_waiting(self):
        lanes = capacity.required_lanes()[:1]
        refused = urllib.error.HTTPError('url', 403, 'Forbidden', {}, None)

        def read():
            raise refused

        with self.assertRaises(urllib.error.HTTPError):
            capacity.watch(lanes, read, timeout=6000, interval=0,
                           clock=lambda: 0, sleep=lambda _: None)

    def test_an_unreadable_payload_is_not_waited_for(self):
        lanes = capacity.required_lanes()[:1]

        def read():
            raise ValueError('Expecting value')

        with self.assertRaises(ValueError):
            capacity.watch(lanes, read, timeout=6000, interval=0,
                           clock=lambda: 0, sleep=lambda _: None)

    def test_unrepeatable_reads_fail_closed_when_the_wait_is_spent(self):
        lanes = capacity.required_lanes()[:1]
        unavailable = urllib.error.HTTPError('url', 503, 'Service Unavailable', {}, None)

        def read():
            raise unavailable

        clock = iter([0, 0, 61])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            capacity.watch(lanes, read, timeout=60, interval=0,
                           clock=lambda: next(clock), sleep=lambda _: None)
        self.assertEqual(caught.exception.code, 503)


class RunReaderTests(unittest.TestCase):
    def test_pagination_reads_every_recorded_job(self):
        pages = {1: {'jobs': [{'name': str(index)} for index in range(100)]},
                 2: {'jobs': [{'name': str(index)} for index in range(100, 105)]}}
        seen = []

        def opener(request, timeout):
            seen.append(request.full_url)
            page = int(request.full_url.rsplit('page=', 1)[1])
            return io.BytesIO(json.dumps(pages[page]).encode())

        jobs = capacity.fetch_jobs('owner/repo', 42, 'token', opener=opener)
        self.assertEqual(len(jobs), 105)
        self.assertEqual(len(seen), 2)
        self.assertIn('/repos/owner/repo/actions/runs/42/jobs', seen[0])
        self.assertTrue(all('filter=all' in url for url in seen))

    def test_a_job_repeated_across_pages_is_read_once(self):
        pages = {1: {'jobs': [{'id': index, 'name': str(index)} for index in range(100)]},
                 2: {'jobs': [{'id': index, 'name': str(index)} for index in range(98, 103)]}}

        def opener(request, timeout):
            page = int(request.full_url.rsplit('page=', 1)[1])
            return io.BytesIO(json.dumps(pages[page]).encode())

        self.assertEqual(len(capacity.fetch_jobs('owner/repo', 42, 'token', opener=opener)), 103)

    def test_unreadable_run_fails_closed(self):
        def unreadable(repository, run_id, token):
            raise urllib.error.URLError('network down')

        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                                   'GITHUB_RUN_ID': '42', 'GITHUB_TOKEN': 'token'}), \
                unittest.mock.patch.object(capacity, 'fetch_jobs', side_effect=unreadable), \
                contextlib.redirect_stdout(output):
            # A failing read is repeated until the wait is spent, so this call
            # spends no budget and still fails closed.
            self.assertEqual(capacity.main(['--wait-timeout', '0']), 1)
        self.assertIn('Cannot read the recorded jobs for this run:', output.getvalue())
        self.assertIn('network down', output.getvalue())

    def test_missing_run_identity_fails_closed(self):
        identity = {name: value for name, value in os.environ.items()
                    if name not in {'GITHUB_REPOSITORY', 'GITHUB_RUN_ID', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(capacity.main([]), 1)
        self.assertIn('are required to read the run', output.getvalue())

    def test_command_line_verdict_tolerates_one_loss_and_reports_a_failure(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        scenarios = {
            'tolerated': ([passing_job(lane['name']) for lane in lanes if lane is not lost]
                          + [never_started(lost['name'])], 0),
            'failed': ([passing_job(lane['name']) for lane in lanes if lane is not lost]
                       + [{**passing_job(lost['name']), 'conclusion': 'failure',
                           'steps': [{'name': 'Test installed Safari with both viewers and the 256-item planner',
                                      'conclusion': 'failure'}]}], 1),
        }
        for name, (jobs, status) in scenarios.items():
            with self.subTest(scenario=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'jobs.json'
                path.write_text(json.dumps(jobs), encoding='utf-8')
                summary = Path(directory) / 'summary.md'
                result = subprocess.run([sys.executable, str(SCRIPTS / 'acceptance-capacity.py'),
                                         '--jobs-from', str(path)], capture_output=True, text=True,
                                        env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)})
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn('Required lanes: 77', result.stdout)
                if status:
                    self.assertIn('recorded step(s) did not pass: Test installed Safari', result.stdout)
                else:
                    self.assertIn('Tolerated capacity losses: 1', result.stdout)
                self.assertIn('## Acceptance verdict', summary.read_text(encoding='utf-8'))


class CancelDecidedRunTests(unittest.TestCase):
    NAME = capacity.required_lanes()[0]['name']

    def failing(self):
        job = passing_job(self.NAME)
        job['conclusion'] = 'failure'
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner',
                         'conclusion': 'failure'}]
        return job

    def run_main(self, jobs, argv):
        environment = {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '7',
                       'GITHUB_TOKEN': 'token', 'REQUIRED_LANES': self.NAME}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, environment), \
                unittest.mock.patch.object(capacity, 'fetch_jobs', return_value=jobs), \
                unittest.mock.patch.object(capacity, 'cancel_run', return_value=True) as cancel, \
                contextlib.redirect_stdout(output):
            return capacity.main(argv), cancel, output.getvalue()

    def test_a_decided_failure_cancels_the_run_that_can_no_longer_report(self):
        result, cancel, _ = self.run_main([self.failing()],
                                          ['--run-id', '42', '--cancel-decided-run',
                                           '--wait-timeout', '0'])
        self.assertEqual(result, 1)
        cancel.assert_called_once_with('owner/repo', 42, 'token')

    def test_a_pass_and_a_tolerated_loss_are_never_cancelled(self):
        result, cancel, _ = self.run_main([passing_job(self.NAME)],
                                          ['--run-id', '42', '--cancel-decided-run',
                                           '--wait-timeout', '0'])
        self.assertEqual(result, 0)
        cancel.assert_not_called()

    def test_cancelling_is_opt_in(self):
        result, cancel, _ = self.run_main([self.failing()],
                                          ['--run-id', '42', '--wait-timeout', '0'])
        self.assertEqual(result, 1)
        cancel.assert_not_called()

    def test_a_refused_cancel_is_a_warning_and_never_a_pass(self):
        with unittest.mock.patch.object(capacity, 'cancel_run', return_value=False):
            output = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo',
                                                       'GITHUB_TOKEN': 'token',
                                                       'REQUIRED_LANES': self.NAME}), \
                    unittest.mock.patch.object(capacity, 'fetch_jobs', return_value=[self.failing()]), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(capacity.main(['--run-id', '42', '--cancel-decided-run',
                                                '--wait-timeout', '0']), 1)
        self.assertIn('could not be cancelled', output.getvalue())


class CancelRequestTests(unittest.TestCase):
    def test_cancel_posts_to_the_run_force_cancel_endpoint(self):
        seen = []

        def opener(request, timeout):
            seen.append((request.get_method(), request.full_url))
            return io.BytesIO(b'')

        self.assertTrue(capacity.cancel_run('owner/repo', 42, 'token', opener=opener))
        self.assertEqual(seen, [('POST', 'https://api.github.com/repos/owner/repo/'
                                       'actions/runs/42/force-cancel')])

    def test_cancel_transport_failure_is_reported_not_raised(self):
        def broken(request, timeout):
            raise urllib.error.URLError('offline')

        self.assertFalse(capacity.cancel_run('owner/repo', 42, 'token', opener=broken))


class AcquisitionDispatchTests(unittest.TestCase):
    """A tolerated loss starts the driver that asks for the runner again."""

    def lost_inventory(self):
        lanes = capacity.required_lanes()
        lost = macos_lane(lanes)
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not lost]
        return lanes, jobs + [never_started(lost['name'])]

    def run_main(self, jobs, argv, started=True):
        environment = {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '7',
                       'GITHUB_TOKEN': 'token'}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, environment), \
                unittest.mock.patch.object(capacity, 'fetch_jobs', return_value=jobs), \
                unittest.mock.patch.object(capacity, 'start_acquisition',
                                           return_value=started) as start, \
                contextlib.redirect_stdout(output):
            return capacity.main(argv), start, output.getvalue()

    def test_a_tolerated_loss_starts_the_driver_for_this_run(self):
        _, jobs = self.lost_inventory()
        result, start, output = self.run_main(
            jobs, ['--run-id', '42', '--start-acquisition', '--wait-timeout', '0'])
        self.assertEqual(result, 0)
        start.assert_called_once_with('owner/repo', 42, 'token', 'main')
        self.assertIn('to request 1 lost runner(s) again', output)

    def test_a_clean_run_starts_no_driver(self):
        lanes = capacity.required_lanes()
        result, start, _ = self.run_main(
            [passing_job(lane['name']) for lane in lanes],
            ['--run-id', '42', '--start-acquisition', '--wait-timeout', '0'])
        self.assertEqual(result, 0)
        start.assert_not_called()

    def test_a_recorded_failure_starts_no_driver(self):
        lanes = capacity.required_lanes()
        failed = macos_lane(lanes)
        job = passing_job(failed['name'])
        job.update(conclusion='failure',
                   steps=[{'name': 'Test both viewers and the 256-item planner',
                           'conclusion': 'failure'}])
        jobs = [passing_job(lane['name']) for lane in lanes if lane is not failed] + [job]
        result, start, _ = self.run_main(
            jobs, ['--run-id', '42', '--start-acquisition', '--wait-timeout', '0'])
        self.assertEqual(result, 1)
        start.assert_not_called()

    def test_a_driver_that_cannot_be_started_is_a_warning(self):
        _, jobs = self.lost_inventory()
        result, _, output = self.run_main(
            jobs, ['--run-id', '42', '--start-acquisition', '--wait-timeout', '0'],
            started=False)
        self.assertEqual(result, 0)
        self.assertIn('Could not start acceptance-acquisition.yml', output)

    def test_the_driver_is_never_started_without_the_flag(self):
        _, jobs = self.lost_inventory()
        result, start, _ = self.run_main(jobs, ['--run-id', '42', '--wait-timeout', '0'])
        self.assertEqual(result, 0)
        start.assert_not_called()


class AcquisitionRequestTests(unittest.TestCase):
    def test_dispatch_posts_the_run_to_the_driver_workflow(self):
        seen = []

        def opener(request, timeout):
            seen.append((request.get_method(), request.full_url, json.loads(request.data)))
            return io.BytesIO(b'')

        self.assertTrue(capacity.start_acquisition('owner/repo', 42, 'token', opener=opener))
        self.assertEqual(seen, [('POST', 'https://api.github.com/repos/owner/repo/actions/'
                                         'workflows/acceptance-acquisition.yml/dispatches',
                                 {'ref': 'main', 'inputs': {'run-id': '42'}})])

    def test_a_refused_dispatch_is_reported_not_raised(self):
        def broken(request, timeout):
            raise urllib.error.HTTPError('url', 403, 'Forbidden', {}, None)

        self.assertFalse(capacity.start_acquisition('owner/repo', 42, 'token', opener=broken))


class ConfiguredLaneTests(unittest.TestCase):
    NAME = 'Safari (macos-15, installed stable observation)'

    def test_named_lane_keeps_the_comma_inside_its_host(self):
        self.assertEqual(capacity.named_lanes(self.NAME + '\n'),
                         [{'lane': 'required', 'host': 'macos-15', 'name': self.NAME}])

    def test_named_lane_without_a_host_is_still_named(self):
        self.assertEqual(capacity.named_lanes('Some lane without a host')[0]['host'], '')
        lanes = capacity.named_lanes('Some lane without a host')
        lost = {'name': 'Some lane without a host', 'status': 'completed',
                'conclusion': 'cancelled', 'steps': []}
        self.assertEqual(len(capacity.evaluate(lanes, [lost], tolerate_lost=False)['failures']), 1)

    def test_configured_lane_records_a_real_pass(self):
        lanes = capacity.named_lanes(self.NAME)
        job = {'name': self.NAME, 'status': 'completed', 'conclusion': 'success',
               'steps': [{'name': 'Test installed Safari with both viewers and the 256-item planner',
                          'conclusion': 'success'}]}
        outcome = capacity.evaluate(lanes, [job], tolerate_lost=False)
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['passed'], [self.NAME])

    def test_configured_lane_never_tolerates_a_lost_runner(self):
        lanes = capacity.named_lanes(self.NAME)
        job = {'name': self.NAME, 'status': 'completed', 'conclusion': 'cancelled', 'steps': []}
        outcome = capacity.evaluate(lanes, [job], tolerate_lost=False)
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('was never provisioned (cancelled)', outcome['failures'][0])
        self.assertIn('re-run the workflow', outcome['failures'][0])

    def test_solitary_loss_still_fails_while_the_host_rule_applies(self):
        lanes = capacity.named_lanes(self.NAME)
        job = {'name': self.NAME, 'status': 'completed', 'conclusion': 'cancelled', 'steps': []}
        outcome = capacity.evaluate(lanes, [job])
        self.assertIn('every recorded lane on this host was lost', outcome['failures'][0])

    def test_configured_lane_command_fails_when_the_observation_did_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'jobs.json'
            path.write_text(json.dumps([{'name': self.NAME, 'status': 'completed',
                                         'conclusion': 'cancelled', 'steps': []}]), encoding='utf-8')
            summary = Path(directory) / 'summary.md'
            result = subprocess.run([sys.executable, str(SCRIPTS / 'acceptance-capacity.py'),
                                     '--jobs-from', str(path)], capture_output=True, text=True,
                                    env={**os.environ, 'REQUIRED_LANES': self.NAME,
                                         'GITHUB_STEP_SUMMARY': str(summary)})
            written = summary.read_text(encoding='utf-8')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('Required lanes: 1', result.stdout)
        self.assertIn('Recorded passes: 0', result.stdout)
        self.assertIn('macos-15 was never provisioned (cancelled)', result.stdout)
        self.assertIn(self.NAME, written)


if __name__ == '__main__':
    unittest.main()
