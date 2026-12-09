#!/usr/bin/env python3
"""Require a recorded result from every acceptance lane, not a lost runner.

A GitHub-hosted runner that is never provisioned produces a job that never
starts: it records no steps and finishes cancelled before any acceptance
command runs. That is a capacity loss, not a validation result. The matrix therefore runs as its own dispatched run, and this verdict decides that run's
result from its recorded steps: the required gate starts the run, waits for one
recorded result per lane, and judges it here instead of inheriting a
cancellation from it. That wait ends at the first definite failure, which can be
decided long before the run finishes, and otherwise at the last lane, without
waiting for the run wrapper or its own verdict job. A job-list read the API
cannot answer right now is read again within that wait instead of deciding the
verdict, because a gateway or service error is not a lane result.

Step results are the evidence because `continue-on-error` hides a job result
from `needs` and can hide it from the job's own conclusion, while the recorded
steps keep their real result. GitHub finalises those step results a short time
after a job completes, so a step without a result yet is waited for, bounded,
instead of being read as a failure.

In the release gate a loss is tolerated only on a macOS host, where arm64
provisioning is the documented constraint, and only while another lane on the
same host recorded a real pass, so an outage that takes a whole host still
fails. A lane configured through `REQUIRED_LANES` never tolerates a loss: a
single weekly observation with no recorded result has observed nothing, so
reporting it green would erase the signal it exists to provide.

`--tier` chooses the reviewed inventory this verdict requires: `core` is the
subset a pull request gate starts, `full` the complete nightly matrix. A run
judges the same tier it started.

Any lane whose recorded step did not pass, a missing or ambiguous job, and an
unreadable job list always fail.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
MANIFEST = SCRIPTS / 'browser-matrix.json'
API_VERSION = '2022-11-28'
DISPLAY_NAMES = {
    'install': 'Package and install ({os})',
    'browser': 'Browser ({os}, {id})',
    'native-browser': 'Native browser ({os}, {id})',
    'safari': 'Safari ({os}, installed stable)',
}
# The driver that asks GitHub for a runner a macOS lane never received. It is
# dispatched explicitly: this run is created with the repository token, so its
# completion raises no `workflow_run` event that could start one.
ACQUISITION_WORKFLOW = 'acceptance-acquisition.yml'
PASSING_STEP_RESULTS = {'success', 'skipped', 'neutral'}
LOST_JOB_CONCLUSIONS = {'cancelled', 'failure'}
# The jobs API answers these while it is briefly unavailable or throttling, so
# the same read can succeed and none of them is a lane result.
REPEATABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
HOST_PATTERN = re.compile(r'\(([^(),]+)(?:,|\))')


def _expander():
    spec = importlib.util.spec_from_file_location('browser_matrix', SCRIPTS / 'browser-matrix.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('Cannot load the reviewed browser matrix expansion')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def required_lanes(manifest_path=MANIFEST, tier='full'):
    """Name every job the required acceptance workflow must record."""
    expander = _expander()
    manifest = expander.load_manifest(Path(manifest_path))
    rows = expander.expand(manifest, tier)
    install = [{'lane': 'install', 'host': host, 'name': DISPLAY_NAMES['install'].format(os=host)}
               for host in manifest['platforms']]
    browser = [{'lane': 'browser', 'host': row['os'],
                'name': DISPLAY_NAMES['browser'].format(os=row['os'], id=row['id'])}
               for row in rows['browser']['include']]
    native = [{'lane': 'native-browser', 'host': row['os'],
               'name': DISPLAY_NAMES['native-browser'].format(os=row['os'], id=row['id'])}
              for row in rows['native']['include']]
    safari = [{'lane': 'safari', 'host': host, 'name': DISPLAY_NAMES['safari'].format(os=host)}
              for host in manifest['safari']]
    return install + browser + native + safari


def named_lanes(value):
    """Read required job names from a one-per-line list, with their host."""
    lanes = []
    for line in value.splitlines():
        name = line.strip()
        if not name:
            continue
        match = HOST_PATTERN.search(name)
        lanes.append({'lane': 'required', 'host': match.group(1) if match else '', 'name': name})
    return lanes


def index_jobs(lanes, jobs):
    """Attach each recorded job to the one lane whose name it ends with.

    A re-run repeats the lane inventory under a higher `run_attempt`, and the
    jobs API lists every attempt. The latest attempt is the run's current
    result, so it replaces an earlier attempt's job for the same lane: a lane
    that a re-run collected after a lost attempt then records that pass instead
    of two jobs nobody can attribute. Two jobs of one attempt still fail,
    because no single result can be attributed to the lane.
    """
    indexed = {lane['name']: [] for lane in lanes}
    for job in jobs:
        name = job.get('name') or ''
        owners = [lane['name'] for lane in lanes
                  if name == lane['name'] or name.endswith(' / ' + lane['name'])]
        if owners:
            indexed[max(owners, key=len)].append(job)
    for name, matches in indexed.items():
        attempts = [job.get('run_attempt') for job in matches]
        numbered = {attempt for attempt in attempts if isinstance(attempt, int)}
        # Only a lane that recorded one job per attempt can be narrowed to its
        # latest attempt; an unstated attempt is not the older one.
        if len(matches) > 1 and len(numbered) > 1 and len(numbered) == len(attempts):
            latest = max(numbered)
            indexed[name] = [job for job in matches if job.get('run_attempt') == latest]
    return indexed


def classify(matches):
    """Return `passed`, `lost` or `failed` for one lane and an explanation."""
    if not matches:
        return 'failed', 'no recorded job for this required lane'
    if len(matches) > 1:
        return 'failed', f'{len(matches)} recorded jobs, so no single result can be attributed'
    job = matches[0]
    if job.get('status') != 'completed':
        return 'failed', f'the job did not complete ({job.get("status")})'
    steps = job.get('steps') or []
    if steps:
        if any(not step.get('conclusion') for step in steps):
            return 'pending', 'the job\'s step results are not final yet'
        blocked = [step.get('name') or 'unnamed step' for step in steps
                   if step.get('conclusion') not in PASSING_STEP_RESULTS]
        if blocked:
            return 'failed', f'recorded step(s) did not pass: {", ".join(blocked)}'
        return 'passed', ''
    if job.get('conclusion') not in LOST_JOB_CONCLUSIONS:
        return 'failed', f'no steps recorded but the job concluded {job.get("conclusion")}'
    return 'lost', job.get('conclusion')


def pending(lanes, jobs):
    """Report whether any required lane is still missing a final step result."""
    indexed = index_jobs(lanes, jobs)
    return any(classify(indexed[lane['name']])[0] == 'pending' for lane in lanes)


def lane_state(matches):
    """Report whether one lane has recorded its final result yet.

    A lane with no job, a job that has not completed, or a completed job whose
    steps are still finalising has recorded nothing the verdict can read, so the
    gate waits for it, bounded by the wait timeout. An ambiguous attribution is
    final: waiting cannot separate two jobs that claim the same lane.
    """
    if len(matches) > 1:
        return 'final'
    if not matches or matches[0].get('status') != 'completed':
        return 'waiting'
    return 'waiting' if any(step.get('conclusion') is None
                            for step in (matches[0].get('steps') or [])) else 'final'


def decided(lanes, jobs):
    """Name the outcome the moment it can no longer change."""
    indexed = index_jobs(lanes, jobs)
    states = [(lane_state(indexed[lane['name']]), lane) for lane in lanes]
    if any(state == 'final' and classify(indexed[lane['name']])[0] == 'failed'
           for state, lane in states):
        return 'failed'
    return 'settled' if all(state == 'final' for state, _ in states) else None


def repeatable(error):
    """Report whether another read of the same job list can succeed."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in REPEATABLE_HTTP_STATUS
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError))


def watch(lanes, read, timeout=300, interval=20, clock=time.monotonic, sleep=time.sleep):
    """Read the recorded jobs until the verdict is decided or the wait is spent.

    A read that fails repeatably is not a lane result: the wait keeps its
    deadline and reads again. Only a read that another attempt cannot fix, or
    the spent deadline, ends the wait with an error.
    """
    deadline, error = clock() + timeout, None
    while True:
        try:
            jobs = read()
        except (urllib.error.URLError, OSError) as failure:
            if not repeatable(failure):
                raise
            error = failure
        else:
            error = None
            state = decided(lanes, jobs)
            if state is not None or clock() >= deadline:
                return jobs, state
        if error is not None and clock() >= deadline:
            raise error
        sleep(interval)


def evaluate(lanes, jobs, tolerate_lost=True):
    """Split the recorded jobs into real passes, capacity losses and failures."""
    indexed = index_jobs(lanes, jobs)
    passed, capacity, failures = [], [], []
    for lane in lanes:
        name, host = lane['name'], lane['host']
        kind, detail = classify(indexed[name])
        if kind == 'passed':
            passed.append(name)
        elif kind != 'lost':
            failures.append(f'{name}: {detail}')
        elif not tolerate_lost:
            failures.append(f'{name}: {host or "the runner"} was never provisioned ({detail}), '
                            'so this lane recorded no result; re-run the workflow')
        elif not str(host).startswith('macos-'):
            failures.append(f'{name}: never started on {host}, which has no known capacity constraint')
        else:
            capacity.append({'name': name, 'host': host, 'conclusion': detail})
    exercised = {lane['host'] for lane in lanes if lane['name'] in passed}
    for host in sorted({item['host'] for item in capacity} - exercised):
        failures.append(f'{host}: every recorded lane on this host was lost, so the host is not exercised')
    return {'required': len(lanes), 'passed': passed, 'capacity': capacity, 'failures': failures}


def fetch_jobs(repository, run_id, token, opener=urllib.request.urlopen):
    """Read every recorded job of this run, following pagination."""
    jobs, seen, page = [], set(), 1
    while True:
        request = urllib.request.Request(
            f'https://api.github.com/repos/{repository}/actions/runs/{run_id}/jobs'
            f'?filter=all&per_page=100&page={page}',
            headers={'Accept': 'application/vnd.github+json',
                     'Authorization': 'Bearer ' + token,
                     'X-GitHub-Api-Version': API_VERSION})
        with opener(request, timeout=30) as response:
            payload = json.load(response)
        batch = payload.get('jobs') or []
        for job in batch:
            # A job can move between pages while the list changes.
            if (job.get('id'), job.get('name')) not in seen:
                seen.add((job.get('id'), job.get('name')))
                jobs.append(job)
        if len(batch) < 100:
            return jobs
        page += 1


def cancel_run(repository, run_id, token, opener=urllib.request.urlopen):
    """Stop a run whose verdict is already a failure, freeing its queued lanes."""
    request = urllib.request.Request(
        f'https://api.github.com/repos/{repository}/actions/runs/{run_id}/force-cancel',
        data=b'', method='POST',
        headers={'Accept': 'application/vnd.github+json',
                 'Authorization': 'Bearer ' + token,
                 'X-GitHub-Api-Version': API_VERSION})
    try:
        with opener(request, timeout=30) as response:
            response.read()
    except (urllib.error.URLError, OSError):
        return False
    return True


def start_acquisition(repository, run_id, token, ref='main',
                      workflow=ACQUISITION_WORKFLOW, opener=urllib.request.urlopen):
    """Start the driver that requests these lost runners again.

    A dispatch carries the run it describes, so the driver asks for that run's
    failed and cancelled jobs again. A refusal or a transport failure is
    reported, never raised: the verdict already recorded the loss, and a retry
    that could not be requested must not turn a tolerated loss into a failure
    of the lane results.
    """
    request = urllib.request.Request(
        f'https://api.github.com/repos/{repository}/actions/workflows/{workflow}/dispatches',
        data=json.dumps({'ref': ref, 'inputs': {'run-id': str(run_id)}}).encode('utf-8'),
        method='POST',
        headers={'Accept': 'application/vnd.github+json',
                 'Authorization': 'Bearer ' + token,
                 'X-GitHub-Api-Version': API_VERSION})
    try:
        with opener(request, timeout=30) as response:
            response.read()
    except (urllib.error.URLError, OSError):
        return False
    return True


def render(outcome):
    lines = [
        f'- Required lanes: {outcome["required"]}',
        f'- Recorded passes: {len(outcome["passed"])}',
        f'- Tolerated capacity losses: {len(outcome["capacity"])}',
    ]
    if outcome['capacity']:
        lines.append('')
        lines.append('The gate tolerates these because the runner was never provisioned; re-run the workflow to collect them.')
        lines.extend(f'  - {item["name"]}: never started on {item["host"]} ({item["conclusion"]})'
                     for item in outcome['capacity'])
    if outcome['failures']:
        lines.append('')
        lines.append('Failures:')
        lines.extend(f'  - {item}' for item in outcome['failures'])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    parser.add_argument('--tier', choices=('core', 'full'), default='full',
                        help='Reviewed tier this run must record (default: full)')
    parser.add_argument('--jobs-from', type=Path,
                        help='Read the recorded jobs from this JSON file instead of the run')
    parser.add_argument('--run-id', default=None,
                        help='Run to judge when it is not the current one')
    parser.add_argument('--wait-timeout', type=int, default=300,
                        help='Seconds to wait for a recorded result from every lane')
    parser.add_argument('--wait-interval', type=int, default=20)
    parser.add_argument('--cancel-decided-run', action='store_true',
                        help='Cancel the judged run once a definite failure is recorded')
    parser.add_argument('--start-acquisition', action='store_true',
                        help='Start the driver that requests a tolerated lost runner again')
    parser.add_argument('--acquisition-ref', default='main',
                        help='Default branch the acquisition driver is dispatched from')
    args = parser.parse_args(argv)
    configured = os.environ.get('REQUIRED_LANES', '').strip()
    try:
        lanes = named_lanes(configured) if configured else required_lanes(args.manifest, args.tier)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f'::error::Cannot read the required acceptance inventory: {error}')
        return 1
    if not lanes:
        print('::error::No required lanes were configured')
        return 1
    repository = os.environ.get('GITHUB_REPOSITORY', '')
    run_id = args.run_id or os.environ.get('GITHUB_RUN_ID', '')
    token = os.environ.get('GITHUB_TOKEN', '')
    if args.jobs_from is None and (not repository or not run_id.isdigit() or not token):
        print('::error::GITHUB_REPOSITORY, GITHUB_RUN_ID and GITHUB_TOKEN are required to read the run')
        return 1

    def read_jobs():
        if args.jobs_from is not None:
            return json.loads(args.jobs_from.read_text(encoding='utf-8'))
        return fetch_jobs(repository, int(run_id), token)

    try:
        jobs, state = watch(lanes, read_jobs, args.wait_timeout, args.wait_interval)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot read the recorded jobs for this run: {error}')
        return 1
    if state == 'failed' and args.cancel_decided_run:
        # The verdict is already a failure, so the lanes still waiting for a
        # runner carry no information the gate can use; releasing them lets
        # the next attempt start sooner.
        if not cancel_run(repository, int(run_id), token):
            print('::warning::The accepted run could not be cancelled after a decided failure')
    outcome = evaluate(lanes, jobs, tolerate_lost=not configured)
    for item in outcome['capacity']:
        print(f'::warning::Tolerated capacity loss: {item["name"]} never started on {item["host"]} ({item["conclusion"]})')
    for item in outcome['failures']:
        print(f'::error::{item}')
    if args.start_acquisition and outcome['capacity']:
        # The loss is tolerated, so the run can end green while this lane has no
        # result. Asking GitHub for that runner again is the only way to collect
        # it, and a driver that could not be started is reported here.
        if start_acquisition(repository, int(run_id), token, args.acquisition_ref):
            print(f'::notice::Started {ACQUISITION_WORKFLOW} to request '
                  f'{len(outcome["capacity"])} lost runner(s) again')
        else:
            print(f'::warning::Could not start {ACQUISITION_WORKFLOW}, so these lanes '
                  'record no result until the run is re-run')
    summary = render(outcome)
    print(summary)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write('## Acceptance verdict\n\n' + summary + '\n')
    return 1 if outcome['failures'] else 0


if __name__ == '__main__':
    sys.exit(main())
