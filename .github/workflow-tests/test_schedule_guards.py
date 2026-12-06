"""A schedule change must move every guard that reads the firing cron.

GitHub passes the cron that started a scheduled run in
`github.event.schedule`, so a job or step that compares it with a copied
literal keeps the old value after the schedule moves: it never matches again
and that job silently stops running. These checks allow the comparison only
against a cron the same workflow schedules, and only when every scheduled cron
still reaches a guard, so moving or dropping a cron without its guard fails
here instead of in a quiet no-op run. The nightly acceptance slot and the
heartbeat commands that judge it are pinned against the acceptance cron in
their own test modules.
"""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'
GUARD = re.compile(r"github\.event\.schedule\s*==\s*'([^']*)'")
HEARTBEAT = 'acceptance-heartbeat.yml'
SCHEDULED = [
    'acceptance-heartbeat.yml',
    'auto-merge.yml',
    'platform-acceptance.yml',
    'release-pipeline.yml',
    'safari-macos15-observation.yml',
]


def workflow(name):
    return yaml.load(  # nosec B506 - BaseLoader subclass without object construction
        (WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def schedule_crons(document):
    """The crons a workflow schedules, or None when it has no schedule."""
    trigger = document.get('on')
    schedule = trigger.get('schedule') if isinstance(trigger, dict) else None
    if not schedule:
        return None
    return [entry['cron'] for entry in schedule]


def condition_texts(document):
    """Every job and step condition, named so a failure points at it."""
    texts = []
    for name, job in (document.get('jobs') or {}).items():
        if isinstance(job.get('if'), str):
            texts.append((name, job['if']))
        for index, step in enumerate(job.get('steps') or []):
            if isinstance(step.get('if'), str):
                texts.append((f'{name}.steps[{index}]', step['if']))
    return texts


def validate_schedule_guards(document):
    """A guard may name only a scheduled cron, and every cron needs a guard.

    A guard on an unscheduled cron can never match, and a scheduled cron that
    no guard names leaves the job it starts behind an unreachable condition,
    which switches that job off for the whole workflow.
    """
    crons = schedule_crons(document) or []
    guarded = []
    for place, condition in condition_texts(document):
        for cron in GUARD.findall(condition):
            assert cron in crons, (place, cron, crons)
            guarded.append(cron)
    if guarded:
        assert set(guarded) == set(crons), (guarded, crons)
    return crons


def dispatch_only(*crons):
    return [f"github.event_name == 'workflow_dispatch' || "
            f"github.event.schedule == '{cron}'" for cron in crons]


def scheduled(crons, conditions):
    return {'on': {'schedule': [{'cron': cron} for cron in crons]},
            'jobs': {f'job-{index}': {'if': condition}
                     for index, condition in enumerate(conditions)}}


class ScheduledWorkflowGuards(unittest.TestCase):
    def scheduled_documents(self):
        documents = {}
        for name in SCHEDULED:
            document = workflow(name)
            self.assertIsNotNone(schedule_crons(document), name)
            documents[name] = document
        return documents

    def test_the_scheduled_inventory_is_the_one_these_checks_cover(self):
        documents = self.scheduled_documents()
        found = sorted(path.name for path in WORKFLOWS.glob('*.yml')
                       if schedule_crons(workflow(path.name)) is not None)
        self.assertEqual(found, sorted(documents))

    def test_every_scheduled_workflow_guards_only_its_own_crons(self):
        for name, document in self.scheduled_documents().items():
            with self.subTest(workflow=name):
                self.assertEqual(validate_schedule_guards(document),
                                 schedule_crons(document))

    def test_the_heartbeat_is_the_only_scheduled_workflow_judging_the_cron(self):
        # The other schedules may move without touching a condition, so a new
        # comparison in one of them has to be reviewed and pinned deliberately.
        judging = {name: validate_schedule_guards(document)
                   for name, document in self.scheduled_documents().items()
                   if any(GUARD.search(condition)
                          for _, condition in condition_texts(document))}
        self.assertEqual(judging, {HEARTBEAT: ['43 5 * * *', '0 16 * * *']})

    def test_a_moved_cron_without_its_guard_is_rejected(self):
        validate_schedule_guards(scheduled(['43 5 * * *'], dispatch_only('43 5 * * *')))
        with self.assertRaises(AssertionError):
            validate_schedule_guards(scheduled(['0 4 * * *'], dispatch_only('43 5 * * *')))

    def test_a_scheduled_cron_without_a_guard_is_rejected(self):
        with self.assertRaises(AssertionError):
            validate_schedule_guards(scheduled(['43 5 * * *', '0 16 * * *'],
                                              dispatch_only('43 5 * * *')))

    def test_a_guard_for_an_unscheduled_cron_is_rejected(self):
        with self.assertRaises(AssertionError):
            validate_schedule_guards(scheduled(['43 5 * * *'],
                                              dispatch_only('43 5 * * *', '0 22 * * *')))

    def test_a_workflow_without_a_schedule_cannot_guard_a_cron(self):
        with self.assertRaises(AssertionError):
            validate_schedule_guards({'jobs': {'job': {'if': dispatch_only('43 5 * * *')[0]}}})
        self.assertEqual(validate_schedule_guards({'jobs': {'job': {'if': 'false'}}}), [])

    def test_a_step_condition_is_judged_like_a_job_condition(self):
        document = {'on': {'schedule': [{'cron': '43 5 * * *'}]},
                    'jobs': {'job': {'steps': [{'if': dispatch_only('0 4 * * *')[0],
                                               'run': 'true'}]}}}
        with self.assertRaises(AssertionError):
            validate_schedule_guards(document)


if __name__ == '__main__':
    unittest.main()
