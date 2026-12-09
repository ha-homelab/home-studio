#!/usr/bin/env python3
"""Ask GitHub once for a runner that a lost acceptance lane never received.

A GitHub-hosted macOS arm64 runner is sometimes never provisioned. The lane is
then cancelled before its first step, records no step at all, and the whole run
keeps that cancellation as its conclusion, even while every lane that did start
passed and the run's own `Acceptance verdict` job passed. The recorded case is
run 48159380271: `Browser (macos-15, chromium-...)` was cancelled sixteen
minutes after it was queued, with no runner name and no steps.

A cancellation is not a validation result, so this command asks for the same
workflow run again through `rerun-failed-jobs`. That request repeats the failed
and cancelled jobs of the run, so it asks GitHub for the same runner again, with
the same lane name, the same browser pins and the same assertions.

Each dispatch makes exactly one attempt. The verdict of the attempt this request
starts dispatches the next driver if a lane is still lost, so one job never waits
for the whole chain, and drivers of the same run do not queue behind a job that
is already waiting. The run's own attempt number caps the chain: no request is
made once `--max-attempts` is reached.

Only a lost macOS lane is worth another attempt, so the command stays silent
when every lane recorded a result. Spending the attempts is a warning, not an
error: the run keeps its red conclusion, which is the truth after the last
attempt. A refused rerun, or a run the API cannot describe, fails the command,
because another attempt cannot fix that.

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
# The attempts one run may reach, counted from the run's own attempt number.
DEFAULT_MAX_ATTEMPTS = 10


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


def request_next_attempt(repository, run_id, token, max_attempts=DEFAULT_MAX_ATTEMPTS,
                         settle_timeout=900, wait_interval=20, attempt_timeout=300,
                         lanes=None, clock=time.monotonic, sleep=time.sleep,
                         opener=urllib.request.urlopen):
    """Make one attempt: request this run again while macOS lanes are lost.

    The result is final for this dispatch. Nothing here waits for the retried
    lanes or for a second loss: the verdict of the attempt this request starts
    dispatches the driver that makes the next attempt, so the attempt cap is the
    run's own `run_attempt` rather than one job's clock.
    """
    lanes = capacity.required_lanes() if lanes is None else lanes
    run = retrying(lambda: read_run(repository, run_id, token, opener=opener),
                   attempt_timeout, wait_interval, clock, sleep,
                   f'Reading run {run_id}')
    attempt = run['run_attempt']
    jobs = capacity.fetch_jobs(repository, run_id, token, opener=opener)
    lost = lost_lanes(lanes, jobs)
    result = {'run_id': run_id, 'attempt': attempt, 'lost': lost, 'requested': None,
              'reason': ''}
    if not lost:
        result['reason'] = 'every lane recorded a result'
        return result
    if attempt >= max_attempts:
        result['reason'] = (f'the {max_attempts} documented attempts did not obtain '
                            'the runner')
        return result
    wait_completed(repository, run_id, token, settle_timeout, wait_interval,
                   clock, sleep, opener)
    retrying(lambda: rerun_failed_jobs(repository, run_id, token, opener=opener),
             attempt_timeout, wait_interval, clock, sleep,
             f'Requesting attempt {attempt + 1} of run {run_id}')
    result['requested'] = wait_attempt(repository, run_id, token, attempt,
                                      settle_timeout, wait_interval, clock, sleep, opener)
    return result


def render(result):
    """Describe the attempt this dispatch inspected and the request it made."""
    lines = [f'- Attempt inspected: {result["attempt"]}']
    if result['lost']:
        names = ', '.join(lost['name'] for lost in result['lost'])
        lines.append(f'- Never provisioned on macOS: {names}')
    if result['requested'] is not None:
        lines.append(f'- Requested attempt {result["requested"]}; its verdict decides '
                     'whether another attempt is needed.')
    elif result['lost']:
        lines.append('')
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
    parser.add_argument('--max-attempts', type=int, default=DEFAULT_MAX_ATTEMPTS,
                        help='Attempt number this run may reach (default: 10)')
    parser.add_argument('--wait-interval', type=int, default=20)
    parser.add_argument('--attempt-timeout', type=int, default=300,
                        help='Seconds to keep retrying an API call that did not succeed')
    parser.add_argument('--settle-timeout', type=int, default=900,
                        help='Seconds to wait for the run to complete and the attempt to appear')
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
        result = request_next_attempt(args.repository, int(args.run_id), token,
                                     args.max_attempts, args.settle_timeout,
                                     args.wait_interval, args.attempt_timeout)
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as error:
        print(f'::error::Cannot request the lost runners of run {args.run_id}: {error}')
        return 1
    for item in result['lost']:
        print(f'::warning::Attempt {result["attempt"]}: {item["name"]} never started on '
              f'{item["host"]} ({item["conclusion"]})')
    summary = render(result)
    print(summary)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write('## Acceptance runner retries\n\n' + summary + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
