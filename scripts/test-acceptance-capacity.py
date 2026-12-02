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


class SettledStepTests(unittest.TestCase):
    def pending_job(self, name):
        job = passing_job(name)
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner', 'conclusion': None}]
        return job

    def test_unfinalised_steps_are_not_a_verdict(self):
        lanes = capacity.required_lanes()[:1]
        kind, detail = capacity.classify([self.pending_job(lanes[0]['name'])])
        self.assertEqual(kind, 'pending')
        self.assertIn('not final yet', detail)
        self.assertTrue(capacity.pending(lanes, [self.pending_job(lanes[0]['name'])]))

    def test_verdict_waits_for_steps_to_finalise(self):
        lanes = capacity.required_lanes()[:1]
        pages = iter([[self.pending_job(lanes[0]['name'])], [passing_job(lanes[0]['name'])]])
        settled = capacity.settle(lanes, lambda: next(pages), timeout=60, interval=0,
                                  clock=lambda: 0, sleep=lambda _: None)
        self.assertFalse(capacity.pending(lanes, settled))
        self.assertEqual(capacity.evaluate(lanes, settled)['failures'], [])

    def test_steps_that_never_finalise_fail_closed(self):
        lanes = capacity.required_lanes()[:1]
        clock = iter([0, 61])
        settled = capacity.settle(lanes, lambda: [self.pending_job(lanes[0]['name'])], timeout=60,
                                  interval=0, clock=lambda: next(clock), sleep=lambda _: None)
        outcome = capacity.evaluate(lanes, settled)
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('not final yet', outcome['failures'][0])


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
            self.assertEqual(capacity.main([]), 1)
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
