#!/usr/bin/env python3
"""Require a recorded result from every acceptance lane, not a lost runner.

A GitHub-hosted runner that is never provisioned produces a job that never
starts: it records no steps and finishes cancelled before any acceptance
command runs. That is a capacity loss, not a validation result. The acceptance
workflows keep those runs from turning the release gate red, so this verdict
reads the run's recorded steps and requires them to have passed.

Step results are the evidence because `continue-on-error` hides a job result
from `needs` and can hide it from the job's own conclusion, while the recorded
steps keep their real result. In the release gate a loss is tolerated only on a
macOS host, where arm64 provisioning is the documented constraint, and only
while another lane on the same host recorded a real pass, so an outage that
takes a whole host still fails. A single-lane observation configures its one
required job instead of the release inventory, and there no sibling lane exists
to compare against.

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
PASSING_STEP_RESULTS = {'success', 'skipped', 'neutral'}
LOST_JOB_CONCLUSIONS = {'cancelled', 'failure'}
HOST_PATTERN = re.compile(r'\(([^(),]+)(?:,|\))')


def _expander():
    spec = importlib.util.spec_from_file_location('browser_matrix', SCRIPTS / 'browser-matrix.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('Cannot load the reviewed browser matrix expansion')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def required_lanes(manifest_path=MANIFEST):
    """Name every job the required acceptance workflow must record."""
    expander = _expander()
    manifest = expander.load_manifest(Path(manifest_path))
    rows = expander.expand(manifest)
    lanes = [{'lane': 'install', 'host': host,
              'name': DISPLAY_NAMES['install'].format(os=host)}
             for host in manifest['platforms']]
    for lane in ('browser', 'native-browser'):
        lanes.extend({'lane': lane, 'host': row['os'],
                      'name': DISPLAY_NAMES[lane].format(os=row['os'], id=row['id'])}
                     for row in rows['browser' if lane == 'browser' else 'native']['include'])
    lanes.extend({'lane': 'safari', 'host': host,
                  'name': DISPLAY_NAMES['safari'].format(os=host)}
                 for host in manifest['safari'])
    return lanes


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
    """Attach recorded jobs to their lane, allowing the caller's name chain."""
    indexed = {lane['name']: [] for lane in lanes}
    for job in jobs:
        name = job.get('name') or ''
        for lane in lanes:
            if name == lane['name'] or name.endswith(' / ' + lane['name']):
                indexed[lane['name']].append(job)
    return indexed


def evaluate(lanes, jobs, host_coverage=True):
    """Split the recorded jobs into real passes, capacity losses and failures."""
    indexed = index_jobs(lanes, jobs)
    passed, capacity, failures = [], [], []
    for lane in lanes:
        name = lane['name']
        matches = indexed[name]
        if not matches:
            failures.append(f'{name}: no recorded job for this required lane')
            continue
        if len(matches) > 1:
            failures.append(f'{name}: {len(matches)} recorded jobs, so no single result can be attributed')
            continue
        job = matches[0]
        if job.get('status', 'completed') != 'completed':
            failures.append(f'{name}: the job did not complete ({job.get("status")})')
            continue
        steps = job.get('steps') or []
        if not steps:
            if job.get('conclusion') not in LOST_JOB_CONCLUSIONS:
                failures.append(f'{name}: no steps recorded but the job concluded {job.get("conclusion")}')
            elif not str(lane['host']).startswith('macos-'):
                failures.append(f'{name}: never started on {lane["host"]}, which has no known capacity constraint')
            else:
                capacity.append({'name': name, 'host': lane['host'], 'conclusion': job.get('conclusion')})
            continue
        blocked = [step.get('name') or 'unnamed step' for step in steps
                   if step.get('conclusion') not in PASSING_STEP_RESULTS]
        if blocked:
            failures.append(f'{name}: recorded step(s) did not pass: {", ".join(blocked)}')
            continue
        passed.append(name)
    if host_coverage:
        recorded_hosts = {lane['host'] for lane in lanes if lane['name'] in set(passed)}
        for host in sorted({item['host'] for item in capacity}):
            if host not in recorded_hosts:
                failures.append(f'{host}: every recorded lane on this host was lost, so the host is not exercised')
    return {'required': len(lanes), 'passed': passed, 'capacity': capacity, 'failures': failures}


def fetch_jobs(repository, run_id, token, opener=urllib.request.urlopen):
    """Read every recorded job of this run, following pagination."""
    jobs, page = [], 1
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
        jobs.extend(batch)
        if len(batch) < 100:
            return jobs
        page += 1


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
    parser.add_argument('--jobs-from', type=Path,
                        help='Read the recorded jobs from this JSON file instead of the run')
    args = parser.parse_args(argv)
    configured = os.environ.get('REQUIRED_LANES', '')
    try:
        lanes = named_lanes(configured) if configured.strip() else required_lanes(args.manifest)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f'::error::Cannot read the required acceptance inventory: {error}')
        return 1
    if not lanes:
        print('::error::No required lanes were configured')
        return 1
    if args.jobs_from is not None:
        try:
            jobs = json.loads(args.jobs_from.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            print(f'::error::Cannot read the recorded jobs: {error}')
            return 1
    else:
        repository = os.environ.get('GITHUB_REPOSITORY', '')
        run_id = os.environ.get('GITHUB_RUN_ID', '')
        token = os.environ.get('GITHUB_TOKEN', '')
        if not repository or not run_id.isdigit() or not token:
            print('::error::GITHUB_REPOSITORY, GITHUB_RUN_ID and GITHUB_TOKEN are required to read the run')
            return 1
        try:
            jobs = fetch_jobs(repository, int(run_id), token)
        except (urllib.error.URLError, ValueError, OSError) as error:
            print(f'::error::Cannot read the recorded jobs for this run: {error}')
            return 1
    outcome = evaluate(lanes, jobs, host_coverage=not configured.strip())
    for item in outcome['capacity']:
        print(f'::warning::Tolerated capacity loss: {item["name"]} never started on {item["host"]} ({item["conclusion"]})')
    for item in outcome['failures']:
        print(f'::error::{item}')
    summary = render(outcome)
    print(summary)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write('## Acceptance verdict\n\n' + summary + '\n')
    return 1 if outcome['failures'] else 0


if __name__ == '__main__':
    sys.exit(main())
