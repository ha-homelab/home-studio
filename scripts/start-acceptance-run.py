#!/usr/bin/env python3
"""Start the cross-platform acceptance matrix as its own run for one commit.

The matrix cannot live inside the required gate. A job whose hosted runner is
never provisioned is cancelled rather than failed, `continue-on-error` does not
neutralize a cancellation, and the cancellation reaches the caller as a
non-success result, so the gate would stay red while every lane it could have
validated was fine. The gate starts the matrix as a separate run for the exact
commit instead and hands its id to `acceptance-capacity.py`, which waits for the
run's recorded lane results and judges them. This script only starts that run and
finds it, so the wait belongs to the verdict that can also end it early.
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
# The tier is part of the title so the gate cannot attribute a manual full run
# to its core dispatch, or the other way around.
TITLE = 'Cross-platform acceptance{scope} for {commit}'
TIERS = ('core', 'full')


def run_title(commit, tier='core'):
    """Name the dispatched run with the tier it validates."""
    return TITLE.format(scope='' if tier == 'core' else ' (full)', commit=commit)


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


def dispatch(repository, reference, commit, token, pr='', tier='core', opener=urllib.request.urlopen):
    """Ask GitHub to run the acceptance workflow against this commit."""
    inputs = {'commit': commit, 'tier': tier}
    if pr:
        inputs['pr'] = str(pr)
    request(f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/dispatches', token,
            {'ref': reference, 'inputs': inputs}, opener)


def recorded_runs(repository, token, opener=urllib.request.urlopen):
    """List this workflow's runs, newest first.

    The `event` filter hides runs started with the workflow token, so the caller
    selects them by dispatch time instead.
    """
    url = f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs?per_page=50'
    return request(url, token, None, opener).get('workflow_runs') or []


def find_run(repository, commit, token, since, timeout, interval=20,
             clock=time.monotonic, sleep=time.sleep, opener=urllib.request.urlopen, tier='core'):
    """Wait for the run this dispatch started, then hand it to the verdict."""
    title = run_title(commit, tier)
    deadline = clock() + timeout
    while True:
        started = [run for run in recorded_runs(repository, token, opener)
                   if title in (run.get('name'), run.get('display_title'))
                   and (run.get('created_at') or '') >= since]
        if started:
            return max(started, key=lambda item: item['created_at'])
        if clock() >= deadline:
            raise TimeoutError(f'the acceptance run for {commit} never appeared within {timeout}s')
        sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--commit', default=os.environ.get('GITHUB_SHA', ''),
                        help='Commit the matrix must test (defaults to GITHUB_SHA)')
    parser.add_argument('--ref', default=os.environ.get('DISPATCH_REF', ''),
                        help='Existing branch or tag the workflow file is dispatched from')
    parser.add_argument('--timeout', type=int, default=600,
                        help='Seconds to wait for the dispatched run to appear')
    parser.add_argument('--pr', default=os.environ.get('ACCEPTANCE_PR', ''),
                        help='Pull request the matrix belongs to, when it validates one')
    parser.add_argument('--interval', type=int, default=20)
    parser.add_argument('--tier', choices=TIERS, default='core',
                        help='Reviewed coverage tier the dispatched run must validate')
    parser.add_argument('--output', default=os.environ.get('GITHUB_OUTPUT', ''))
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not args.repository or not args.commit or not args.ref or not token:
        print('::error::GITHUB_REPOSITORY, --commit, --ref and GITHUB_TOKEN are required '
              'to start the acceptance run')
        return 1
    since = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat().replace('+00:00', 'Z')
    try:
        dispatch(args.repository, args.ref, args.commit, token, args.pr, args.tier)
        run = find_run(args.repository, args.commit, token, since, args.timeout,
                       args.interval, tier=args.tier)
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
