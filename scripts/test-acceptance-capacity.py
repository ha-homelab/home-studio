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


def passing_job(name, chain='checks / check-0 / platforms / '):
    return {'name': chain + name, 'status': 'completed', 'conclusion': 'success',
            'steps': [{'name': 'Test both viewers and the 256-item planner', 'conclusion': 'success'}]}


def never_started(name, chain='checks / check-0 / platforms / ', conclusion='cancelled'):
    return {'name': chain + name, 'status': 'completed', 'conclusion': conclusion, 'steps': []}


class RequiredLaneTests(unittest.TestCase):
    def test_inventory_names_every_required_lane_once(self):
        lanes = capacity.required_lanes()
        self.assertEqual(len(lanes), 77)
        self.assertEqual(len({lane['name'] for lane in lanes}), 77)
        self.assertEqual({lane['lane'] for lane in lanes},
                         {'install', 'browser', 'native-browser', 'safari'})
        self.assertIn({'lane': 'safari', 'host': 'macos-15',
                       'name': 'Safari (macos-15, installed stable)'}, lanes)
        self.assertIn('Browser (macos-15, webkit-27.2-pw1.64.0-phone)', {lane['name'] for lane in lanes})

    def test_every_lane_records_a_pass_when_all_steps_succeed(self):
        lanes = capacity.required_lanes()
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes])
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['passed']), 77)

    def test_unprefixed_and_prefixed_names_both_attribute_to_the_lane(self):
        lanes = capacity.required_lanes()[:1]
        outcome = capacity.evaluate(lanes, [passing_job(lanes[0]['name'], chain='')])
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(len(outcome['passed']), 1)


class CapacityToleranceTests(unittest.TestCase):
    def test_never_started_macos_lane_is_tolerated_and_reported(self):
        lanes = capacity.required_lanes()
        jobs = [passing_job(lane['name']) for lane in lanes]
        jobs[4] = never_started(lanes[4]['name'])
        outcome = capacity.evaluate(lanes, jobs)
        self.assertEqual(outcome['failures'], [])
        self.assertEqual(outcome['capacity'], [f'{lanes[4]["name"]}: never started on {lanes[4]["host"]} (cancelled)'])
        self.assertEqual(len(outcome['passed']), 76)

    def test_never_started_lane_outside_macos_is_a_failure(self):
        lanes = capacity.required_lanes()
        job = next(lane for lane in lanes if lane['host'] == 'windows-2022')
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes
                                            if lane is not job] + [never_started(job['name'])])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('which has no known capacity constraint', outcome['failures'][0])

    def test_never_started_lane_with_an_impossible_conclusion_is_a_failure(self):
        lanes = capacity.required_lanes()
        job = next(lane for lane in lanes if lane['host'] == 'macos-15')
        outcome = capacity.evaluate(lanes, [passing_job(lane['name']) for lane in lanes
                                            if lane is not job]
                                    + [never_started(job['name'], conclusion='success')])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('no steps recorded but the job concluded success', outcome['failures'][0])

    def test_capacity_budget_stops_a_systemic_macos_outage(self):
        lanes = capacity.required_lanes()
        macos = [lane for lane in lanes if lane['host'] == 'macos-15']
        jobs = [passing_job(lane['name']) for lane in lanes if lane not in macos]
        jobs.extend(never_started(lane['name']) for lane in macos)
        tolerated = capacity.evaluate(lanes, jobs, budget=len(macos))
        self.assertEqual(tolerated['failures'], [])
        self.assertEqual(len(tolerated['capacity']), len(macos))
        exhausted = capacity.evaluate(lanes, jobs, budget=len(macos) - 1)
        self.assertEqual(len(exhausted['failures']), 1)
        self.assertIn(f'exceed the capacity budget of {len(macos) - 1}', exhausted['failures'][0])

    def test_selected_but_failing_step_still_fails_the_verdict(self):
        lanes = capacity.required_lanes()[:1]
        job = passing_job(lanes[0]['name'])
        job.update(conclusion='failure')
        job['steps'] = [{'name': 'Test both viewers and the 256-item planner', 'conclusion': 'failure'},
                        {'name': 'Preserve synthetic browser diagnostics and toolchain identity',
                         'conclusion': 'success'}]
        outcome = capacity.evaluate(lanes, [job])
        self.assertEqual(outcome['passed'], [])
        self.assertEqual(len(outcome['failures']), 1)
        self.assertIn('failure; blocking step(s): Test both viewers and the 256-item planner',
                      outcome['failures'][0])

    def test_cancelled_mid_run_is_a_failure_not_capacity(self):
        lanes = capacity.required_lanes()[:1]
        job = passing_job(lanes[0]['name'])
        job.update(conclusion='cancelled')
        job['steps'] = [{'name': 'Install and verify the isolated pinned browser toolchain',
                         'conclusion': 'cancelled'}]
        outcome = capacity.evaluate(lanes, [job])
        self.assertEqual(outcome['capacity'], [])
        self.assertEqual(len(outcome['failures']), 1)

    def test_missing_duplicate_and_incomplete_jobs_fail_closed(self):
        lanes = capacity.required_lanes()[:2]
        missing = capacity.evaluate(lanes, [passing_job(lanes[0]['name'])])
        self.assertEqual(len(missing['failures']), 1)
        self.assertIn('no recorded job', missing['failures'][0])
        duplicated = capacity.evaluate(lanes, [passing_job(lanes[0]['name']),
                                              passing_job(lanes[0]['name']),
                                              passing_job(lanes[1]['name'])])
        self.assertEqual(len(duplicated['failures']), 1)
        self.assertIn('no single result can be attributed', duplicated['failures'][0])
        running = passing_job(lanes[0]['name'])
        running['status'] = 'in_progress'
        incomplete = capacity.evaluate(lanes, [running, passing_job(lanes[1]['name'])])
        self.assertEqual(len(incomplete['failures']), 1)
        self.assertIn('did not complete', incomplete['failures'][0])


class RunReaderTests(unittest.TestCase):
    def test_pagination_reads_every_recorded_job(self):
        pages = {1: {'jobs': [{'name': str(index)} for index in range(100)]},
                 2: {'jobs': [{'name': str(index)} for index in range(100, 105)]}}
        seen = []

        def opener(request, timeout):
            import io
            seen.append(request.full_url)
            page = int(request.full_url.rsplit('page=', 1)[1])
            return io.BytesIO(json.dumps(pages[page]).encode())

        jobs = capacity.fetch_jobs('owner/repo', 42, 'token', opener=opener)
        self.assertEqual(len(jobs), 105)
        self.assertEqual(len(seen), 2)
        self.assertIn('/repos/owner/repo/actions/runs/42/jobs', seen[0])
        self.assertTrue(all('filter=all' in url for url in seen))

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
        capability = {name: value for name, value in os.environ.items()
                      if name not in {'GITHUB_REPOSITORY', 'GITHUB_RUN_ID', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, capability, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(capacity.main([]), 1)
        self.assertIn('are required to read the run', output.getvalue())

    def test_command_line_verdict_reports_tolerated_and_failed_lanes(self):
        lanes = capacity.required_lanes()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = root / 'jobs.json'
            summary = root / 'summary.md'
            failing = next(lane for lane in lanes if lane['lane'] == 'safari')
            payload = [passing_job(lane['name']) for lane in lanes
                       if lane is not failing and lane['host'] == 'macos-15']
            payload.append(never_started(failing['name']))
            payload.append(passing_job(failing['name']))
            jobs.write_text(json.dumps(payload), encoding='utf-8')
            environment = {**os.environ, 'GITHUB_STEP_SUMMARY': str(summary), 'CAPACITY_BUDGET': '2'}
            result = subprocess.run([sys.executable, str(SCRIPTS / 'acceptance-capacity.py'),
                                     '--jobs-from', str(jobs)], capture_output=True, text=True,
                                    env=environment)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('no single result can be attributed', result.stdout)
            self.assertIn('Required lanes: 77', result.stdout)
            self.assertIn('## Acceptance verdict', summary.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
