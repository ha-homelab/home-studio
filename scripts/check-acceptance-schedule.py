#!/usr/bin/env python3
"""Keep the nightly acceptance matrix starting, and start it when it does not.

A scheduled workflow that never starts cannot report a failure: there is no run
to be red, so the complete full tier can be silently absent while every pull
request gate stays green. The scheduler also starts runs late: the recorded
nightly run started 8 hours 47 minutes after its slot. This check therefore
judges the slot, not a bare age: after a 12-hour allowance for that delay, the
newest `schedule` run must belong to the newest slot whose start is already due.

The command has two modes. `--dispatch-missing`, used by the morning heartbeat,
starts the full tier on the default branch when the due slot has no scheduled
run, and fails only when that dispatch is refused. Without it, used by the
afternoon heartbeat, a missing run for the due slot fails the check. Both modes
judge the run's creation time, not its conclusion: a scheduled run that started
and failed is still a recorded attempt, and `acceptance-capacity.py` already
judges that run's result.

A temporary API answer is not evidence that the nightly is missing, so the read
is retried within a bounded budget; only a definite answer, or a budget spent
without one, fails the check. The dispatch itself is never retried: a retry
after an ambiguous answer could start a second full matrix, which no concurrency
group would supersede. A repeated heartbeat must not add that second matrix
either, so the morning pass first reads every acceptance run created since the
slot, whatever event started it, and starts nothing when one of them already
validated the full tier: a previous catch-up or a manual `tier: full` run covers
the slot just as a scheduled one does.

A slot also gets one matrix, not two. A scheduled run can start hours late,
after the morning pass already started the full tier for the same night, and the
heartbeat cannot take that dispatch back. `platform-acceptance.yml` therefore
asks this script first, with `--slot-covered`, and starts no lane of its own when
an older full run for the slot still gives it a result.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import partial

API = 'https://api.github.com'
WORKFLOW = 'platform-acceptance.yml'
# The nightly schedule in that workflow, and the delay allowance this check
# grants it. The observed scheduled run started 8h47m late; the allowance keeps
# a late run from being reported as a missing one.
DEFAULT_SLOT = '03:17'
DEFAULT_GRACE_HOURS = 12
TIERS = ('core', 'full')
TIER = 'full'
# The workflow titles every full run, scheduled or dispatched, with this mark in
# its `run-name`; the runs list exposes no dispatch inputs, so it is the only
# record of the tier a recorded run validated.
FULL_MARK = '(full)'
# The API answers these while it is briefly unavailable or throttling, so the
# same read can succeed and none of them is evidence about the nightly.
REPEATABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


def slot_time(day, slot=DEFAULT_SLOT):
    """The UTC time of one daily slot on the given day."""
    hour, minute = (int(part) for part in slot.split(':'))
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def due_slot(now, slot=DEFAULT_SLOT, grace_hours=DEFAULT_GRACE_HOURS):
    """The newest nightly slot whose delayed start would already be recorded."""
    due = slot_time(now, slot)
    if due + timedelta(hours=grace_hours) > now:
        due -= timedelta(days=1)
    return due


def current_slot(now, slot=DEFAULT_SLOT):
    """The newest nightly slot that has already started."""
    start = slot_time(now, slot)
    return start if start <= now else start - timedelta(days=1)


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


def check(runs, now, slot=DEFAULT_SLOT, grace_hours=DEFAULT_GRACE_HOURS):
    """Report whether the newest due slot has a scheduled run, and say why."""
    due = due_slot(now, slot, grace_hours)
    latest = newest(runs)
    if latest is None:
        return False, (f'::error::No scheduled run of platform-acceptance.yml has been '
                       f'recorded since the {due.isoformat()} slot, so the nightly full '
                       'tier is not starting')
    created = created_time(latest)
    age = (now - created).total_seconds() / 3600
    if created < due:
        return False, (f'::error::The {due.isoformat()} slot has no scheduled acceptance '
                       f'run: the newest one started {age:.1f} hours ago '
                       f'({latest.get("html_url")}). This check allows the scheduler to '
                       f'start a slot {grace_hours} hours late, and it has not')
    return True, (f'Scheduled acceptance run {latest.get("id")} started {age:.1f} hours '
                  f'ago for the {due.isoformat()} slot: {latest.get("html_url")}')


def repeatable(error):
    """Report whether another read of the same runs can succeed."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in REPEATABLE_HTTP_STATUS
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError))


def get(url, token, opener=urllib.request.urlopen):
    """Read one runs list, and return the runs it records."""
    message = urllib.request.Request(
        url, headers={'Accept': 'application/vnd.github+json',
                      'Authorization': 'Bearer ' + token,
                      'X-GitHub-Api-Version': '2022-11-28'})
    with opener(message, timeout=30) as response:
        return json.load(response).get('workflow_runs') or []


def scheduled_runs(repository, token, opener=urllib.request.urlopen):
    """Read the runs this workflow recorded for the `schedule` event."""
    return get(f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs'
               '?event=schedule&per_page=20', token, opener)


def titles(run):
    """Every name the API reports for one run, joined for one title test."""
    return ' '.join(str(run.get(key) or '') for key in ('name', 'display_title'))


def full_runs(runs, since):
    """Full-tier runs created at or after one instant, whatever started them.

    The tier is read from the run's title because the list exposes no dispatch
    inputs: every full run carries `FULL_MARK`, and a core gate run never does,
    so a pull request run cannot stand in for the nightly inventory. A run
    without a creation time cannot be placed in the slot, and its error fails
    the check instead of letting a second matrix start.
    """
    return [run for run in runs
            if FULL_MARK in titles(run) and created_time(run) >= since]


def claims_slot(run, slot_start):
    """Report whether one run already covers the full tier for a slot.

    A full run created inside the slot covers it while it still has a result to
give: a queued, waiting or running matrix will report one, and a successful
matrix already did. A failed, cancelled, timed-out or unstarted one leaves the
slot without that result, so a later run may still replace it.
    """
    if FULL_MARK not in titles(run) or created_time(run) < slot_start:
        return False
    return run.get('status') != 'completed' or run.get('conclusion') == 'success'


def covering_runs(runs, slot_start, run_id):
    """The runs that already claim the slot this run would fill.

    Only a run created before this one can claim it: of two runs racing for one
    slot, the older one runs and the newer one stands down, so neither read order
    can leave the slot without a matrix or give it two.
    """
    return [run for run in runs
            if int(run.get('id') or 0) < run_id and claims_slot(run, slot_start)]


def runs_since(repository, token, since, opener=urllib.request.urlopen):
    """Read every run created since one instant, whatever event started it.

    The `event` filter hides runs started with the workflow token, so a previous
    catch-up is selected by creation time and title instead. The creation filter
    keeps the read inside the slot even when a busy day has filled the page with
    pull request runs.
    """
    created = urllib.parse.quote(since.isoformat().replace('+00:00', 'Z'), safe='')
    return get(f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs'
               f'?created=%3E%3D{created}&per_page=100', token, opener)


def read_runs(repository, token, opener=urllib.request.urlopen, timeout=120, interval=10,
              clock=time.monotonic, sleep=time.sleep, fetch=scheduled_runs):
    """Read the runs the caller selects, retrying only an answer another attempt
    can fix."""
    deadline = clock() + timeout
    while True:
        try:
            return fetch(repository, token, opener=opener)
        except (urllib.error.URLError, OSError) as error:
            if not repeatable(error) or clock() >= deadline:
                raise
            print(f'::warning::Reading the scheduled acceptance runs failed ({error}); retrying')
            sleep(interval)


def dispatch(repository, token, commit, ref='main', tier=TIER,
             opener=urllib.request.urlopen):
    """Start the full tier for one commit, and never retry that call.

    A failed dispatch may still have started the run, and a repeated call would
    start a second matrix under its own commit-keyed concurrency group, where
    nothing supersedes the first. The caller reports an ambiguous answer as a
    failure instead of risking a duplicate full tier.
    """
    payload = {'ref': ref, 'inputs': {'commit': commit, 'tier': tier}}
    message = urllib.request.Request(
        f'{API}/repos/{repository}/actions/workflows/{WORKFLOW}/dispatches',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Accept': 'application/vnd.github+json',
                 'Authorization': 'Bearer ' + token,
                 'X-GitHub-Api-Version': '2022-11-28'})
    with opener(message, timeout=30) as response:
        response.read()


def emit(path, name, value):
    """Record one step output, and the same answer in the job log."""
    print(f'{name}={value}')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(f'{name}={value}\n')
    return 0


def report_start(args, token, slot_start):
    """Say whether this run may expand its matrix, and record that answer.

    The run that fills a slot starts the matrix only while no older full run
already gives the slot its result. The answer is written as `start`, so a run
that cannot read the slot fails instead of leaving the lanes to start on an
answer it does not have.
    """
    if args.tier != TIER:
        print(f'The {args.tier} tier fills no nightly slot, so this run starts its own '
              'matrix')
        return emit(args.output, 'start', 'true')
    if not args.run_id:
        print('::error::--run-id is required to tell this run from the runs it reads')
        return 1
    try:
        runs = read_runs(args.repository, token,
                         fetch=partial(runs_since, since=slot_start))
        covering = covering_runs(runs, slot_start, args.run_id)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot read the acceptance runs started for the '
              f'{slot_start.isoformat()} slot: {error}')
        return 1
    if covering:
        started = max(covering, key=created_time)
        print(f'::notice::The {slot_start.isoformat()} slot already has a full acceptance '
              f'run ({started.get("html_url")}), so this run starts no matrix')
        return emit(args.output, 'start', 'false')
    print(f'The {slot_start.isoformat()} slot has no full acceptance run yet')
    return emit(args.output, 'start', 'true')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--slot', default=DEFAULT_SLOT,
                        help='UTC time of the nightly acceptance slot')
    parser.add_argument('--grace-hours', type=int, default=DEFAULT_GRACE_HOURS,
                        help='Hours the scheduler may start a slot late')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dispatch-missing', action='store_true',
                       help='Start the full tier for --commit when the due slot has no run')
    modes.add_argument('--slot-covered', action='store_true',
                       help='Start no matrix when the slot this run fills already has '
                            'a full run, and report that as `start`')
    parser.add_argument('--tier', choices=TIERS, default=TIER,
                        help='Tier this run validates (only the full tier fills a slot)')
    parser.add_argument('--run-id', type=int, default=int(os.environ.get('GITHUB_RUN_ID') or 0),
                        help='The run asking, so a run never counts itself')
    parser.add_argument('--output', default=os.environ.get('GITHUB_OUTPUT', ''),
                        help='File that receives the reported `start` value')
    parser.add_argument('--commit', default=os.environ.get('GITHUB_SHA', ''),
                        help='Commit the catch-up run must test (defaults to GITHUB_SHA)')
    parser.add_argument('--ref', default='main',
                        help='Existing branch the catch-up workflow is dispatched from')
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not args.repository or not token:
        print('::error::GITHUB_REPOSITORY and GITHUB_TOKEN are required to check the '
              'scheduled acceptance runs')
        return 1
    if args.dispatch_missing and not args.commit:
        print('::error::A commit is required to start the missed acceptance run')
        return 1
    now = datetime.now(timezone.utc)
    try:
        due = due_slot(now, args.slot, args.grace_hours)
        slot_start = current_slot(now, args.slot)
    except ValueError as error:
        print(f'::error::Cannot evaluate the scheduled acceptance runs: {error}')
        return 1
    if args.slot_covered:
        return report_start(args, token, slot_start)
    try:
        runs = read_runs(args.repository, token)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot read the scheduled acceptance runs: {error}')
        return 1
    try:
        recent, message = check(runs, now, args.slot, args.grace_hours)
    except ValueError as error:
        print(f'::error::Cannot evaluate the scheduled acceptance runs: {error}')
        return 1
    if recent:
        print(message)
        return 0
    if not args.dispatch_missing:
        print(message)
        return 1
    print(message.replace('::error::', '::warning::', 1))
    # A previous catch-up, a repeated heartbeat or a manual full run leaves a
    # full-tier run for this slot; starting another matrix would only duplicate
    # every lane. The read cannot ask for one event: the API hides runs started
    # with the workflow token there, which is exactly how a catch-up starts.
    try:
        attempts = read_runs(args.repository, token,
                             fetch=partial(runs_since, since=due))
        already = full_runs(attempts, due)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot read the acceptance runs started for the '
              f'{due.isoformat()} slot: {error}')
        return 1
    if already:
        started = max(already, key=created_time)
        print(f'::notice::The {due.isoformat()} slot already has a full acceptance run '
              f'({started.get("html_url")}), so another matrix is not started')
        return 0
    try:
        dispatch(args.repository, token, args.commit, args.ref)
    except (urllib.error.URLError, ValueError, OSError) as error:
        print(f'::error::Cannot start the missed acceptance run for {args.commit}: {error}')
        return 1
    print(f'::warning::Started the full acceptance tier for {args.commit} on {args.ref}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
