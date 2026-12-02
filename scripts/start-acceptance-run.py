#!/usr/bin/env python3
"""Start the cross-platform acceptance matrix as its own run for one commit.

The matrix cannot live inside the required gate. A job whose hosted runner is
never provisioned is cancelled rather than failed, `continue-on-error` does not
neutralize a cancellation, and the cancellation reaches the caller as a
non-success result, so the gate would stay red while every lane it could have
validated was fine. The gate starts the matrix as a separate run for the exact
commit instead, waits for that run, and then reports it through
`acceptance-capacity.py`, which reads the run's recorded steps.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = 'https://api.github.com'
WORKFLOW = 'platform-acceptance.yml'
TITLE = 'Cross-platform acceptance for {commit}'


def request(url, token, payload=None, opener=urllib.request.urlopen):
    """Call the API and decode its JSON body, if any."""
    body = None if payload is None else json.dumps(payload).encode('utf-8')
    message = urllib.request.Request(
        url, data=body,
        headers={'Accept': 'application/vnd.github+json',
                 'Authorization': 'Bearer ' + token,
                 'X-GitHub-Api-Version': '2022-11-28'})
    with opener(message, timeout=30) as response:
        content = response.read()
    return json.loads(content) if content else {}


def dispatch(repository, reference, commit, token, opener=urllib.request.urlopen):
    """Ask GitHub to run the acceptance workflow against this commit."""
    request(f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/dispatches', token,
            {'ref': reference, 'inputs': {'commit': commit}}, opener)


def recorded_runs(repository, token, opener=urllib.request.urlopen):
    """List this workflow's runs, newest first.

    The `event` filter hides runs started with the workflow token, so the caller
    selects them by dispatch time instead.
    """
    url = f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs?per_page=50'
    return request(url, token, None, opener).get('workflow_runs') or []


def run_detail(repository, run_id, token, opener=urllib.request.urlopen):
    """Read one run directly; the list endpoint can keep reporting it as queued."""
    return request(f'{API}/repos/{repository}/actions/runs/{run_id}', token, None, opener)


def await_run(repository, commit, token, since, timeout, interval=20, discover=300,
              clock=time.monotonic, sleep=time.sleep, opener=urllib.request.urlopen):
    """Wait for the run this dispatch started, and for it to complete."""
    title = TITLE.format(commit=commit)
    deadline, discover_by, found = clock() + timeout, clock() + discover, None
    while True:
        if found is None:
            started = [run for run in recorded_runs(repository, token, opener)
                       if title in (run.get('name'), run.get('display_title'))
                       and (run.get('created_at') or '') >= since]
            if started:
                found = max(started, key=lambda item: item['created_at'])['id']
            elif clock() >= discover_by:
                raise TimeoutError(f'the acceptance run for {commit} never appeared')
        if found is not None:
            run = run_detail(repository, found, token, opener)
            if run.get('status') == 'completed':
                return run
        if clock() >= deadline:
            raise TimeoutError(f'acceptance run {found} for {commit} did not complete within {timeout}s')
        sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--commit', default=os.environ.get('GITHUB_SHA', ''),
                        help='Commit the matrix must test (defaults to GITHUB_SHA)')
    parser.add_argument('--ref', default=os.environ.get('DISPATCH_REF', ''),
                        help='Existing branch or tag the workflow file is dispatched from')
    parser.add_argument('--timeout', type=int, default=6000,
                        help='Seconds to wait for the dispatched run')
    parser.add_argument('--discover', type=int, default=600,
                        help='Seconds to wait for the dispatched run to appear')
    parser.add_argument('--interval', type=int, default=20)
    parser.add_argument('--output', default=os.environ.get('GITHUB_OUTPUT', ''))
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not args.repository or not args.commit or not args.ref or not token:
        print('::error::GITHUB_REPOSITORY, --commit, --ref and GITHUB_TOKEN are required '
              'to start the acceptance run')
        return 1
    since = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat().replace('+00:00', 'Z')
    try:
        dispatch(args.repository, args.ref, args.commit, token)
        run = await_run(args.repository, args.commit, token, since, args.timeout,
                        args.interval, discover=args.discover)
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as error:
        print(f'::error::Cannot start or read the acceptance run for {args.commit}: {error}')
        return 1
    if (run.get('created_at') or '') < since:
        print(f'::error::Acceptance run {run.get("id")} for {args.commit} is older than this '
              'dispatch, so it cannot be its result')
        return 1
    print(f'Acceptance run {run.get("id")} for {args.commit}: {run.get("html_url")}')
    if args.output:
        with open(args.output, 'a', encoding='utf-8') as handle:
            handle.write(f'run-id={run.get("id")}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
