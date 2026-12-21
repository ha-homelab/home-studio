"""Keep complete native browser coverage mandatory in PR and release validation."""

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]
# Pins are read from the workflows instead of being copied here: Renovate moves
# every reference in one branch, and a literal digest in a test would then fail
# on each update while proving nothing about the pin itself.
ACTION_REFERENCE = re.compile(r'\A(?P<action>actions/[a-z0-9-]+)@(?P<digest>[0-9a-f]{40})\Z')
WORKFLOWS = ROOT / '.github/workflows'
PLATFORMS = {'ubuntu-24.04', 'windows-2022', 'macos-15'}
PREPARED_OR_OTHER_OS = "${{ !cancelled() && (matrix.os != 'macos-15-intel' || steps.prepare_intel.outcome == 'success') }}"
LANES = ('install', 'browser', 'native-browser', 'safari')
VERDICT = 'acceptance'
VERDICT_SCRIPT = 'scripts/acceptance-capacity.py'
# The job that decides whether a full-tier run expands its own matrix. A slot
# gets one matrix: the run that arrives after another full run already started
# for that night must expand no lane.
GUARD = 'slot'
GUARD_IF = "${{ !cancelled() && needs.slot.outputs.start == 'true' }}"


def acceptance_slot(document):
    """The wall-clock slot the nightly cron schedules, written as HH:MM.

    The slot is derived from the cron instead of being copied into this suite:
    moving the schedule moves the slot, and a guard left on the old time then
    fails here rather than judging a slot that no run fills.
    """
    crons = [entry['cron'] for entry in document['on']['schedule']]
    assert len(crons) == 1, crons
    minute, hour, day, month, weekday = crons[0].split()
    assert (day, month, weekday) == ('*', '*', '*'), crons[0]
    return f'{int(hour):02d}:{int(minute):02d}'


def guard_command(document):
    """The one command the slot job may run, for the slot its cron schedules."""
    return ('python3 scripts/check-acceptance-schedule.py --slot-covered '
            f'--slot {acceptance_slot(document)} --tier "$ACCEPTANCE_TIER" '
            '--run-id "$GITHUB_RUN_ID" --output "$GITHUB_OUTPUT"')


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def inventory():
    spec = importlib.util.spec_from_file_location('browser_matrix', ROOT / 'scripts/browser-matrix.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.expand(module.load_manifest())


def source_files():
    """Every file whose `uses:` lines define the repository's action pins."""
    return [*sorted((ROOT / '.github/workflows').glob('*.y*ml')),
            *sorted((ROOT / '.github/actions').glob('*/action.yml'))]


def action_references(node):
    """Yield every `uses:` value of one parsed workflow or composite action."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'uses' and isinstance(value, str):
                yield value
            else:
                yield from action_references(value)
    elif isinstance(node, list):
        for value in node:
            yield from action_references(value)


def repository_digests():
    """Map each pinned action or reusable workflow to the digests it is used with."""
    found = {}
    for path in source_files():
        document = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        for reference in action_references(document):
            if reference.startswith('./'):
                continue
            action, _, digest = reference.rpartition('@')
            found.setdefault(action, set()).add(digest)
    return found


def pins_for(action):
    """The single immutable digest the repository uses for one action."""
    digests = repository_digests().get(action, set())
    assert len(digests) == 1, f'{action} must use one immutable digest repository-wide: {sorted(digests)}'
    digest, = digests
    return ACTION_REFERENCE.fullmatch(f'{action}@{digest}')


def assert_immutable_action(test, step, action):
    """Assert one step pins that action to a full commit SHA, not a moving tag."""
    reference = ACTION_REFERENCE.fullmatch(step.get('uses', ''))
    test.assertIsNotNone(reference, step.get('uses'))
    test.assertEqual(reference['action'], action)
    expected = pins_for(action)
    test.assertEqual(reference['digest'], expected['digest'])


# A digest written into this suite would have to be edited on every update, so
# the suite refuses one even if a later change reintroduces the pattern.
LITERAL_ACTION_PIN = re.compile(r'actions/[a-z0-9-]+@[0-9a-f]{40}')
TEST_DIRECTORY = Path(__file__).resolve().parent


def assert_observation_verdict(document):
    """Assert the weekly observation keeps a blocking verdict for its one lane."""
    safari = document['jobs']['safari']
    assert document['permissions'] == {'contents': 'read'}, document['permissions']
    # A real Safari failure must show in the job itself; the verdict adds the
    # lost-runner result that no job conclusion can carry.
    assert 'continue-on-error' not in safari, safari.get('continue-on-error')
    assert 'if' not in safari, safari.get('if')
    verdict = document['jobs'].get('verdict') or {}
    assert verdict.get('needs') in ('safari', ['safari']), verdict.get('needs')
    assert verdict.get('if') == '${{ !cancelled() }}', verdict.get('if')
    assert verdict.get('permissions') == {'contents': 'read', 'actions': 'read'}, verdict.get('permissions')
    assert int(verdict.get('timeout-minutes', 0)) == 10, verdict.get('timeout-minutes')
    step = (verdict.get('steps') or [{}])[-1]
    assert step.get('run') == VERDICT_SCRIPT.replace('scripts/', 'python3 scripts/'), step.get('run')
    assert step.get('env') == {
        'GITHUB_TOKEN': '${{ github.token }}',
        'REQUIRED_LANES': "Safari (${{ inputs.runner || 'macos-15' }}, installed stable observation)",
    }, step.get('env')


def assert_slot_guard(acceptance):
    """A slot gets one full matrix: the later run expands no lane of its own."""
    jobs = acceptance['jobs']
    guard = jobs.get(GUARD) or {}
    assert guard.get('runs-on') == 'ubuntu-24.04', guard.get('runs-on')
    assert int(guard.get('timeout-minutes', 0)) == 5, guard.get('timeout-minutes')
    assert guard.get('permissions') == {'contents': 'read', 'actions': 'read'}, guard.get('permissions')
    for key in ('if', 'continue-on-error', 'needs'):
        assert key not in guard, (key, guard)
    assert guard.get('outputs') == {'start': '${{ steps.slot.outputs.start }}'}, guard.get('outputs')
    steps = guard.get('steps') or []
    assert len(steps) == 2, steps
    checkout, check = steps
    assert checkout.get('uses', '').startswith('actions/checkout@'), checkout.get('uses')
    assert checkout.get('with') == {'ref': '${{ inputs.commit || github.sha }}',
                                    'persist-credentials': 'false'}, checkout.get('with')
    assert check.get('id') == 'slot', check.get('id')
    assert check.get('env') == {'GITHUB_TOKEN': '${{ github.token }}'}, check.get('env')
    assert check.get('run') == guard_command(acceptance), check.get('run')
    for key in ('if', 'continue-on-error'):
        assert key not in check, (key, check)
    required = {
        'matrix': GUARD,
        'install': GUARD,
        'safari': GUARD,
        'browser': [GUARD, 'matrix'],
        'native-browser': [GUARD, 'matrix'],
        VERDICT: [GUARD, 'matrix', *LANES],
    }
    assert set(jobs) == {GUARD, *required}, set(jobs)
    for name, needs in required.items():
        assert jobs[name].get('needs') == needs, (name, jobs[name].get('needs'))
        assert jobs[name].get('if') == GUARD_IF, (name, jobs[name].get('if'))


def assert_isolated_acceptance(package, acceptance):
    """The matrix must run outside the required call tree, judged from its run."""
    assert set(acceptance['on']) == {'workflow_dispatch', 'schedule'}, acceptance['on']
    inputs = acceptance['on']['workflow_dispatch']['inputs']
    assert inputs['commit']['required'] == 'true', inputs['commit']
    assert inputs['pr'] == {'description': 'Pull request the matrix belongs to, when it validates one',
                            'type': 'string', 'default': ''}, inputs['pr']
    # The required gate starts the core tier; the full inventory is nightly.
    assert inputs['tier'] == {'description': 'Reviewed coverage tier this run must validate',
                              'type': 'choice', 'options': ['core', 'full'],
                              'default': 'core'}, inputs['tier']
    assert acceptance['on']['schedule'] == [{'cron': '17 3 * * *'}], acceptance['on']['schedule']
    assert acceptance['env'] == {'ACCEPTANCE_TIER': "${{ inputs.tier || 'full' }}"}, \
        acceptance.get('env')
    assert acceptance['run-name'] == (
        "Cross-platform acceptance${{ (inputs.tier || 'full') == 'full' && ' (full)' || '' }}"
        ' for ${{ inputs.commit || github.sha }}'), acceptance['run-name']
    # One matrix per pull request, so a superseded push stops holding the hosted
    # runners its successor needs; a bare commit still serialises its own runs.
    # The full tier is serialised without being superseded, so a late scheduled
    # run queues behind the catch-up of its slot instead of running beside it.
    assert acceptance['concurrency'] == {
        'group': ("acceptance-${{ (inputs.tier || 'full') == 'full' && 'full' || "
                  '(inputs.pr || inputs.commit) }}'),
        'cancel-in-progress': "${{ (inputs.tier || 'full') != 'full' }}"}, acceptance['concurrency']
    job = package['jobs']['platforms']
    assert 'uses' not in job, job.get('uses')
    assert job['permissions'] == {'contents': 'read', 'actions': 'write'}, job['permissions']
    # The job waits up to 100 minutes for the recorded lane results and ten more
    # for the run to appear, so its own limit must stay above that.
    assert int(job['timeout-minutes']) == 120, job['timeout-minutes']
    steps = [step for step in job['steps'] if 'run' in step]
    # The gate must state the tier it starts and the tier it requires, so a
    # missing default can never quietly demand the nightly inventory.
    assert [step['run'].strip() for step in steps] == [
        'python3 scripts/start-acceptance-run.py --commit "$GITHUB_SHA" --tier core '
        '--output "$GITHUB_OUTPUT"',
        'python3 scripts/acceptance-capacity.py --run-id "$ACCEPTANCE_RUN_ID" --tier core '
        '--wait-timeout 6000 --cancel-decided-run',
    ], [step['run'] for step in steps]
    start, verdict = steps
    assert start['env'] == {'GITHUB_TOKEN': '${{ github.token }}',
                            'DISPATCH_REF': '${{ github.head_ref || github.ref_name }}',
                            'ACCEPTANCE_PR': '${{ github.event.pull_request.number }}'}, start['env']
    assert verdict['env'] == {'GITHUB_TOKEN': '${{ github.token }}',
                              'ACCEPTANCE_RUN_ID': '${{ steps.acceptance.outputs.run-id }}'}, verdict['env']
    for name, lane in acceptance['jobs'].items():
        for step in lane['steps']:
            if step.get('uses', '').startswith('actions/checkout@'):
                assert step['with'].get('ref') == '${{ inputs.commit || github.sha }}', \
                    (name, step['with'])


class PlatformAcceptanceTests(unittest.TestCase):
    def upload_action(self):
        path = ROOT / '.github/actions/upload-acceptance-artifact/action.yml'
        return yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)

    def assert_upload_transport(self, action):
        self.assertEqual(action['runs']['using'], 'composite')
        self.assertEqual(set(action['inputs']), {'name', 'path', 'if-no-files-found', 'retention-days'})
        for name in ('name', 'path'):
            self.assertEqual(action['inputs'][name]['required'], 'true')
        self.assertEqual(action['inputs']['if-no-files-found']['default'], 'error')
        self.assertEqual(action['inputs']['retention-days']['default'], '90')
        steps = action['runs']['steps']
        self.assertEqual(len(steps), 3)
        primary, warning, fallback = steps
        self.assertEqual(primary['id'], 'primary')
        self.assertEqual(primary['if'], '${{ always() }}')
        self.assertEqual(primary['continue-on-error'], 'true')
        self.assertEqual(fallback['id'], 'fallback')
        guard = "${{ !cancelled() && steps.primary.outcome == 'failure' }}"
        self.assertEqual(warning['if'], guard)
        self.assertEqual(fallback['if'], guard)
        self.assertNotIn('continue-on-error', fallback)
        self.assertNotIn('continue-on-error', warning)
        self.assertEqual(warning['shell'], 'bash')
        self.assertEqual(warning['run'], "echo '::warning::Acceptance artifact upload failed; retrying transport once with the same completed files. No browser or test is rerun. A same-name partial artifact may be replaced.'")
        settings = {key: '${{ inputs.' + key + ' }}' for key in action['inputs']}
        for step, overwrite in ((primary, 'false'), (fallback, 'true')):
            assert_immutable_action(self, step, 'actions/upload-artifact')
            self.assertEqual(step['with'], {**settings, 'overwrite': overwrite})
            self.assertNotIn('run', step)

    def test_acceptance_upload_retries_only_failed_transport_once(self):
        self.assert_upload_transport(self.upload_action())

    def test_upload_transport_rejects_changed_inputs_guards_or_error_policy(self):
        original = self.upload_action()
        mutations = (
            (0, 'continue-on-error', 'false'),
            (0, 'if', '${{ success() }}'),
            (1, 'if', "${{ steps.primary.conclusion == 'failure' }}"),
            (1, 'run', 'node scripts/test-browser-stability.cjs'),
            (2, 'if', '${{ always() }}'),
            (2, 'if', "${{ steps.primary.outcome == 'success' }}"),
            (2, 'continue-on-error', 'true'),
            (2, 'uses', 'actions/upload-artifact@v7'),
        )
        for index, key, value in mutations:
            with self.subTest(index=index, key=key, value=value):
                action = copy.deepcopy(original)
                action['runs']['steps'][index][key] = value
                with self.assertRaises(AssertionError):
                    self.assert_upload_transport(action)
        for index, key, value in ((0, 'overwrite', 'true'), (2, 'overwrite', 'false'),
                                  (2, 'path', 'other-files/'), (2, 'name', 'other-artifact'),
                                  (2, 'retention-days', '1'), (2, 'if-no-files-found', 'ignore')):
            with self.subTest(index=index, setting=key):
                action = copy.deepcopy(original)
                action['runs']['steps'][index]['with'][key] = value
                with self.assertRaises(AssertionError):
                    self.assert_upload_transport(action)
        action = copy.deepcopy(original)
        action['runs']['steps'].append(copy.deepcopy(action['runs']['steps'][-1]))
        with self.assertRaises(AssertionError):
            self.assert_upload_transport(action)

    def test_upload_call_sites_are_unique_and_keep_original_failure_results(self):
        jobs = workflow('platform-acceptance.yml')['jobs']
        expected = {
            'browser': ('acceptance-${{ matrix.os }}-${{ matrix.id }}', 'acceptance-artifacts/'),
            'native-browser': ('acceptance-${{ matrix.os }}-${{ matrix.id }}', '${{ env.NATIVE_BROWSER_DIAGNOSTICS_DIR }}'),
            'safari': ('acceptance-macos-15-safari', 'acceptance-artifacts/safari/'),
        }
        for name, job in jobs.items():
            uploads = [step for step in job['steps'] if step.get('uses') == './.github/actions/upload-acceptance-artifact']
            self.assertEqual(len(uploads), int(name in expected))
            self.assertFalse(any('actions/upload-artifact@' in step.get('uses', '') for step in job['steps']))
            for step in job['steps']:
                self.assertNotIn('continue-on-error', step)
            if name in expected:
                artifact, path = expected[name]
                self.assertIs(uploads[0], job['steps'][-1])
                self.assertEqual(uploads[0]['if'], '${{ always() }}')
                self.assertEqual(uploads[0]['with'], {'name': artifact, 'path': path,
                                                     'if-no-files-found': 'error', 'retention-days': '90'})
        rows = inventory()
        names = [f"acceptance-{row['os']}-{row['id']}" for group in rows.values() for row in group['include']]
        names.append('acceptance-macos-15-safari')
        self.assertEqual(len(names), 74)
        self.assertEqual(len(set(names)), len(names))
        spec = importlib.util.spec_from_file_location('upload_inventory', ROOT / 'scripts/validate-site.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIn('.github/actions/upload-acceptance-artifact/action.yml', module.REPO_FILES)

    def assert_package_setup_budget(self, package):
        jobs = package['jobs']
        self.assertEqual(set(jobs), {'package', 'platforms', 'native-core', 'closed-contracts', 'i18n'})
        self.assertNotIn('uses', jobs['platforms'])
        self.assertNotIn('if', jobs['platforms'])
        self.assertNotIn('continue-on-error', jobs['platforms'])
        self.assertEqual(jobs['platforms']['permissions'],
                         {'contents': 'read', 'actions': 'write'})
        job = jobs['package']
        self.assertEqual(job['timeout-minutes'], '45')
        self.assertNotIn('if', job)
        self.assertNotIn('continue-on-error', job)
        steps = job['steps']
        installs = [step for step in steps if step.get('name') == 'Install browser test tools']
        self.assertEqual(len(installs), 1)
        install = installs[0]
        self.assertEqual(install['timeout-minutes'], '12')
        self.assertNotIn('if', install)
        self.assertNotIn('continue-on-error', install)
        self.assertEqual(install['run'].splitlines(), [
            'npm ci --ignore-scripts --no-audit --no-fund',
            'npx playwright install --with-deps chromium firefox webkit',
        ])
        for command in ('npm run test:planner',
                        'node scripts/test-help-i18n.cjs', 'node scripts/test-viewer-i18n.cjs',
                        'node scripts/test-lock-control.cjs'):
            matches = [step for step in steps if command in step.get('run', '').splitlines()]
            self.assertEqual(len(matches), 1, command)
            self.assertGreater(steps.index(matches[0]), steps.index(install))
            self.assertNotIn('if', matches[0])
            self.assertNotIn('continue-on-error', matches[0])

    def test_package_browser_setup_has_separate_bounded_envelope(self):
        self.assert_package_setup_budget(workflow('package.yml'))

    def test_action_pins_are_derived_from_workflows_instead_of_copied_into_tests(self):
        # Renovate moves every action digest in one branch. A literal digest in
        # a contract test would break each update and still prove nothing about
        # immutability or consistency, so the checks derive the digest from the
        # workflows, and the whole suite rejects a reintroduced literal.
        for path in sorted(TEST_DIRECTORY.glob('test_*.py')):
            self.assertEqual(LITERAL_ACTION_PIN.findall(path.read_text(encoding='utf-8')), [], path.name)
        for action in ('actions/checkout', 'actions/setup-node', 'actions/upload-artifact',
                       'actions/setup-python'):
            self.assertRegex(pins_for(action)['digest'], r'\A[0-9a-f]{40}\Z')

    def assert_isolated_i18n(self, package):
        self.assertEqual(set(package['on']), {'workflow_call'})
        job = package['jobs']['i18n']
        self.assertEqual(job['runs-on'], 'ubuntu-latest')
        self.assertEqual(job['timeout-minutes'], '15')
        for key in ('if', 'continue-on-error', 'needs', 'strategy', 'container'):
            self.assertNotIn(key, job)
        steps = job['steps']
        self.assertEqual(len(steps), 4)
        assert_immutable_action(self, steps[0], 'actions/checkout')
        self.assertEqual(steps[0]['with'], {'persist-credentials': 'false'})
        assert_immutable_action(self, steps[1], 'actions/setup-node')
        self.assertEqual(steps[1]['with'], {'node-version': '22'})
        self.assertEqual(steps[2]['timeout-minutes'], '8')
        self.assertEqual(steps[2]['run'].splitlines(), [
            'python3 scripts/prepare-ubuntu-apt.py',
            'npm ci --ignore-scripts --no-audit --no-fund',
            'npx playwright install --with-deps chromium',
        ])
        self.assertEqual(steps[3]['timeout-minutes'], '6')
        self.assertEqual(steps[3]['env'], {'DEBUG': 'pw:browser'})
        self.assertEqual(steps[3]['run'], 'node scripts/test-i18n-browser.cjs')
        for step in steps:
            self.assertNotIn('if', step)
            self.assertNotIn('continue-on-error', step)
        calls = [(name, step['run']) for name, candidate in package['jobs'].items()
                 for step in candidate.get('steps', [])
                 if 'test-i18n-browser.cjs' in step.get('run', '')]
        self.assertEqual(calls, [('i18n', 'node scripts/test-i18n-browser.cjs')])

    def quality_gate(self, results):
        """Run the rendered gate the way the workflow runs it.

        The gate's contract is what it decides about a results table, so the table
        is handed to the script instead of the script being searched for a
        sentence: a refactor that keeps the decision and moves the text is not a
        regression, and a decision that changes is caught.
        """
        gate = next(step['run'] for step in workflow('quality-gate.yml')['jobs']['gate']['steps']
                    if step.get('name') == 'Require every validation workflow')
        return subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', gate],
                              env={**os.environ, 'RESULTS': json.dumps(results)},
                              capture_output=True, text=True)

    def quality_gate_results(self, scope_outputs=None):
        """The results table the gate receives, built from the jobs it waits on."""
        jobs = workflow('quality-gate.yml')['jobs']
        needs = jobs['gate']['needs']
        self.assertEqual(set(needs), set(jobs) - {'gate'}, needs)
        results = {name: {'result': 'success'} for name in needs}
        results['scope']['outputs'] = {'run': 'true'} if scope_outputs is None else scope_outputs
        return results

    def test_i18n_has_one_required_fresh_runner_and_unchanged_command(self):
        self.assert_isolated_i18n(workflow('package.yml'))
        quality = workflow('quality-gate.yml')['jobs']
        self.assertEqual(quality['check-0']['uses'], './.github/workflows/package.yml')
        self.assertNotIn('continue-on-error', quality['check-0'])
        self.assertIn('check-0', quality['gate']['needs'])
        passed = self.quality_gate(self.quality_gate_results())
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertIn('All validation workflows passed.', passed.stdout)
        failed = self.quality_gate_results()
        failed['check-0']['result'] = 'failure'
        refused = self.quality_gate(failed)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Validation did not pass: {'check-0':", refused.stderr)
        # A validator a failed prerequisite skipped is counted against that
        # prerequisite, never against itself.
        starved = self.quality_gate_results()
        starved['workflow-contracts']['result'] = 'failure'
        starved['check-0']['result'] = 'skipped'
        not_started = self.quality_gate(starved)
        self.assertNotEqual(not_started.returncode, 0)
        self.assertIn("never started behind a prerequisite that did not succeed: "
                      "{'check-0': 'workflow-contracts'}", not_started.stderr)
        # Documentation-only changes may skip the build checks, and only those.
        documentation = self.quality_gate_results({'run': 'false', 'reason': 'documentation-only'})
        for name in ('check-0', 'check-3', 'release-contracts'):
            documentation[name]['result'] = 'skipped'
        skipped = self.quality_gate(documentation)
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn('Documentation-only: required checks passed; build checks skipped.', skipped.stdout)
        unauthorized = self.quality_gate_results()
        unauthorized['release-contracts']['result'] = 'skipped'
        unexplained = self.quality_gate(unauthorized)
        self.assertNotEqual(unexplained.returncode, 0)
        self.assertIn("Validation did not pass: {'release-contracts':", unexplained.stderr)

    def test_i18n_contract_rejects_skips_retries_weaker_commands_and_duplicate_execution(self):
        original = workflow('package.yml')
        mutations = (
            ('job', 'if', 'false'), ('job', 'continue-on-error', 'true'),
            ('job', 'needs', ['package']), ('job', 'timeout-minutes', '30'),
            ('job', 'runs-on', 'self-hosted'),
            ('setup', 'run', 'npx playwright install chromium'),
            ('setup', 'timeout-minutes', '20'),
            ('test', 'if', 'false'), ('test', 'continue-on-error', 'true'),
            ('test', 'timeout-minutes', '20'),
            ('test', 'run', 'node scripts/test-i18n-browser.cjs || true'),
            ('test', 'run', 'node scripts/test-i18n-browser.cjs || node scripts/test-i18n-browser.cjs'),
        )
        for target, key, value in mutations:
            with self.subTest(target=target, key=key, value=value):
                changed = copy.deepcopy(original)
                job = changed['jobs']['i18n']
                selected = job if target == 'job' else job['steps'][2 if target == 'setup' else 3]
                selected[key] = value
                with self.assertRaises(AssertionError):
                    self.assert_isolated_i18n(changed)
        duplicate = copy.deepcopy(original)
        duplicate['jobs']['package']['steps'].append({'run': 'node scripts/test-i18n-browser.cjs'})
        with self.assertRaises(AssertionError):
            self.assert_isolated_i18n(duplicate)

    def test_native_core_uses_pinned_runtime_and_required_bounded_job(self):
        job = workflow('package.yml')['jobs']['native-core']
        self.assertEqual(job['runs-on'], 'ubuntu-latest')
        self.assertEqual(job['timeout-minutes'], '12')
        self.assertNotIn('if', job)
        self.assertNotIn('continue-on-error', job)
        steps = job['steps']
        python_setup = [step for step in steps if step.get('uses', '').startswith('actions/setup-python@')]
        self.assertEqual(len(python_setup), 1)
        self.assertEqual(python_setup[0]['with']['python-version'], '3.14')
        runs = [step['run'] for step in steps if 'run' in step]
        self.assertEqual(runs, ['python -m pip install -r requirements-ha-test.txt',
                                'python scripts/test-ha-core.py', 'python scripts/test-ha-map.py',
                                'python scripts/test-ha-neighborhood.py', 'python scripts/test-ha-ai.py'])
        lines = (ROOT / 'requirements-ha-test.txt').read_text(encoding='utf-8').splitlines()
        requirements = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]
        self.assertEqual(len(requirements), 1)
        self.assertRegex(requirements[0],
                         r'\Ahomeassistant==[0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)\Z')
        for step in steps:
            self.assertNotIn('if', step)
            self.assertNotIn('continue-on-error', step)

    def test_neighborhood_checks_follow_browser_install_and_keep_all_engines(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        install = next(i for i, step in enumerate(steps) if step.get('name') == 'Install browser test tools')
        selected = [(i, step) for i, step in enumerate(steps)
                    if step.get('name') == 'Verify lazy neighborhood and retained-view lifecycle']
        self.assertEqual(len(selected), 1)
        index, step = selected[0]
        self.assertGreater(index, install)
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        run = step['run']
        self.assertIn('node scripts/test-neighborhood-visibility.cjs', run)
        self.assertIn('node scripts/test-neighborhood.cjs', run)
        self.assertIn('for engine in chromium firefox webkit; do', run)
        self.assertIn('NEIGHBORHOOD_ENGINE="$engine" LIBGL_ALWAYS_SOFTWARE=1 xvfb-run -a node scripts/test-neighborhood-live.cjs || exit 1', run)

    def test_first_session_runs_in_each_installed_engine(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        matches = [step for step in steps if step.get('name') == 'First-room and example workflow']
        self.assertEqual(len(matches), 1)
        step = matches[0]
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        self.assertIn('for engine in chromium firefox webkit; do', step['run'])
        self.assertIn('PLANNER_EDITING_ENGINE="$engine" node scripts/test-planner-editing.cjs', step['run'])
        self.assertIn('PLANNER_PRECISION_ENGINE="$engine" PLANNER_PRECISION_HEADED=1 LIBGL_ALWAYS_SOFTWARE=1 xvfb-run -a node scripts/test-planner-precision.cjs', step['run'])
        self.assertIn('ONBOARDING_ENGINE="$engine" ONBOARDING_HEADED=1 LIBGL_ALWAYS_SOFTWARE=1 xvfb-run -a node scripts/test-onboarding-browser.cjs', step['run'])

    def test_package_setup_contract_rejects_unbounded_or_optional_work(self):
        original = workflow('package.yml')
        mutations = (
            ('package', 'timeout-minutes', '15'),
            ('package', 'continue-on-error', 'true'),
            ('platforms', 'if', 'false'),
            ('install', 'timeout-minutes', '30'),
            ('install', 'continue-on-error', 'true'),
            ('install', 'if', 'false'),
            ('install', 'run', 'npx playwright install chromium firefox'),
            ('browser', 'continue-on-error', 'true'),
        )
        for target, key, value in mutations:
            with self.subTest(target=target, key=key, value=value):
                changed = copy.deepcopy(original)
                steps = changed['jobs']['package']['steps']
                selected = (next(step for step in steps if step.get('name') == 'Install browser test tools')
                            if target == 'install' else
                            next(step for step in steps if step.get('run') == 'npm run test:planner')
                            if target == 'browser' else changed['jobs'][target])
                selected[key] = value
                with self.assertRaises(AssertionError):
                    self.assert_package_setup_budget(changed)

    def test_native_program_isolation_proof_is_unconditional_and_packaged(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-native-viewer-programs.cjs'
        matches = [step for step in steps if command in step.get('run', '')]
        self.assertEqual(len(matches), 1)
        self.assertIn(command, [line.strip() for line in matches[0]['run'].splitlines()])
        self.assertNotIn('if', matches[0])
        self.assertNotIn('continue-on-error', matches[0])
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        for name in ('native-viewer-program-diagnostics.js', 'test-native-viewer-programs.cjs'):
            self.assertIn('scripts/' + name, site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text()
        self.assertIn("['scripts/test-native-viewer-programs.cjs']", replay)
        self.assertIn("'scripts/test-waterfox-tooling.py'", replay)

    def test_scalar_lambert_accumulators_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-scalar-lambert-accumulators.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-scalar-lambert-accumulators.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-scalar-lambert-accumulators.cjs']", replay)

    def test_direct_shadow_uniforms_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-direct-shadow-uniforms.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-direct-shadow-uniforms.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-direct-shadow-uniforms.cjs']", replay)

    def test_scalar_indirect_lambert_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-scalar-indirect-lambert.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-scalar-indirect-lambert.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-scalar-indirect-lambert.cjs']", replay)

    def test_scalar_shadow_point_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-scalar-shadow-point.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-scalar-shadow-point.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-scalar-shadow-point.cjs']", replay)

    def test_literal_lambert_point_body_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-literal-lambert-point-body.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-literal-lambert-point-body.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-literal-lambert-point-body.cjs']", replay)

    def test_signal_texture_decay_two_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-signal-texture-decay-two.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-signal-texture-decay-two.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-signal-texture-decay-two.cjs']", replay)

    def test_point_signal_texture_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-point-signal-texture.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-point-signal-texture.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-point-signal-texture.cjs']", replay)

    def test_point_decay_two_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-point-decay-two.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-point-decay-two.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-point-decay-two.cjs']", replay)

    def test_intel_preparation_is_required_only_for_the_three_existing_rows(self):
        jobs = workflow('platform-acceptance.yml')['jobs']
        rows = inventory()
        selected = [(job, row['id']) for job, key in [('browser', 'browser'), ('native-browser', 'native')]
                    for row in rows[key]['include'] if row['os'] == 'macos-15-intel']
        self.assertEqual(set(selected), {('browser', 'firefox-153.0-pw1.62.1-desktop'),
                                       ('native-browser', 'firefox-153.5.0esr'),
                                       ('native-browser', 'waterfox-6.7.6')})
        browser_rows = sum(len(value['include']) for value in rows.values()) + 1
        self.assertEqual(browser_rows, 74)
        self.assertEqual(browser_rows + len(jobs['install']['strategy']['matrix']['os']), 77)
        self.assertEqual(browser_rows * 3, 222)
        for job_name, job in jobs.items():
            preparations = [step for step in job['steps'] if step.get('id') == 'prepare_intel']
            if job_name not in ('browser', 'native-browser'):
                self.assertEqual(preparations, [])
                continue
            self.assertEqual(len(preparations), 1)
            step = preparations[0]
            self.assertEqual(step['if'], "${{ matrix.os == 'macos-15-intel' }}")
            self.assertNotIn('continue-on-error', step)
            path = ('acceptance-artifacts/runner-environment' if job_name == 'browser'
                    else '"$NATIVE_BROWSER_DIAGNOSTICS_DIR/runner-environment"')
            self.assertEqual(step['run'], 'python3 scripts/prepare-intel-macos-ci.py --output ' + path)
            steps = job['steps']
            python_index = next(i for i, value in enumerate(steps) if 'actions/setup-python@' in value.get('uses', ''))
            node_index = next(i for i, value in enumerate(steps) if 'actions/setup-node@' in value.get('uses', ''))
            self.assertLess(python_index, steps.index(step))
            self.assertLess(steps.index(step), node_index)
            upload = next(value for value in steps if value.get('uses') == './.github/actions/upload-acceptance-artifact')
            self.assertEqual(upload['if'], '${{ always() }}')
            self.assertEqual(upload['with']['if-no-files-found'], 'error')
        browser = {step.get('id'): step for step in jobs['browser']['steps']}
        self.assertNotIn('if', browser['viewer_6_acceptance'])
        for name in ('viewer_24_acceptance', 'planner_acceptance'):
            self.assertEqual(browser[name]['if'], PREPARED_OR_OTHER_OS)
        native = next(step for step in jobs['native-browser']['steps'] if step.get('id') == 'native_acceptance')
        self.assertNotIn('if', native)  # GitHub's default success() blocks it after failed preparation.

    def test_intel_preparation_mocks_replay_unconditionally_from_public_source(self):
        command = 'python3 scripts/test-intel-macos-ci.py'
        matches = [step for step in workflow('package.yml')['jobs']['package']['steps']
                   if command in step.get('run', '')]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['run'], command)
        self.assertNotIn('if', matches[0])
        self.assertNotIn('continue-on-error', matches[0])
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        for name in ('prepare-intel-macos-ci.py', 'test-intel-macos-ci.py'):
            self.assertIn('scripts/' + name, site.REPO_FILES)
        self.assertIn("'scripts/test-intel-macos-ci.py'", (ROOT / 'scripts/test_source_replay.py').read_text())

    def test_cached_shadow_transmission_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-cached-shadow-transmission.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-cached-shadow-transmission.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-cached-shadow-transmission.cjs']", replay)

    def test_zero_point_block_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-zero-point-block.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-zero-point-block.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-zero-point-block.cjs']", replay)

    def test_glass_facing_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-glass-wall-program.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-glass-wall-program.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-glass-wall-program.cjs']", replay)

    def test_fallback_shared_program_cpu_proof_is_unconditional(self):
        steps = workflow('package.yml')['jobs']['package']['steps']
        command = 'node scripts/test-fallback-shared-program.cjs'
        self.assertEqual(sum(step.get('run', '').count(command) for step in steps), 1)
        step = next(step for step in steps if command in step.get('run', ''))
        self.assertIn(command, [line.strip() for line in step['run'].splitlines()])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        spec = importlib.util.spec_from_file_location('site_inventory', ROOT / 'scripts/validate-site.py')
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)
        self.assertIn('scripts/test-fallback-shared-program.cjs', site.REPO_FILES)
        replay = (ROOT / 'scripts/test_source_replay.py').read_text(encoding='utf-8')
        self.assertIn("['scripts/test-fallback-shared-program.cjs']", replay)

    def assert_capacity_verdict(self, acceptance):
        """Runner provisioning losses must be provable, bounded and visible."""
        self.assertEqual(acceptance['permissions'], {'contents': 'read'})
        self.assertEqual(set(acceptance['jobs']),
                         {GUARD, 'matrix', 'install', 'browser', 'native-browser', 'safari',
                          VERDICT})
        jobs = acceptance['jobs']
        self.assertNotIn('continue-on-error', jobs['matrix'])
        for name in LANES:
            self.assertEqual(jobs[name].get('continue-on-error'), 'true', name)
            for step in jobs[name]['steps']:
                self.assertNotIn('continue-on-error', step, name)
        verdict = jobs[VERDICT]
        self.assertNotIn('continue-on-error', verdict)
        self.assertEqual(verdict.get('if'), GUARD_IF)
        self.assertEqual(verdict.get('timeout-minutes'), '10')
        # A tolerated loss starts the driver that asks for the lost runner
        # again, which is a dispatch of another workflow.
        self.assertEqual(verdict.get('permissions'), {'contents': 'read', 'actions': 'write'})
        self.assertEqual(verdict.get('needs'), [GUARD, 'matrix', *LANES])
        runs = [step for step in verdict['steps'] if 'run' in step]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].get('run'),
                         'python3 ' + VERDICT_SCRIPT + ' --tier "$ACCEPTANCE_TIER" '
                         '--start-acquisition --acquisition-ref main')
        self.assertEqual(runs[0].get('env'), {'GITHUB_TOKEN': '${{ github.token }}'})
        self.assertEqual(acceptance.get('env'),
                         {'ACCEPTANCE_TIER': "${{ inputs.tier || 'full' }}"})
        self.assertEqual(workflow('package.yml')['jobs']['platforms']['permissions'],
                         {'contents': 'read', 'actions': 'write'})

    def test_capacity_losses_are_tolerated_only_with_a_blocking_verdict(self):
        acceptance = workflow('platform-acceptance.yml')
        self.assert_capacity_verdict(acceptance)
        mutations = (
            ('lane', 'browser', 'continue-on-error', None),
            ('lane', 'matrix', 'continue-on-error', 'true'),
            ('verdict', VERDICT, 'continue-on-error', 'true'),
            ('verdict', VERDICT, 'if', '${{ always() }}'),
            ('verdict', VERDICT, 'if', '${{ success() }}'),
            ('verdict', VERDICT, 'timeout-minutes', '15'),
            ('verdict', VERDICT, 'permissions', {'contents': 'read'}),
            ('verdict', VERDICT, 'permissions', {'contents': 'read', 'actions': 'read'}),
            ('verdict', VERDICT, 'needs', ['matrix', 'install', 'browser', 'native-browser']),
        )
        for kind, job, key, value in mutations:
            with self.subTest(job=job, key=key, value=value):
                changed = copy.deepcopy(acceptance)
                target = changed['jobs'][job]
                if value is None:
                    target.pop(key)
                else:
                    target[key] = value
                with self.assertRaises(AssertionError):
                    self.assert_capacity_verdict(changed)

        def edit_step(key, value):
            def edit(changed):
                changed['jobs'][VERDICT]['steps'][-1][key] = value
            return edit

        def edit_env(key, value):
            def edit(changed):
                changed['jobs'][VERDICT]['steps'][-1]['env'][key] = value
            return edit

        def drop_env(key):
            def edit(changed):
                changed['jobs'][VERDICT]['steps'][-1]['env'].pop(key)
            return edit

        replacements = {
            'weaker verdict command': edit_step('run', 'true'),
            'verdict without its command': lambda changed: changed['jobs'][VERDICT].update(
                steps=[step for step in changed['jobs'][VERDICT]['steps'] if 'run' not in step]),
            'verdict without a token': drop_env('GITHUB_TOKEN'),
            'tolerated lane step': lambda changed: changed['jobs']['browser']['steps'][0].update(
                {'continue-on-error': 'true'}),
        }
        for name, edit in replacements.items():
            with self.subTest(mutation=name):
                changed = copy.deepcopy(acceptance)
                edit(changed)
                with self.assertRaises(AssertionError):
                    self.assert_capacity_verdict(changed)

    def test_platforms_are_required_by_existing_pr_and_release_gates(self):
        quality = workflow('quality-gate.yml')
        self.assertIn('pull_request', quality['on'])
        self.assertIn('merge_group', quality['on'])
        self.assertEqual(quality['jobs']['check-0']['uses'], './.github/workflows/package.yml')
        self.assertIn('check-0', quality['jobs']['gate']['needs'])
        caller = workflow('package.yml')['jobs']['platforms']
        self.assertNotIn('uses', caller)
        self.assertNotIn('if', caller)
        self.assertNotIn('continue-on-error', caller)
        assert_isolated_acceptance(workflow('package.yml'), workflow('platform-acceptance.yml'))
        self.assert_capacity_verdict(workflow('platform-acceptance.yml'))
        assert_slot_guard(workflow('platform-acceptance.yml'))
        release = workflow('release-pipeline.yml')['jobs']
        self.assertEqual(release['checks']['uses'], './.github/workflows/quality-gate.yml')
        self.assertEqual(release['checks']['with']['force-full'], 'true')
        self.assertIn('checks', release['gate']['needs'])

    def test_acceptance_matrix_runs_outside_the_required_call_tree(self):
        package, acceptance = workflow('package.yml'), workflow('platform-acceptance.yml')
        assert_isolated_acceptance(package, acceptance)
        mutations = {
            'matrix called from the gate again': lambda callable: callable['on'].__setitem__(
                'workflow_call', None),
            'gate job calls the matrix workflow': lambda callable: callable['jobs']['platforms'].__setitem__(
                'uses', './.github/workflows/platform-acceptance.yml'),
            'dispatch without a pinned commit': lambda callable: callable['jobs']['platforms']['steps'][1].__setitem__(
                'run', 'python3 scripts/start-acceptance-run.py'),
            'verdict without the dispatched run': lambda callable: callable['jobs']['platforms']['steps'][2].__setitem__(
                'run', 'python3 scripts/acceptance-capacity.py'),
            'dispatch permission dropped': lambda callable: callable['jobs']['platforms'].__setitem__(
                'permissions', {'contents': 'read', 'actions': 'read'}),
            'unbounded wait': lambda callable: callable['jobs']['platforms'].__setitem__(
                'timeout-minutes', '30'),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                changed_package = copy.deepcopy(package)
                changed_acceptance = copy.deepcopy(acceptance)
                mutate(changed_acceptance if 'matrix called' in name else changed_package)
                with self.assertRaises(AssertionError):
                    assert_isolated_acceptance(changed_package, changed_acceptance)
        for name, mutate in {
            'nightly full matrix dropped': lambda document: document['on'].pop('schedule'),
            'nightly matrix downgraded to core': lambda document: document['env'].__setitem__(
                'ACCEPTANCE_TIER', 'core'),
            'gate dispatch without a reviewed tier': lambda document: document['jobs']['platforms']['steps'][1].__setitem__(
                'run', 'python3 scripts/start-acceptance-run.py --commit "$GITHUB_SHA" '
                       '--output "$GITHUB_OUTPUT"'),
            'nightly matrix in a group of its own': lambda document: document.__setitem__(
                'concurrency', {'group': "acceptance-${{ inputs.pr || inputs.commit || 'nightly' }}",
                                'cancel-in-progress': 'true'}),
            'nightly matrix superseded by its successor': lambda document: document[
                'concurrency'].__setitem__('cancel-in-progress', 'true'),
        }.items():
            with self.subTest(mutation=name):
                if name.startswith('gate'):
                    changed_package = copy.deepcopy(package)
                    mutate(changed_package)
                    with self.assertRaises(AssertionError):
                        assert_isolated_acceptance(changed_package, acceptance)
                    continue
                changed_acceptance = copy.deepcopy(acceptance)
                mutate(changed_acceptance)
                with self.assertRaises(AssertionError):
                    assert_isolated_acceptance(package, changed_acceptance)
        unpinned = copy.deepcopy(acceptance)
        unpinned['jobs']['safari']['steps'][0]['with'].pop('ref')
        with self.assertRaises(AssertionError):
            assert_isolated_acceptance(package, unpinned)

    def test_one_full_matrix_per_slot_and_a_late_run_expands_no_lane(self):
        acceptance = workflow('platform-acceptance.yml')
        assert_slot_guard(acceptance)
        assert_immutable_action(self, acceptance['jobs'][GUARD]['steps'][0], 'actions/checkout')
        self.assertIn('--slot-covered', guard_command(acceptance))
        self.assertIn('--run-id', guard_command(acceptance))
        mutations = {
            'guard removed': lambda document: document['jobs'].pop(GUARD),
            'guard command weakened': lambda document: document['jobs'][GUARD]['steps'][1].__setitem__(
                'run', 'true'),
            'guard without its run': lambda document: document['jobs'][GUARD]['steps'][1].pop('run'),
            'guard cannot read actions': lambda document: document['jobs'][GUARD].__setitem__(
                'permissions', {'contents': 'read'}),
            'guard softened': lambda document: document['jobs'][GUARD].__setitem__(
                'continue-on-error', 'true'),
            'guard without a bounded read': lambda document: document['jobs'][GUARD].__setitem__(
                'timeout-minutes', '30'),
            'guard skipped': lambda document: document['jobs'][GUARD].__setitem__('if', 'false'),
            'guard reads another ref': lambda document: document['jobs'][GUARD]['steps'][0][
                'with'].__setitem__('ref', '${{ github.sha }}'),
            'lane starting on any answer': lambda document: document['jobs']['browser'].__setitem__(
                'if', '${{ always() }}'),
            'lane ignoring the guard': lambda document: document['jobs']['install'].pop('if'),
            'lane without the guard job': lambda document: document['jobs']['safari'].pop('needs'),
            'verdict deciding for a skipped matrix': lambda document: document['jobs'][VERDICT].__setitem__(
                'if', '${{ !cancelled() }}'),
            'verdict without the guard': lambda document: document['jobs'][VERDICT][
                'needs'].remove(GUARD),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                changed = copy.deepcopy(acceptance)
                mutate(changed)
                with self.assertRaises(AssertionError):
                    assert_slot_guard(changed)

    def test_the_slot_guard_follows_the_nightly_cron(self):
        acceptance = workflow('platform-acceptance.yml')
        self.assertEqual(acceptance_slot(acceptance), '03:17')
        assert_slot_guard(acceptance)
        # A schedule that is no longer one daily slot cannot keep its guard.
        for cron in ('0 4 * * *', '17 3 * * 1', '17 3 1 * *'):
            with self.subTest(cron=cron):
                moved = copy.deepcopy(acceptance)
                moved['on']['schedule'] = [{'cron': cron}]
                with self.assertRaises(AssertionError):
                    assert_slot_guard(moved)
        # A guard still judging the previous time finds nothing in the new slot.
        stale = copy.deepcopy(acceptance)
        stale['jobs'][GUARD]['steps'][1]['run'] = guard_command(stale).replace(
            f'--slot {acceptance_slot(stale)}', '--slot 23:59')
        with self.assertRaises(AssertionError):
            assert_slot_guard(stale)

    def test_every_lane_is_required_and_parallelism_is_bounded(self):
        acceptance = workflow('platform-acceptance.yml')
        self.assertEqual(set(acceptance['on']), {'workflow_dispatch', 'schedule'})
        self.assertEqual(acceptance['permissions'], {'contents': 'read'})
        self.assertEqual(set(acceptance['jobs']),
                         {GUARD, 'matrix', 'install', 'browser', 'native-browser', 'safari',
                          VERDICT})
        for name, job in acceptance['jobs'].items():
            with self.subTest(job=name):
                # A lane may stand down only for the one documented reason: the
                # slot this run fills already has the full run that validates it.
                if name == GUARD:
                    self.assertNotIn('if', job)
                else:
                    self.assertEqual(job.get('if'), GUARD_IF, name)
                self.assertLessEqual(int(job['timeout-minutes']), 25)
                for step in job['steps']:
                    self.assertNotIn('continue-on-error', step)
                if 'strategy' in job:
                    self.assertEqual(job['strategy']['fail-fast'], 'false')
                    self.assertEqual(int(job['strategy']['max-parallel']),
                                     {'install': 3, 'browser': 10, 'native-browser': 3}[name])
        jobs = acceptance['jobs']
        self.assertEqual(set(jobs['install']['strategy']['matrix']['os']), PLATFORMS)
        manifest = json.loads((ROOT / 'scripts/browser-matrix.json').read_text())
        self.assertEqual(set(manifest['platforms']), PLATFORMS)
        self.assertEqual(manifest['safari'], [jobs['safari']['runs-on']])
        for job, output in [('browser', 'browser'), ('native-browser', 'native')]:
            self.assertEqual(jobs[job]['needs'], [GUARD, 'matrix'])
            self.assertEqual(jobs[job]['strategy']['matrix'], '${{ fromJSON(needs.matrix.outputs.' + output + ') }}')
            self.assertEqual(jobs[job]['runs-on'], '${{ matrix.os }}')
            self.assertEqual({row['os'] for row in inventory()[output]['include']}, PLATFORMS | {'macos-15-intel'})
        source = (WORKFLOWS / 'platform-acceptance.yml').read_text(encoding='utf-8')
        self.assertNotIn('REPORT_ONLY', source)
        self.assertNotIn('|| true', source)
        self.assertIn('scripts/test-browser-matrix.py', source)
        self.assertIn('scripts/browser-matrix.py --tier "$ACCEPTANCE_TIER" '
                      '--github-output "$GITHUB_OUTPUT"', source)

    def test_actual_installer_viewer_and_planner_are_exercised(self):
        jobs = workflow('platform-acceptance.yml')['jobs']
        install = '\n'.join(step.get('run', '') for step in jobs['install']['steps'])
        for script in ('test-install-home-assistant.py', 'test-public-package.py', 'test_package_release.py'):
            self.assertIn(script, install)
        steps = jobs['browser']['steps']
        viewer_commands = [step for step in steps if 'node scripts/test-browser-stability.cjs' in step.get('run', '')]
        self.assertEqual([step.get('id') for step in viewer_commands],
                         ['viewer_6_acceptance', 'viewer_24_acceptance', 'viewer_touch_diagnostics'])
        viewer = [step for step in viewer_commands if step['id'] in {'viewer_6_acceptance', 'viewer_24_acceptance'}]
        self.assertNotIn('if', viewer[0])
        self.assertEqual(viewer[1]['if'], PREPARED_OR_OTHER_OS)
        planner = [step for step in steps if step.get('id') == 'planner_acceptance']
        self.assertEqual(len(viewer), 2)
        self.assertEqual(len(planner), 1)
        self.assertEqual(viewer[1]['env']['BROWSER_STABILITY_ROOMS'], '24')
        for step in viewer + planner:
            self.assertIn('HOME_STUDIO_DIAGNOSTICS_DIR', step['env'])
            self.assertIn('if [ "$RUNNER_OS" = Linux ]', step['run'])
        env = jobs['browser']['env']
        for name, field in [('HOME_STUDIO_BROWSER_CHANNEL', 'channel'), ('HOME_STUDIO_BROWSER_PROFILE', 'profile'),
                            ('HOME_STUDIO_EXPECT_BROWSER_MAJOR', 'major'),
                            ('HOME_STUDIO_EXPECT_BROWSER_VERSION', 'browser_version')]:
            self.assertEqual(env[name], '${{ matrix.' + field + ' }}')
        runs = '\n'.join(step.get('run', '') for step in steps)
        self.assertIn('scripts/setup-browser-toolchain.py', runs)
        self.assertIn('scripts/setup-chrome-for-testing.py', runs)
        self.assertIn('python3 scripts/install-browser-with-retry.py', runs)
        inventory_checks = '\n'.join(step.get('run', '') for step in jobs['matrix']['steps'])
        self.assertIn('python3 scripts/test-browser-install.py', inventory_checks)

    def test_native_draw_diagnostic_is_separate_and_only_follows_a_legacy_failure(self):
        steps = workflow('platform-acceptance.yml')['jobs']['native-browser']['steps']
        primary = next(step for step in steps if step.get('id') == 'native_acceptance')
        diagnostic = next(step for step in steps if step.get('id') == 'native_draw_diagnostic')
        self.assertNotIn('if', primary)
        self.assertEqual(diagnostic['if'], "${{ !cancelled() && steps.native_acceptance.outcome == 'failure' && startsWith(matrix.os, 'macos-') && (matrix.product == 'waterfox' || (matrix.product == 'firefox' && matrix.version == '153.5.0esr')) }}")
        self.assertLess(steps.index(primary), steps.index(diagnostic))
        self.assertEqual(diagnostic['env']['NATIVE_BROWSER_INSTALL_DIR'], primary['env']['NATIVE_BROWSER_INSTALL_DIR'])
        self.assertIn('scripts/diagnose-native-draw.py', diagnostic['run'])
        self.assertNotIn('test-native-browser-acceptance.py', diagnostic['run'])
        self.assertIn('--primary-output "$NATIVE_BROWSER_DIAGNOSTICS_DIR"', diagnostic['run'])
        self.assertIn('--output "$NATIVE_BROWSER_DIAGNOSTICS_DIR/diagnostics/first-frame"', diagnostic['run'])
        self.assertNotIn('continue-on-error', primary)
        self.assertNotIn('continue-on-error', diagnostic)
        package = '\n'.join(step.get('run','') for step in workflow('package.yml')['jobs']['package']['steps'])
        self.assertIn('python3 scripts/test-native-draw-diagnostic.py', package)
        self.assertIn('node --test scripts/test-native-draw-diagnostic.cjs', package)

    def test_touch_comparisons_only_rerun_failed_sizes_and_never_hide_a_failure(self):
        steps = workflow('platform-acceptance.yml')['jobs']['browser']['steps']
        diagnostic = next(step for step in steps if step.get('id') == 'viewer_touch_diagnostics')
        self.assertEqual(diagnostic['if'], "${{ !cancelled() && matrix.engine == 'chromium' && matrix.profile != 'desktop' && (steps.viewer_6_acceptance.outcome == 'failure' || steps.viewer_24_acceptance.outcome == 'failure') }}")
        self.assertEqual(diagnostic['env'], {
            'VIEWER_6_OUTCOME': '${{ steps.viewer_6_acceptance.outcome }}',
            'VIEWER_24_OUTCOME': '${{ steps.viewer_24_acceptance.outcome }}',
            'BROWSER_STABILITY_TRACE_INPUT': '1',
        })
        self.assertNotIn('continue-on-error', diagnostic)
        fake_node = '''node() {
          printf '%s|%s|%s\\n' "$1" "$BROWSER_STABILITY_ROOMS" "$BROWSER_STABILITY_TOUCH_TAP" >> "$CALL_LOG"
          [ "$BROWSER_STABILITY_TOUCH_TAP" != "$FAILED_MODE" ]
        }
        xvfb-run() { shift; "$@"; }
        '''
        for runner in ('Linux', 'Windows'):
            for failed_sizes in ([], [6], [24], [6, 24]):
                for failed_mode in ('none', 'playwright'):
                    with self.subTest(runner=runner, sizes=failed_sizes, failed_mode=failed_mode), tempfile.TemporaryDirectory() as directory:
                        log = Path(directory) / 'calls.txt'
                        result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', fake_node + diagnostic['run']],
                            env={**os.environ, 'CALL_LOG':str(log), 'RUNNER_OS':runner, 'FAILED_MODE':failed_mode,
                                 'VIEWER_6_OUTCOME':'failure' if 6 in failed_sizes else 'success',
                                 'VIEWER_24_OUTCOME':'failure' if 24 in failed_sizes else 'success'},
                            cwd=directory, capture_output=True, text=True)
                        expected = [f'scripts/test-browser-stability.cjs|{size}|{mode}'
                                    for size in failed_sizes for mode in ('playwright', 'gesture50')]
                        self.assertEqual(log.read_text().splitlines() if log.exists() else [], expected)
                        self.assertEqual(result.returncode, 1 if failed_sizes and failed_mode != 'none' else 0, result.stderr)

    def test_windows_webkit_recovery_comparisons_are_failure_only_diagnostics(self):
        steps = workflow('platform-acceptance.yml')['jobs']['browser']['steps']
        primary = next(step for step in steps if step.get('id') == 'planner_acceptance')
        diagnostic = [step for step in steps if step.get('id') == 'planner_recovery_diagnostics']
        self.assertEqual(len(diagnostic), 1)
        diagnostic = diagnostic[0]
        self.assertEqual(primary['if'], PREPARED_OR_OTHER_OS)
        self.assertNotIn('PLANNER_STABILITY_RESTORE_LAYOUT', primary['env'])
        self.assertNotIn('PLANNER_STABILITY_RECOVERY_ACTIONS', primary['env'])
        self.assertNotIn('DEBUG', primary['env'])
        self.assertNotIn('PLANNER_STABILITY_TRACE_RECOVERY', primary['env'])
        self.assertNotIn('PLANNER_STABILITY_TRACE_RECOVERY', workflow('platform-acceptance.yml')['jobs']['browser']['env'])
        self.assertEqual(diagnostic['env'], {'DEBUG': 'pw:browser', 'PLANNER_STABILITY_TRACE_RECOVERY': '1'})
        self.assertIn('node scripts/test-planner-stability.cjs', primary['run'])
        self.assertEqual(diagnostic['if'], "${{ !cancelled() && steps.planner_acceptance.outcome == 'failure' && matrix.engine == 'webkit' && matrix.os == 'windows-2022' }}")
        self.assertLess(steps.index(primary), steps.index(diagnostic))
        for step in (primary, diagnostic):
            self.assertNotIn('continue-on-error', step)
        fake_node = '''node() {
          printf '%s|%s|%s|%s\\n' "$1" "$PLANNER_STABILITY_RECOVERY_ACTIONS" "$PLANNER_STABILITY_RESTORE_LAYOUT" "$HOME_STUDIO_DIAGNOSTICS_DIR" >> "$CALL_LOG"
          printf 'browser stdout\\n'
          printf 'browser stderr\\n' >&2
          [ "$PLANNER_STABILITY_RECOVERY_ACTIONS" != "$FAILED_ACTION" ]
        }
        '''
        expected = [
            f'scripts/test-planner-stability.cjs|{actions}|{layout}|acceptance-artifacts/diagnostics/planner-{name}'
            for name, actions, layout in [('settled', 'all', 'settled'), ('none', 'none', 'immediate'),
                                         ('edit', 'edit', 'immediate'), ('resize', 'resize', 'immediate')]
        ]
        for failed_action in ('all', 'edit', 'no-failure'):
            with self.subTest(failed_action=failed_action), tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / 'calls.txt'
                result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', fake_node + diagnostic['run']],
                                        env={**os.environ, 'CALL_LOG': str(log), 'FAILED_ACTION': failed_action},
                                        cwd=directory, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0 if failed_action == 'no-failure' else 1, result.stderr)
                self.assertEqual(log.read_text().splitlines(), expected)
                for comparison in ('settled', 'none', 'edit', 'resize'):
                    process_log = Path(directory) / f'acceptance-artifacts/diagnostics/planner-{comparison}/browser-process.log'
                    self.assertEqual(process_log.read_text(), 'browser stdout\nbrowser stderr\n')

    def test_native_browsers_use_exact_verified_downloads_and_versions(self):
        job = workflow('platform-acceptance.yml')['jobs']['native-browser']
        runs = '\n'.join(step.get('run', '') for step in job['steps'])
        self.assertIn('scripts/test-waterfox-tooling.py', runs)
        self.assertIn('scripts/setup-native-browser.py --product "$NATIVE_BROWSER_PRODUCT" --version "$NATIVE_BROWSER_VERSION"', runs)
        self.assertIn('scripts/test-native-browser-acceptance.py --product "$NATIVE_BROWSER_PRODUCT" --expected-version "$NATIVE_BROWSER_VERSION"', runs)
        self.assertIn('xvfb-run -a', runs)
        self.assertNotIn('--headless', runs)
        for row in inventory()['native']['include']:
            manifest = json.loads((ROOT / f'scripts/{row["product"]}-versions.json').read_text())
            key = {'ubuntu-24.04': 'linux-x64', 'windows-2022': 'windows-x64',
                   'macos-15': 'macos', 'macos-15-intel': 'macos'}[row['os']]
            download = manifest['versions'][row['version']][key]
            url = urlsplit(download['url'])
            self.assertEqual(url.scheme, 'https')
            self.assertIn(url.netloc, {'cdn.waterfox.com', 'archive.mozilla.org'})
            self.assertIn(row['version'], url.path)
            self.assertRegex(download['sha512'], r'^[0-9a-f]{128}$')

    def test_safari_uses_the_actual_macos_browser(self):
        job = workflow('platform-acceptance.yml')['jobs']['safari']
        self.assertEqual(job['runs-on'], 'macos-15')
        runs = '\n'.join(step.get('run', '') for step in job['steps'])
        self.assertIn('sudo /usr/bin/safaridriver --enable', runs)
        self.assertIn('scripts/test-safari-tooling.py', runs)
        self.assertIn('scripts/test-safari-acceptance.py --prepare-hosted-safari --output acceptance-artifacts/safari', runs)

    def test_safari_macos15_observation_retains_real_failures(self):
        observation = workflow('safari-macos15-observation.yml')
        self.assertEqual(set(observation['on']), {'workflow_dispatch', 'schedule'})
        self.assertEqual(observation['on']['schedule'], [{'cron': '37 4 * * 2'}])
        inputs = observation['on']['workflow_dispatch']['inputs']
        self.assertEqual(set(inputs), {'runner', 'canvas_diagnostic'})
        self.assertEqual(inputs['runner']['type'], 'choice')
        self.assertEqual(inputs['runner']['options'], ['macos-15', 'macos-26'])
        self.assertEqual(inputs['runner']['default'], 'macos-15')
        self.assertEqual(inputs['canvas_diagnostic']['type'], 'boolean')
        self.assertEqual(inputs['canvas_diagnostic']['default'], 'false')
        self.assertEqual(observation['permissions'], {'contents': 'read'})
        job = observation['jobs']['safari']
        self.assertEqual(job['runs-on'], "${{ inputs.runner || 'macos-15' }}")
        assert_observation_verdict(observation)
        self.assertNotIn('if', job)
        self.assertEqual(int(job['timeout-minutes']), 25)
        for step in job['steps']:
            self.assertNotIn('continue-on-error', step)
        runs = '\n'.join(step.get('run', '') for step in job['steps'])
        self.assertIn('sudo /usr/bin/safaridriver --enable', runs)
        self.assertIn('scripts/test-safari-tooling.py', runs)
        self.assertIn('scripts/test-safari-acceptance.py --prepare-hosted-safari --output acceptance-artifacts/safari', runs)
        tooling = [step for step in job['steps'] if 'scripts/test-safari-tooling.py' in step.get('run', '')]
        self.assertEqual(len(tooling), 1)
        self.assertNotIn('if', tooling[0])
        acceptance = [step for step in job['steps'] if 'scripts/test-safari-acceptance.py' in step.get('run', '')]
        diagnostic = [step for step in job['steps'] if 'scripts/diagnose-safari-canvas.py' in step.get('run', '')]
        self.assertEqual(len(acceptance), 1)
        self.assertEqual(len(diagnostic), 1)
        self.assertEqual(acceptance[0]['if'], '${{ inputs.canvas_diagnostic != true }}')
        self.assertEqual(diagnostic[0]['if'], '${{ inputs.canvas_diagnostic == true }}')
        self.assertEqual(acceptance[0]['run'], 'python3 scripts/test-safari-acceptance.py --prepare-hosted-safari --output acceptance-artifacts/safari')
        self.assertEqual(diagnostic[0]['run'].strip().splitlines(), [
            'python3 scripts/test-safari-canvas-diagnostic.py',
            'python3 scripts/diagnose-safari-canvas.py --prepare-hosted-safari --output acceptance-artifacts/safari',
        ])
        upload = job['steps'][-1]
        self.assertEqual(upload['if'], '${{ always() }}')
        self.assertEqual(upload['uses'], './.github/actions/upload-acceptance-artifact')
        self.assertEqual(upload['with']['name'], "safari-${{ inputs.runner || 'macos-15' }}-${{ inputs.canvas_diagnostic && 'canvas-diagnostic' || 'observation' }}")
        self.assertEqual(upload['with']['path'], 'acceptance-artifacts/safari/')
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertEqual(upload['with']['retention-days'], '90')

    def test_observation_verdict_rejects_a_weakened_lane_rule(self):
        observation = workflow('safari-macos15-observation.yml')

        def step_of(document):
            return document['jobs']['verdict']['steps'][-1]

        mutations = {
            'lane result masked': lambda document: document['jobs']['safari'].__setitem__('continue-on-error', 'true'),
            'job conditional added': lambda document: document['jobs']['safari'].__setitem__('if', '${{ false }}'),
            'verdict made non-blocking': lambda document: document['jobs']['verdict'].__setitem__('if', '${{ false }}'),
            'verdict detached from the lane': lambda document: document['jobs']['verdict'].__setitem__('needs', []),
            'run permission dropped': lambda document: document['jobs']['verdict'].__setitem__('permissions', {'contents': 'read'}),
            'token dropped': lambda document: step_of(document)['env'].pop('GITHUB_TOKEN'),
            'lane name dropped': lambda document: step_of(document)['env'].pop('REQUIRED_LANES'),
            'script swapped for a no-op': lambda document: step_of(document).__setitem__('run', 'true'),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                document = copy.deepcopy(observation)
                mutate(document)
                with self.assertRaises(AssertionError):
                    assert_observation_verdict(document)
        jobs = workflow('platform-acceptance.yml')['jobs']
        browser = jobs['browser']['env']
        native = jobs['native-browser']['env']
        self.assertEqual(native['FIREFOX_RENDERER_VISIBILITY'], "${{ matrix.renderer_visibility || 'unmasked' }}")
        self.assertEqual(browser['FIREFOX_WEBGL_BACKEND'],
                         "${{ matrix.os == 'macos-15' && matrix.engine == 'firefox' && (matrix.playwright == '1.63.0' || matrix.playwright == '1.64.0') && 'angle' || 'default' }}")
        self.assertEqual(browser['FIREFOX_COMPOSITOR_BACKEND'],
                         "${{ startsWith(matrix.os, 'macos-') && matrix.engine == 'firefox' && matrix.playwright == '1.62.1' && 'software' || 'default' }}")
        self.assertEqual(browser['FIREFOX_GPU_PROCESS'],
                         "${{ startsWith(matrix.os, 'macos-') && matrix.engine == 'firefox' && matrix.playwright == '1.62.1' && 'disabled' || 'default' }}")
        self.assertEqual(native['FIREFOX_WEBGL_BACKEND'],
                         "${{ matrix.os == 'macos-15' && matrix.product == 'firefox' && matrix.version == '158.0' && 'angle' || 'default' }}")
        self.assertEqual(native['FIREFOX_COMPOSITOR_BACKEND'],
                         "${{ startsWith(matrix.os, 'macos-') && (matrix.product == 'waterfox' || (matrix.product == 'firefox' && matrix.version == '153.5.0esr')) && 'software' || 'default' }}")
        self.assertEqual(native['FIREFOX_GPU_PROCESS'],
                         "${{ startsWith(matrix.os, 'macos-') && (matrix.product == 'waterfox' || (matrix.product == 'firefox' && matrix.version == '153.5.0esr')) && 'disabled' || 'default' }}")

    def test_chromium_backend_uses_hosted_metal_only_on_macos(self):
        browser = workflow('platform-acceptance.yml')['jobs']['browser']['env']
        self.assertEqual(browser['CHROMIUM_ANGLE_BACKEND'],
                         "${{ matrix.os == 'macos-15' && matrix.engine == 'chromium' && 'metal' || 'swiftshader' }}")

    def test_every_browser_lane_preserves_failure_evidence(self):
        jobs = workflow('platform-acceptance.yml')['jobs']
        for name in ('browser', 'native-browser', 'safari'):
            with self.subTest(job=name):
                upload = next(step for step in jobs[name]['steps'] if step.get('uses') == './.github/actions/upload-acceptance-artifact')
                self.assertEqual(upload['if'], '${{ always() }}')
                self.assertEqual(upload['with']['if-no-files-found'], 'error')
                self.assertEqual(upload['with']['retention-days'], '90')
                if name != 'safari':
                    self.assertIn('${{ matrix.os }}', upload['with']['name'])
                    self.assertIn('${{ matrix.id }}', upload['with']['name'])


if __name__ == '__main__':
    unittest.main()
