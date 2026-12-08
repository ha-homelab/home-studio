#!/usr/bin/env python3
"""Ask GitHub again for a runner that a lost acceptance lane never received.

A GitHub-hosted macOS arm64 runner is sometimes never provisioned. The lane is
then cancelled before its first step, records no step at all, and the whole run
keeps that cancellation as its conclusion, even while every lane that did start
passed and the run's own `Acceptance verdict` job passed. The recorded case is
run 48159380271: `Browser (macos-15, chromium-...)` was cancelled sixteen
minutes after it was queued, with no runner name and no steps.

A cancellation is not a validation result, so this command asks for the same
workflow run again through `rerun-failed-jobs`. That request repeats the failed
and cancelled jobs of the run, so it asks GitHub for the same runner again, with
the same lane name, the same browser pins and the same assertions. It retries up
to `--max-attempts` times, which is read from the run's own attempt number, and
never retries a real failure: a lane whose recorded step did not pass is a
result, and asking again would only repeat it. A lane on Windows or Linux is not
retried either, because only macOS arm64 provisioning has the documented
capacity constraint.

Only a lost macOS lane is worth another attempt, so the command stays silent
when every lane recorded a result. Spending the attempts or the budget is a
warning, not an error: the run keeps its red conclusion, which is the truth
after ten attempts. A refused rerun, or a run the API cannot describe, fails the
command, because another attempt cannot fix that.

The jobs API lists every attempt with `filter=all`, so `acceptance-capacity.py`
reads the latest attempt of each lane; a lane that a later attempt collected
then records that pass instead of two unattributable jobs.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
API = 'https://api.github.com'
API_VERSION = '2022-11-28'
MACOS_PREFIX = 'macos-'
# The default total budget stays inside the job that starts this command.
DEFAULT_BUDGET = 16200


def _capacity():
    """Load the verdict this command repeats, so both read one inventory."""
    spec = importlib.util.spec_from_file_location('acceptance_capacity',
                                                  SCRIPTS / 'acceptance-capacity.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('Cannot load the acceptance verdict this command repeats')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capacity = _capacity()


def read_run(repository, run_id, token, opener=urllib.request.urlopen):
    """Read the run's status and attempt number, and refuse an empty answer."""
    url = f'{API}/repos/{repository}/actions/runs/{run_id}'
    message = urllib.request.Request(
        url, headers={'Accept': 'application/vnd.github+json',
                      'Authorization': 'Bearer ' + token,
                      'X-GitHub-Api-Version': API_VERSION})
    with opener(message, timeout=30) as response:
        run = json.load(response)
    if not isinstance(run, dict) or not isinstance(run.get('run_attempt'), int):
        raise ValueError(f'run {run_id} answered without an attempt number')
    return run


def rerun_failed_jobs(repository, run_id, token, opener=urllib.request.urlopen):
    """Repeat the failed and cancelled jobs of this run, asking for their runners."""
    url = f'{API}/repos/{repository}/actions/runs/{run_id}/rerun-failed-jobs'
    message = urllib.request.Request(
        url, data=b'', method='POST',
        headers={'Accept': 'application/vnd.github+json',
                 'Authorization': 'Bearer ' + token,
                 'X-GitHub-Api-Version': API_VERSION})
    with opener(message, timeout=30) as response:
        response.read()


def retrying(action, timeout, interval, clock, sleep, what):
    """Call the API again after a repeatable failure, within one budget.

    A definite refusal is raised at once, and so is the last failure once the
    budget is spent: neither leaves this command anything it can retry.
    """
    deadline = clock() + timeout
    while True:
        try:
            return action()
        except (urllib.error.URLError, OSError) as error:
            if not capacity.repeatable(error) or clock() >= deadline:
                raise
            print(f'::warning::{what} failed ({error}); retrying')
            sleep(interval)


def lost_lanes(lanes, jobs):
    """Name the required macOS lanes whose recorded job never started.

    Only a completed job with no step on a macOS host is a lost runner. A lane
    with no job, a lane whose step failed, and a lane still queued are not lost:
    they have a result, a failure, or work still in progress.
    """
    indexed = capacity.index_jobs(lanes, jobs)
    lost = []
    for lane in lanes:
        if not str(lane['host']).startswith(MACOS_PREFIX):
            continue
        kind, detail = capacity.classify(indexed[lane['name']])
        if kind == 'lost':
            lost.append({'name': lane['name'], 'host': lane['host'], 'conclusion': detail})
    return lost


def wait_completed(repository, run_id, token, timeout, interval=20,
                   clock=time.monotonic, sleep=time.sleep,
                   opener=urllib.request.urlopen):
    """Wait, bounded, until GitHub accepts another attempt for this run.

    A rerun cannot be requested while the run is still in progress. A read the
    API cannot answer right now keeps the deadline and reads again, because a
    gateway or service error says nothing about the run.
    """
    deadline, problem = clock() + timeout, None
    while True:
        try:
            run = read_run(repository, run_id, token, opener=opener)
        except (urllib.error.URLError, OSError) as error:
            if not capacity.repeatable(error):
                raise
            run, problem = None, error
        else:
            problem = None
            if run.get('status') == 'completed':
                return run
        if clock() >= deadline:
            if problem is not None:
                raise problem
            raise TimeoutError(f'run {run_id} was still running after {timeout}s')
        if problem is not None:
            print(f'::warning::Reading run {run_id} failed ({problem}); retrying')
        sleep(interval)


def wait_attempt(repository, run_id, token, attempt, timeout, interval=20,
                 clock=time.monotonic, sleep=time.sleep,
                 opener=urllib.request.urlopen):
    """Wait, bounded, until GitHub records the attempt the rerun requested."""
    deadline, problem = clock() + timeout, None
    while True:
        try:
            run = read_run(repository, run_id, token, opener=opener)
        except (urllib.error.URLError, OSError) as error:
            if not capacity.repeatable(error):
                raise
            run, problem = None, error
        else:
            problem = None
            if run['run_attempt'] > attempt:
                return run['run_attempt']
        if clock() >= deadline:
            if problem is not None:
                raise problem
            raise TimeoutError(f'run {run_id} did not record attempt {attempt + 1} '
                               f'within {timeout}s')
        if problem is not None:
            print(f'::warning::Reading run {run_id} failed ({problem}); retrying')
        sleep(interval)


def attempt_jobs(repository, run_id, token, attempt, opener=urllib.request.urlopen):
    """Read the jobs of one attempt, so an older attempt cannot decide it."""
    return [job for job in capacity.fetch_jobs(repository, run_id, token, opener=opener)
            if (job.get('run_attempt') or 0) >= attempt]


def retry_lost(repository, run_id, token, max_attempts=10, wait_timeout=1800,
               wait_interval=20, budget=DEFAULT_BUDGET, settle_timeout=900,
               attempt_timeout=300, lanes=None, clock=time.monotonic,
               sleep=time.sleep, opener=urllib.request.urlopen):
    """Request the runner again until every lost lane records, or attempts end.

    `settle_timeout` bounds one wait for the run to become complete, the new
    attempt to appear and its lost lanes to record. The attempts are counted
    from the run's own attempt number, so a process that is started by each
    completed attempt cannot exceed the reviewed total either.
    """
    lanes = capacity.required_lanes() if lanes is None else lanes
    deadline = clock() + budget
    history = []
    run = retrying(lambda: read_run(repository, run_id, token, opener=opener),
                   attempt_timeout, wait_interval, clock, sleep,
                   f'Reading run {run_id}')
    attempt = run['run_attempt']
    while True:
        jobs = capacity.fetch_jobs(repository, run_id, token, opener=opener)
        lost = lost_lanes(lanes, jobs)
        if not lost:
            return {'run_id': run_id, 'attempt': attempt, 'history': history,
                    'lost': [], 'reason': 'every lane recorded a result'}
        history.append({'attempt': attempt, 'lost': lost})
        for item in lost:
            print(f'::warning::Attempt {attempt}: {item["name"]} never started on '
                  f'{item["host"]} ({item["conclusion"]})')
        if attempt >= max_attempts:
            return {'run_id': run_id, 'attempt': attempt, 'history': history, 'lost': lost,
                    'reason': f'the {max_attempts} documented attempts did not obtain the runner'}
        if clock() >= deadline:
            return {'run_id': run_id, 'attempt': attempt, 'history': history, 'lost': lost,
                    'reason': 'the retry budget is spent'}
        settle = max(1, min(settle_timeout, int(deadline - clock())))
        wait_completed(repository, run_id, token, settle, wait_interval, clock, sleep, opener)
        retrying(lambda: rerun_failed_jobs(repository, run_id, token, opener=opener),
                 attempt_timeout, wait_interval, clock, sleep,
                 f'Requesting attempt {attempt + 1} of run {run_id}')
        attempt = wait_attempt(repository, run_id, token, attempt, settle,
                              wait_interval, clock, sleep, opener)
        # Wait for the lanes this attempt was asked to collect, and never for
        # the whole matrix: a lane that already passed is not repeated.
        capacity.watch([{'name': item['name'], 'host': item['host']} for item in lost],
                       lambda: attempt_jobs(repository, run_id, token, attempt, opener),
                       timeout=max(1, min(wait_timeout, int(deadline - clock()))),
                       interval=wait_interval, clock=clock, sleep=sleep)


def render(result):
    """Describe every attempt and what it lost, for the log and the summary."""
    lines = [f'- Attempts recorded: {len(result["history"])}']
    for item in result['history']:
        names = ', '.join(lost['name'] for lost in item['lost'])
        lines.append(f'- Attempt {item["attempt"]}: never provisioned on macOS: {names}')
    if result['lost']:
        names = ', '.join(lost['name'] for lost in result['lost'])
        lines.append('')
        lines.append(f'Still without a runner after attempt {result["attempt"]}: {names}')
        lines.append(f'Reason: {result["reason"]}. The run keeps its red conclusion.')
    else:
        lines.append('')
        lines.append(f'Every required lane recorded a result at attempt {result["attempt"]}.')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', default=os.environ.get('GITHUB_RUN_ID', ''),
                        help='The acceptance run whose lost runners are requested again')
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--max-attempts', type=int, default=10,
                        help='Attempt number this run may reach (default: 10)')
    parser.add_argument('--wait-timeout', type=int, default=1800,
                        help='Seconds to wait for the retried lanes to record (default: 1800)')
    parser.add_argument('--wait-interval', type=int, default=20)
    parser.add_argument('--attempt-timeout', type=int, default=300,
                        help='Seconds to keep retrying an API call that did not succeed')
    parser.add_argument('--settle-timeout', type=int, default=900,
                        help='Seconds to wait for the run to complete and the attempt to appear')
    parser.add_argument('--budget', type=int, default=DEFAULT_BUDGET,
                        help='Seconds this command may spend in total')
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not args.repository or not str(args.run_id).isdigit() or not token:
        print('::error::GITHUB_REPOSITORY, --run-id and GITHUB_TOKEN are required '
              'to request a lost runner again')
        return 1
    if args.max_attempts < 1:
        print('::error::--max-attempts must be at least one attempt')
        return 1
    try:
        result = retry_lost(args.repository, int(args.run_id), token,
                            args.max_attempts, args.wait_timeout, args.wait_interval,
                            args.budget, args.settle_timeout, args.attempt_timeout)
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as error:
        print(f'::error::Cannot request the lost runners of run {args.run_id}: {error}')
        return 1
    summary = render(result)
    print(summary)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write('## Acceptance runner retries\n\n' + summary + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
