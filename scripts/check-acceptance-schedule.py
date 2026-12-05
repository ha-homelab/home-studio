#!/usr/bin/env python3
"""Fail when the nightly acceptance matrix has not started for two days.

A scheduled workflow that never starts cannot report a failure: there is no run
to be red, so the complete full tier can be silently absent while every pull
request gate stays green. This heartbeat reads the runs `platform-acceptance.yml`
recorded with the `schedule` event and fails when the newest one is older than
two days, or when none has ever been recorded. It judges the run's creation time,
not its conclusion: a scheduled run that started and failed is still a recorded
attempt, and `acceptance-capacity.py` already judges that run's result.

A temporary API answer is not evidence that the nightly is missing, so the read
is retried within a bounded budget; only a definite answer, or a budget spent
without one, fails the check.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = 'https://api.github.com'
WORKFLOW = 'platform-acceptance.yml'
DEFAULT_MAX_AGE_HOURS = 48
# The API answers these while it is briefly unavailable or throttling, so the
# same read can succeed and none of them is evidence about the nightly.
REPEATABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


def created_time(run):
    """Read one run's API creation time."""
    value = run.get('created_at')
    if not isinstance(value, str):
        raise ValueError(f'run {run.get("id")} has no creation time')
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def newest(runs):
    """The most recently created scheduled run, ignoring every other event."""
    scheduled = [run for run in runs if run.get('event') == 'schedule']
    return max(scheduled, key=created_time) if scheduled else None


def check(runs, now, max_age_hours=DEFAULT_MAX_AGE_HOURS):
    """Report whether a scheduled run is recent enough, and say why."""
    latest = newest(runs)
    if latest is None:
        return False, ('::error::No scheduled run of platform-acceptance.yml has ever been '
                       'recorded, so the nightly full tier is not starting')
    age = (now - created_time(latest)).total_seconds() / 3600
    if age > max_age_hours:
        return False, (f'::error::The last scheduled acceptance run started {age:.1f} hours '
                       f'ago ({latest.get("html_url")}), beyond the {max_age_hours}-hour '
                       'budget, so the nightly full tier is not starting')
    return True, (f'Scheduled acceptance run {latest.get("id")} started {age:.1f} hours '
                  f'ago: {latest.get("html_url")}')


def repeatable(error):
    """Report whether another read of the same runs can succeed."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in REPEATABLE_HTTP_STATUS
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError))


def scheduled_runs(repository, token, opener=urllib.request.urlopen):
    """Read the runs this workflow recorded for the `schedule` event."""
    url = (f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs'
           '?event=schedule&per_page=20')
    message = urllib.request.Request(
        url, headers={'Accept': 'application/vnd.github+json',
                      'Authorization': 'Bearer ' + token,
                      'X-GitHub-Api-Version': '2022-11-28'})
    with opener(message, timeout=30) as response:
        payload = json.load(response)
    return payload.get('workflow_runs') or []


def read_runs(repository, token, opener=urllib.request.urlopen, timeout=120, interval=10,
              clock=time.monotonic, sleep=time.sleep):
    """Read the scheduled runs, retrying only an answer another attempt can fix."""
    deadline = clock() + timeout
    while True:
        try:
            return scheduled_runs(repository, token, opener)
        except (urllib.error.URLError, OSError) as error:
            if not repeatable(error) or clock() >= deadline:
                raise
            print(f'::warning::Reading the scheduled acceptance runs failed ({error}); retrying')
            sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--max-age-hours', type=int, default=DEFAULT_MAX_AGE_HOURS,
                        help='Hours a scheduled run may be absent before this check fails')
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not args.repository or not token:
        print('::error::GITHUB_REPOSITORY and GITHUB_TOKEN are required to check the '
              'scheduled acceptance runs')
        return 1
    try:
        runs = read_runs(args.repository, token)
        recent, message = check(runs, datetime.now(timezone.utc), args.max_age_hours)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot read the scheduled acceptance runs: {error}')
        return 1
    print(message)
    return 0 if recent else 1


if __name__ == '__main__':
    sys.exit(main())
