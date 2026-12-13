"""Keep the documented acceptance sizes and budgets tied to the code.

`docs/platform-acceptance.md` is the only place a reader can check what the
gate requires: how many lanes each tier has, how long a dispatch may be retried,
how long a run may take to appear and how long the gate waits for lane results.
Every number here is derived from the scripts and `package.yml` and then looked
up in the document, so changing a budget or the inventory without updating the
sentence fails the contract job instead of leaving the document wrong.
"""

import ast
import importlib.util
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
DOCUMENT = ROOT / 'docs/platform-acceptance.md'
WORKFLOWS = ROOT / '.github/workflows'
# The document spells budgets up to twelve out in words.
SPELLED = {1: 'one', 2: 'two', 3: 'three', 4: 'four', 5: 'five', 6: 'six',
           7: 'seven', 8: 'eight', 9: 'nine', 10: 'ten', 11: 'eleven', 12: 'twelve'}


def documented():
    """The document with its line wrapping removed."""
    return re.sub(r'\s+', ' ', DOCUMENT.read_text(encoding='utf-8'))


def spelled(value):
    """Write a small budget the way the document spells it."""
    return SPELLED.get(value, str(value))


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def cli_defaults(script):
    """The numeric default each option declares in the script itself."""
    tree = ast.parse((SCRIPTS / script).read_text(encoding='utf-8'))
    defaults = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'add_argument'):
            continue
        option = next((argument.value[2:] for argument in node.args
                       if isinstance(argument, ast.Constant)
                       and isinstance(argument.value, str)
                       and argument.value.startswith('--')), None)
        value = next((keyword.value for keyword in node.keywords
                      if keyword.arg == 'default'), None)
        if option and isinstance(value, ast.Constant) and isinstance(value.value, int):
            defaults[option] = value.value
    return defaults


def acceptance_capacity():
    """Load the verdict script so the contract reads the required inventory."""
    spec = importlib.util.spec_from_file_location('acceptance_capacity_doc',
                                                  SCRIPTS / 'acceptance-capacity.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def retention_days():
    """The artifact retention each acceptance workflow declares."""
    declared = {}
    for name in ('platform-acceptance.yml', 'safari-macos15-observation.yml'):
        values = set()
        for job in workflow(name)['jobs'].values():
            for step in job.get('steps') or []:
                retention = (step.get('with') or {}).get('retention-days')
                if retention is not None:
                    values.add(retention)
        declared[name] = values
    return declared


def gate_runs(document, script):
    """Every `run:` line of `package.yml` that calls one acceptance script."""
    return [step['run'] for job in document['jobs'].values()
            for step in job.get('steps', [])
            if script in step.get('run', '')]


def option(run, name):
    """The integer value one `run:` line passes to an option."""
    match = re.search(rf'--{name} (\d+)', run)
    assert match is not None, f'{name} is missing from {run!r}'
    return int(match.group(1))


class AcceptanceDocumentationTests(unittest.TestCase):
    def test_documented_tier_sizes_match_the_required_inventory(self):
        capacity = acceptance_capacity()
        core = len(capacity.required_lanes(tier='core'))
        full = len(capacity.required_lanes(tier='full'))
        text = documented()
        for phrase in (f'**{core} executions**',
                       f'**{full}-execution** inventory',
                       f'**{full} acceptance executions**',
                       f"full tier's {full} lanes",
                       f'the same {core} core names, or the same {full} names'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_documented_dispatch_and_wait_budgets_match_the_scripts(self):
        start = cli_defaults('start-acceptance-run.py')
        text = documented()
        appear = start['timeout'] // 60
        self.assertEqual(appear * 60, start['timeout'], 'the run wait is documented in whole minutes')
        for phrase in (f'{spelled(appear)} minutes to appear',
                       f'{spelled(appear)} minutes it has to find the run',
                       f'every {spelled(start["retry-interval"])} seconds within a '
                       f'{spelled(start["dispatch-timeout"] // 60)}-minute budget'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertEqual(start['dispatch-timeout'] % 60, 0,
                         'the dispatch budget is documented in whole minutes')

    def test_documented_gate_budget_matches_the_package_workflow(self):
        runs = gate_runs(workflow('package.yml'), 'acceptance-capacity.py')
        self.assertEqual(len(runs), 1, runs)
        wait = option(runs[0], 'wait-timeout')
        self.assertEqual(wait % 60, 0, 'the gate budget is documented in whole minutes')
        text = documented()
        for phrase in (f'waits up to {spelled(wait // 60)} minutes',
                       f'the {spelled(wait // 60)}-minute budget'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_documented_artifact_retention_matches_the_workflows(self):
        declared = retention_days()
        for name, values in declared.items():
            with self.subTest(workflow=name):
                self.assertEqual(len(values), 1, f'{name} retention values: {sorted(values)}')
        days = {value for values in declared.values() for value in values}
        self.assertEqual(len(days), 1, f'the workflows disagree on artifact retention: {sorted(days)}')
        days = days.pop()
        self.assertTrue(days.isdigit(), f'retention is not a day count: {days!r}')
        text = documented()
        for phrase in (f'artifact for {days} days',
                       f'keeps it for {days} days'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_documented_nightly_schedule_matches_the_workflow(self):
        schedule = workflow('platform-acceptance.yml')['on']['schedule']
        self.assertEqual(len(schedule), 1, schedule)
        self.assertIn(f"`{schedule[0]['cron']}`", documented())


if __name__ == '__main__':
    unittest.main()
