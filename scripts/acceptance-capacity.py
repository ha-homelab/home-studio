#!/usr/bin/env python3
"""Require a recorded result from every acceptance lane, not a lost runner.

A GitHub-hosted runner that is never provisioned produces a job that never
starts: it records no steps and finishes cancelled before any acceptance
command runs. That is a capacity loss, not a validation result. The acceptance
workflow keeps those runs from turning the release gate red, so this verdict
reads the run's recorded jobs and requires a real result from every lane.

Only a job with no recorded steps on a macOS host may be tolerated, because
macOS arm64 provisioning is the documented capacity constraint. A bounded
number of such losses is accepted and reported; a started job that failed, a
loss anywhere else, a missing or ambiguous job, and an exhausted budget all
fail the verdict. The check fails closed when the run's jobs cannot be read.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
MANIFEST = SCRIPTS / 'browser-matrix.json'
DEFAULT_CAPACITY_BUDGET = 8
API_VERSION = '2022-11-28'
DISPLAY_NAMES = {
    'install': 'Package and install ({os})',
    'browser': 'Browser ({os}, {id})',
    'native-browser': 'Native browser ({os}, {id})',
    'safari': 'Safari ({os}, installed stable)',
}
PASSING_STEP_RESULTS = {'success', 'skipped', 'neutral'}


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


def index_jobs(lanes, jobs):
    """Attach recorded jobs to their lane, allowing the caller's name chain."""
    indexed = {lane['name']: [] for lane in lanes}
    for job in jobs:
        name = job.get('name') or ''
        for lane in lanes:
            if name == lane['name'] or name.endswith(' / ' + lane['name']):
                indexed[lane['name']].append(job)
    return indexed


def evaluate(lanes, jobs, budget=DEFAULT_CAPACITY_BUDGET):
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
        steps = job.get('steps') or []
        conclusion = job.get('conclusion')
        if not steps:
            if conclusion not in ('cancelled', 'failure'):
                failures.append(f'{name}: no steps recorded but the job concluded {conclusion}')
            elif not str(lane['host']).startswith('macos-'):
                failures.append(f'{name}: never started on {lane["host"]}, which has no known capacity constraint')
            else:
                capacity.append(f'{name}: never started on {lane["host"]} ({conclusion})')
            continue
        if job.get('status', 'completed') != 'completed':
            failures.append(f'{name}: the job did not complete ({job.get("status")})')
            continue
        if conclusion != 'success':
            blocking = [step.get('name') or 'unnamed step' for step in steps
                        if step.get('conclusion') not in PASSING_STEP_RESULTS]
            failures.append(f'{name}: {conclusion}; blocking step(s): {", ".join(blocking) or "unknown"}')
            continue
        passed.append(name)
    if len(capacity) > budget:
        failures.append(f'{len(capacity)} never-started lanes exceed the capacity budget of {budget}')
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


def render(outcome, budget):
    lines = [
        f'- Required lanes: {outcome["required"]}',
        f'- Recorded passes: {len(outcome["passed"])}',
        f'- Tolerated capacity losses: {len(outcome["capacity"])} of {budget}',
    ]
    if outcome['capacity']:
        lines.append('')
        lines.append('The gate tolerates these because the runner was never provisioned; re-run the workflow to collect them.')
        lines.extend(f'  - {item}' for item in outcome['capacity'])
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
    parser.add_argument('--budget', type=int, default=None,
                        help=f'Never-started macOS lanes tolerated per run (default {DEFAULT_CAPACITY_BUDGET})')
    args = parser.parse_args(argv)
    budget = args.budget if args.budget is not None else int(
        os.environ.get('CAPACITY_BUDGET', DEFAULT_CAPACITY_BUDGET))
    try:
        lanes = required_lanes(args.manifest)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f'::error::Cannot read the required acceptance inventory: {error}')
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
    outcome = evaluate(lanes, jobs, budget)
    for item in outcome['capacity']:
        print(f'::warning::Tolerated capacity loss: {item}')
    for item in outcome['failures']:
        print(f'::error::{item}')
    summary = render(outcome, budget)
    print(summary)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write('## Acceptance verdict\n\n' + summary + '\n')
    return 1 if outcome['failures'] else 0


if __name__ == '__main__':
    sys.exit(main())
