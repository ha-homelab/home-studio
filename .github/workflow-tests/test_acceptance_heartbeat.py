"""Keep the nightly acceptance matrix starting, and start it when it does not.

`platform-acceptance.yml` validates the full tier on a schedule. A scheduler gap
skips that run entirely, and a run that never starts cannot fail, so the missing
nightly would otherwise stay invisible. The scheduler also starts runs late:
the recorded nightly run started 8h47m after its slot. `acceptance-heartbeat.yml`
therefore judges the newest due slot with a 12-hour delay allowance: the morning
pass starts the full tier when the previous slot has no run, and the afternoon
pass fails when today's slot still has none. These tests pin that policy, the
two commands, the reads and the dispatch behavior behind them, including the
check that a slot whose full run already started gets no second dispatch, and the
guard that keeps the late scheduled run from expanding its own matrix.
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
WORKFLOWS = ROOT / '.github/workflows'
HEARTBEAT = 'acceptance-heartbeat.yml'
ACCEPTANCE = 'platform-acceptance.yml'
CHECKOUT = re.compile(r'\Aactions/checkout@[0-9a-f]{40}\Z')

spec = importlib.util.spec_from_file_location(
    'check_acceptance_schedule', SCRIPTS / 'check-acceptance-schedule.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

MORNING = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
AFTERNOON = datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)
YESTERDAY_SLOT = datetime(2026, 12, 4, 3, 17, tzinfo=timezone.utc)
TODAY_SLOT = datetime(2026, 12, 5, 3, 17, tzinfo=timezone.utc)
FULL_TITLE = 'Cross-platform acceptance (full) for abc123'
CORE_TITLE = 'Cross-platform acceptance for abc123'


class Frozen(datetime):
    """Give one command a fixed clock so its exit status cannot drift."""

    moment = MORNING

    @classmethod
    def now(cls, tz=None):
        return cls.moment if tz else cls.moment.replace(tzinfo=None)


def frozen(moment):
    return type('FrozenAt', (Frozen,), {'moment': moment})


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def assert_guards_follow_the_schedule(heartbeat):
    """Each job must fire on the cron that runs its own pass.

    The conditions are rebuilt from the heartbeat's own schedule: a moved cron
    with an untouched guard leaves that job permanently switched off, because
    `github.event.schedule` never matches the old string.
    """
    crons = [entry['cron'] for entry in heartbeat['on']['schedule']]
    assert len(crons) == 2, crons
    jobs = heartbeat['jobs']
    assert list(jobs) == ['catch-up', 'daily'], list(jobs)
    for name, cron in zip(('catch-up', 'daily'), crons):
        expected = ("github.event_name == 'workflow_dispatch' || "
                    f"github.event.schedule == '{cron}'")
        assert jobs[name].get('if') == expected, (name, jobs[name].get('if'), expected)
    return crons


def assert_slot_follows_the_cron(heartbeat, acceptance):
    """Both heartbeat commands judge the slot the acceptance cron schedules.

    The slot is derived from that cron, and the script default must agree, so a
    schedule change cannot leave the heartbeat (or the script) on the old time.
    """
    crons = acceptance['on']['schedule']
    assert len(crons) == 1, crons
    minute, hour, day, month, weekday = crons[0]['cron'].split()
    assert (day, month, weekday) == ('*', '*', '*'), crons[0]
    slot = f'{int(hour):02d}:{int(minute):02d}'
    assert checker.DEFAULT_SLOT == slot, (checker.DEFAULT_SLOT, slot)
    for name, job in heartbeat['jobs'].items():
        run = job['steps'][1]['run']
        assert f'--slot {slot}' in run, (name, run)
        assert f'--grace-hours {checker.DEFAULT_GRACE_HOURS}' in run, (name, run)
    return slot


def stamp(now, hours_ago):
    return (now - timedelta(hours=hours_ago)).isoformat().replace('+00:00', 'Z')


def recorded(now, hours_ago, identifier=1, event='schedule', title=FULL_TITLE,
             status='completed', conclusion='success'):
    return {'id': identifier, 'event': event, 'created_at': stamp(now, hours_ago),
            'name': 'Cross-platform acceptance', 'display_title': title,
            'status': status, 'conclusion': conclusion,
            'html_url': f'https://github.com/o/r/actions/runs/{identifier}'}


def api_error(status=502):
    return urllib.error.HTTPError('https://api.github.com', status, 'Bad Gateway', {}, None)


class Opener:
    """Serve recorded responses and capture the requests that were made."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request.full_url)
        return io.BytesIO(json.dumps(self.pages.pop(0)).encode())


class Flaky:
    """Raise the recorded failures in order, then serve the recorded responses."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.attempts = 0

    def __call__(self, request, timeout):
        self.attempts += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())


class Recorder:
    """Capture a dispatch request and answer it, or raise the recorded failure."""

    def __init__(self, outcome=None):
        self.requests = []
        self.outcome = outcome

    def __call__(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return io.BytesIO(b'')


class HeartbeatWorkflowTests(unittest.TestCase):
    def document(self):
        return workflow(HEARTBEAT)

    def test_the_heartbeat_checks_two_daily_slots_and_dispatch(self):
        document = self.document()
        self.assertEqual(set(document['on']), {'schedule', 'workflow_dispatch'})
        self.assertEqual(document['on']['schedule'],
                         [{'cron': '43 5 * * *'}, {'cron': '0 16 * * *'}])
        self.assertEqual(document['on']['workflow_dispatch'], {})

    def test_the_heartbeat_can_only_read_actions_and_contents(self):
        self.assertEqual(self.document()['permissions'],
                         {'contents': 'read', 'actions': 'read'})

    def test_only_the_catch_up_job_may_write_actions(self):
        jobs = self.document()['jobs']
        self.assertEqual(jobs['catch-up']['permissions'],
                         {'contents': 'read', 'actions': 'write'})
        self.assertNotIn('permissions', jobs['daily'])

    def test_each_slot_runs_its_own_job(self):
        jobs = self.document()['jobs']
        self.assertEqual(set(jobs), {'catch-up', 'daily'})
        self.assertEqual(assert_guards_follow_the_schedule(self.document()),
                         ['43 5 * * *', '0 16 * * *'])
        for name in ('catch-up', 'daily'):
            job = jobs[name]
            self.assertEqual(job['runs-on'], 'ubuntu-24.04')
            self.assertEqual(job['timeout-minutes'], '5')
            for key in ('continue-on-error', 'strategy', 'needs'):
                self.assertNotIn(key, job)

    def test_a_schedule_change_moves_each_job_guard(self):
        heartbeat = self.document()
        assert_guards_follow_the_schedule(heartbeat)
        for schedule in (
                [{'cron': '0 4 * * *'}, {'cron': '0 16 * * *'}],
                [{'cron': '43 5 * * *'}, {'cron': '30 15 * * *'}],
                [{'cron': '0 16 * * *'}, {'cron': '43 5 * * *'}],
                [{'cron': '43 5 * * *'}, {'cron': '0 16 * * *'},
                 {'cron': '0 22 * * *'}]):
            with self.subTest(schedule=schedule):
                moved = copy.deepcopy(heartbeat)
                moved['on']['schedule'] = schedule
                with self.assertRaises(AssertionError):
                    assert_guards_follow_the_schedule(moved)

    def test_the_checks_cannot_be_skipped_or_softened(self):
        jobs = self.document()['jobs']
        expected = {
            'catch-up': ('python3 scripts/check-acceptance-schedule.py '
                         '--dispatch-missing --slot 03:17 --grace-hours 12'),
            'daily': ('python3 scripts/check-acceptance-schedule.py '
                      '--slot 03:17 --grace-hours 12'),
        }
        for name, command in expected.items():
            steps = jobs[name]['steps']
            self.assertEqual(len(steps), 2, name)
            checkout, check = steps
            self.assertRegex(checkout['uses'], CHECKOUT)
            self.assertEqual(checkout['with'], {'persist-credentials': 'false'})
            self.assertEqual(check['env'], {'GITHUB_TOKEN': '${{ github.token }}'})
            self.assertEqual(check['run'], command)
            for step in steps:
                for key in ('if', 'continue-on-error'):
                    self.assertNotIn(key, step, name)

    def test_the_heartbeat_reuses_the_acceptance_checkout_pin(self):
        def digests(document):
            return {step['uses'].rsplit('@', 1)[-1] for job in document['jobs'].values()
                    for step in job.get('steps', [])
                    if step.get('uses', '').startswith('actions/checkout@')}

        heartbeat = digests(self.document())
        self.assertEqual(heartbeat, digests(workflow(ACCEPTANCE)))
        self.assertEqual(len(heartbeat), 1)

    def test_the_workflow_and_the_script_agree_on_the_slot_and_delay(self):
        self.assertTrue((WORKFLOWS / checker.WORKFLOW).exists(), checker.WORKFLOW)
        self.assertEqual(checker.WORKFLOW, ACCEPTANCE)
        slot = assert_slot_follows_the_cron(self.document(), workflow(ACCEPTANCE))
        self.assertEqual(slot, '03:17')
        self.assertEqual(checker.DEFAULT_GRACE_HOURS, 12)

    def test_a_schedule_change_moves_every_command_that_judges_the_slot(self):
        acceptance = workflow(ACCEPTANCE)
        heartbeat = self.document()
        assert_slot_follows_the_cron(heartbeat, acceptance)
        moved = copy.deepcopy(acceptance)
        moved['on']['schedule'] = [{'cron': '0 4 * * *'}]
        with self.assertRaises(AssertionError):
            assert_slot_follows_the_cron(heartbeat, moved)
        stale = copy.deepcopy(heartbeat)
        stale['jobs']['daily']['steps'][1]['run'] = stale['jobs']['daily']['steps'][1][
            'run'].replace('--slot 03:17', '--slot 04:00')
        with self.assertRaises(AssertionError):
            assert_slot_follows_the_cron(stale, acceptance)

    def test_the_run_name_marks_the_full_tier_the_catch_up_looks_for(self):
        run_name = workflow(ACCEPTANCE)['run-name']
        self.assertIn("inputs.tier || 'full'", run_name)
        self.assertIn("' (full)'", run_name)
        self.assertEqual(checker.FULL_MARK, '(full)')


class AcceptanceSlotTests(unittest.TestCase):
    def test_the_morning_check_judges_yesterdays_slot(self):
        self.assertEqual(checker.due_slot(MORNING), YESTERDAY_SLOT)

    def test_todays_slot_is_not_due_inside_the_delay_allowance(self):
        self.assertEqual(checker.due_slot(datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)),
                         YESTERDAY_SLOT)

    def test_todays_slot_is_due_once_the_allowance_is_spent(self):
        self.assertEqual(checker.due_slot(datetime(2026, 12, 5, 15, 17, tzinfo=timezone.utc)),
                         TODAY_SLOT)

    def test_the_afternoon_check_judges_todays_slot(self):
        self.assertEqual(checker.due_slot(AFTERNOON), TODAY_SLOT)

    def test_an_on_time_run_passes(self):
        recent, message = checker.check([recorded(MORNING, 17.9)], MORNING)
        self.assertTrue(recent)
        self.assertIn('Scheduled acceptance run 1 started 17.9 hours ago', message)
        self.assertIn(YESTERDAY_SLOT.isoformat(), message)

    def test_a_late_run_still_counts_for_its_slot(self):
        recent, _ = checker.check([recorded(MORNING, 8.7)], MORNING)
        self.assertTrue(recent)

    def test_a_run_before_the_due_slot_fails(self):
        recent, message = checker.check([recorded(MORNING, 26.8)], MORNING)
        self.assertFalse(recent)
        self.assertTrue(message.startswith('::error::'), message)
        self.assertIn(YESTERDAY_SLOT.isoformat(), message)
        self.assertIn('26.8 hours ago', message)
        self.assertIn('12 hours late', message)

    def test_the_afternoon_check_fails_when_todays_slot_has_no_run(self):
        recent, message = checker.check([recorded(AFTERNOON, 27.9)], AFTERNOON)
        self.assertFalse(recent)
        self.assertIn(TODAY_SLOT.isoformat(), message)

    def test_the_afternoon_check_passes_when_todays_slot_started_late(self):
        recent, _ = checker.check([recorded(AFTERNOON, 3.9)], AFTERNOON)
        self.assertTrue(recent)

    def test_no_scheduled_run_at_all_fails(self):
        recent, message = checker.check([], MORNING)
        self.assertFalse(recent)
        self.assertIn('No scheduled run of platform-acceptance.yml', message)

    def test_runs_of_other_events_do_not_count(self):
        recent, message = checker.check([recorded(MORNING, 1, event='workflow_dispatch')],
                                        MORNING)
        self.assertFalse(recent)
        self.assertIn('No scheduled run', message)

    def test_the_newest_scheduled_run_decides(self):
        runs = [recorded(MORNING, 70, identifier=1), recorded(MORNING, 8, identifier=2),
                recorded(MORNING, 60, identifier=3)]
        recent, message = checker.check(runs, MORNING)
        self.assertTrue(recent)
        self.assertIn('run 2', message)

    def test_an_invalid_slot_is_reported(self):
        with self.assertRaises(ValueError):
            checker.due_slot(MORNING, 'not-a-time')

    def test_the_read_asks_only_for_scheduled_runs(self):
        opener = Opener([{'workflow_runs': [recorded(MORNING, 1)]}])
        runs = checker.scheduled_runs('owner/repo', 'token', opener)
        self.assertEqual(opener.requests,
                         ['https://api.github.com/repos/owner/repo/actions/workflows/'
                          'platform-acceptance.yml/runs?event=schedule&per_page=20'])
        self.assertEqual(len(runs), 1)

    def test_a_temporary_read_failure_is_retried(self):
        opener = Flaky([api_error(503), {'workflow_runs': [recorded(MORNING, 1)]}])
        runs = checker.read_runs('owner/repo', 'token', opener, timeout=120, interval=0,
                                 clock=iter([0, 1]).__next__, sleep=lambda _: None)
        self.assertEqual(len(runs), 1)
        self.assertEqual(opener.attempts, 2)

    def test_a_refused_read_is_not_retried(self):
        opener = Flaky([api_error(403), {'workflow_runs': [recorded(MORNING, 1)]}])
        with self.assertRaises(urllib.error.HTTPError):
            checker.read_runs('owner/repo', 'token', opener, timeout=120, interval=0,
                              clock=iter([0, 1]).__next__, sleep=lambda _: None)
        self.assertEqual(opener.attempts, 1)


class DuplicateDispatchTests(unittest.TestCase):
    """A slot whose full run already started must not get another matrix."""

    def test_a_previous_catch_up_covers_the_slot(self):
        runs = [recorded(MORNING, 0.1, identifier=7, event='workflow_dispatch')]
        self.assertEqual([run['id'] for run in checker.full_runs(runs, YESTERDAY_SLOT)], [7])

    def test_a_manual_full_run_covers_the_slot(self):
        runs = [recorded(MORNING, 3, identifier=8, event='workflow_dispatch')]
        self.assertEqual([run['id'] for run in checker.full_runs(runs, YESTERDAY_SLOT)], [8])

    def test_a_scheduled_run_covers_the_slot(self):
        runs = [recorded(MORNING, 2, identifier=9)]
        self.assertEqual([run['id'] for run in checker.full_runs(runs, YESTERDAY_SLOT)], [9])

    def test_a_full_run_before_the_slot_does_not_cover_it(self):
        runs = [recorded(MORNING, 27, identifier=10)]
        self.assertEqual(checker.full_runs(runs, YESTERDAY_SLOT), [])

    def test_a_core_run_does_not_cover_the_slot(self):
        runs = [recorded(MORNING, 2, identifier=11, event='workflow_dispatch',
                         title=CORE_TITLE)]
        self.assertEqual(checker.full_runs(runs, YESTERDAY_SLOT), [])

    def test_a_run_without_a_creation_time_fails_closed(self):
        with self.assertRaises(ValueError):
            checker.full_runs([{'id': 12, 'name': FULL_TITLE}], YESTERDAY_SLOT)

    def test_the_protection_read_is_not_filtered_by_event(self):
        opener = Opener([{'workflow_runs': []}])
        checker.runs_since('owner/repo', 'token', YESTERDAY_SLOT, opener)
        self.assertEqual(opener.requests,
                         ['https://api.github.com/repos/owner/repo/actions/workflows/'
                          'platform-acceptance.yml/runs'
                          '?created=%3E%3D2026-12-04T03%3A17%3A00Z&per_page=100'])


class SlotGuardTests(unittest.TestCase):
    """A slot gets one full matrix, so the run that arrives later stands down."""

    def test_the_current_slot_is_the_newest_one_that_started(self):
        self.assertEqual(checker.current_slot(MORNING), TODAY_SLOT)
        self.assertEqual(checker.current_slot(AFTERNOON), TODAY_SLOT)
        self.assertEqual(checker.current_slot(
            datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)), YESTERDAY_SLOT)
        self.assertEqual(checker.current_slot(
            datetime(2026, 12, 6, 0, 30, tzinfo=timezone.utc)), TODAY_SLOT)

    def test_a_running_full_run_covers_the_slot(self):
        self.assertTrue(checker.claims_slot(
            recorded(MORNING, 0.2, status='in_progress', conclusion=None), TODAY_SLOT))

    def test_a_successful_full_run_covers_the_slot(self):
        self.assertTrue(checker.claims_slot(recorded(MORNING, 2), TODAY_SLOT))

    def test_a_run_that_gave_no_result_leaves_the_slot_to_the_next_one(self):
        for conclusion in ('failure', 'cancelled', 'timed_out', 'startup_failure'):
            with self.subTest(conclusion=conclusion):
                self.assertFalse(checker.claims_slot(
                    recorded(MORNING, 2, conclusion=conclusion), TODAY_SLOT))

    def test_a_core_run_never_covers_the_slot(self):
        self.assertFalse(checker.claims_slot(
            recorded(MORNING, 2, title=CORE_TITLE), TODAY_SLOT))

    def test_a_full_run_before_the_slot_does_not_cover_it(self):
        self.assertFalse(checker.claims_slot(recorded(MORNING, 27), TODAY_SLOT))

    def test_a_run_without_a_creation_time_fails_closed(self):
        with self.assertRaises(ValueError):
            checker.claims_slot({'id': 13, 'name': FULL_TITLE, 'status': 'completed'},
                                TODAY_SLOT)

    def test_only_an_older_run_can_claim_the_slot(self):
        runs = [recorded(MORNING, 2, identifier=41), recorded(MORNING, 1, identifier=42)]
        self.assertEqual([run['id'] for run in checker.covering_runs(runs, TODAY_SLOT, 42)],
                         [41])
        self.assertEqual(checker.covering_runs(runs, TODAY_SLOT, 41), [])


class DispatchTests(unittest.TestCase):
    def test_the_catch_up_starts_the_full_tier_for_the_commit(self):
        recorder = Recorder()
        checker.dispatch('owner/repo', 'token', 'abc123', 'main', opener=recorder)
        self.assertEqual(len(recorder.requests), 1)
        request = recorder.requests[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.full_url,
                         'https://api.github.com/repos/owner/repo/actions/workflows/'
                         'platform-acceptance.yml/dispatches')
        self.assertEqual(json.loads(request.data),
                         {'ref': 'main', 'inputs': {'commit': 'abc123', 'tier': 'full'}})

    def test_a_dispatch_failure_is_not_retried(self):
        recorder = Recorder(api_error(403))
        with self.assertRaises(urllib.error.HTTPError):
            checker.dispatch('owner/repo', 'token', 'abc123', opener=recorder)
        self.assertEqual(len(recorder.requests), 1)


class CommandTests(unittest.TestCase):
    def run_main(self, runs=None, error=None, argv=None, moment=MORNING,
                 dispatch=None, reads=None):
        output = io.StringIO()
        dispatcher = dispatch if dispatch is not None else unittest.mock.MagicMock()
        reader = (unittest.mock.MagicMock(side_effect=reads) if reads is not None
                  else unittest.mock.MagicMock(return_value=runs or [],
                                               side_effect=error))
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token',
                                                   'GITHUB_SHA': 'deadbeef'}), \
                unittest.mock.patch.object(checker, 'datetime', frozen(moment)), \
                unittest.mock.patch.object(checker, 'read_runs', reader), \
                unittest.mock.patch.object(checker, 'dispatch', dispatcher), \
                contextlib.redirect_stdout(output):
            result = checker.main(['--repository', 'owner/repo'] + (argv or []))
        return result, output.getvalue(), dispatcher

    def test_the_command_fails_closed_without_identity(self):
        identity = {name: value for name, value in os.environ.items()
                    if name not in {'GITHUB_REPOSITORY', 'GITHUB_TOKEN'}}
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                contextlib.redirect_stdout(output):
            self.assertEqual(checker.main([]), 1)
        self.assertIn('GITHUB_REPOSITORY and GITHUB_TOKEN are required', output.getvalue())

    def test_the_morning_check_passes_with_a_recorded_run(self):
        result, output, dispatcher = self.run_main(runs=[recorded(MORNING, 1)],
                                                   argv=['--dispatch-missing'])
        self.assertEqual(result, 0)
        self.assertIn('Scheduled acceptance run 1 started 1.0 hours ago', output)
        dispatcher.assert_not_called()

    def test_the_morning_check_starts_a_missed_nightly(self):
        result, output, dispatcher = self.run_main(runs=[recorded(MORNING, 50)],
                                                   argv=['--dispatch-missing'])
        self.assertEqual(result, 0)
        self.assertIn('::warning::', output)
        self.assertIn('Started the full acceptance tier for deadbeef on main', output)
        dispatcher.assert_called_once_with('owner/repo', 'token', 'deadbeef', 'main')

    def test_a_refused_catch_up_fails_the_heartbeat(self):
        dispatcher = unittest.mock.MagicMock(side_effect=api_error(403))
        result, output, _ = self.run_main(runs=[recorded(MORNING, 50)],
                                          argv=['--dispatch-missing'],
                                          dispatch=dispatcher)
        self.assertEqual(result, 1)
        self.assertIn('Cannot start the missed acceptance run', output)

    def test_the_afternoon_check_fails_when_todays_slot_has_no_run(self):
        result, output, dispatcher = self.run_main(runs=[recorded(AFTERNOON, 27.9)],
                                                   moment=AFTERNOON)
        self.assertEqual(result, 1)
        self.assertIn('::error::', output)
        self.assertIn(TODAY_SLOT.isoformat(), output)
        dispatcher.assert_not_called()

    def test_the_afternoon_check_passes_with_todays_run(self):
        result, output, _ = self.run_main(runs=[recorded(AFTERNOON, 3.9)],
                                          moment=AFTERNOON)
        self.assertEqual(result, 0)
        self.assertIn(TODAY_SLOT.isoformat(), output)

    def test_the_dispatch_mode_requires_a_commit(self):
        env = {name: value for name, value in os.environ.items()
               if name != 'GITHUB_SHA'}
        env['GITHUB_TOKEN'] = 'token'
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(checker, 'datetime', frozen(MORNING)), \
                unittest.mock.patch.object(checker, 'read_runs', return_value=[]), \
                contextlib.redirect_stdout(output):
            result = checker.main(['--repository', 'owner/repo', '--dispatch-missing'])
        self.assertEqual(result, 1)
        self.assertIn('A commit is required', output.getvalue())

    def test_a_read_that_never_answered_fails_closed(self):
        result, output, _ = self.run_main(error=api_error(403),
                                          argv=['--dispatch-missing'])
        self.assertEqual(result, 1)
        self.assertIn('Cannot read the scheduled acceptance runs', output)
        self.assertIn('403', output)

    def test_a_previous_catch_up_stops_a_second_dispatch(self):
        result, output, dispatcher = self.run_main(
            argv=['--dispatch-missing'],
            reads=[[recorded(MORNING, 50)],
                   [recorded(MORNING, 0.1, identifier=7, event='workflow_dispatch')]])
        self.assertEqual(result, 0)
        self.assertIn('already has a full acceptance run', output)
        self.assertIn(YESTERDAY_SLOT.isoformat(), output)
        dispatcher.assert_not_called()

    def test_a_manual_core_run_still_allows_the_catch_up(self):
        result, output, dispatcher = self.run_main(
            argv=['--dispatch-missing'],
            reads=[[recorded(MORNING, 50)],
                   [recorded(MORNING, 2, event='workflow_dispatch', title=CORE_TITLE)]])
        self.assertEqual(result, 0)
        self.assertIn('Started the full acceptance tier for deadbeef on main', output)
        dispatcher.assert_called_once_with('owner/repo', 'token', 'deadbeef', 'main')

    def test_an_unreadable_full_run_read_fails_without_dispatching(self):
        result, output, dispatcher = self.run_main(
            argv=['--dispatch-missing'],
            reads=[[recorded(MORNING, 50)], api_error(503)])
        self.assertEqual(result, 1)
        self.assertIn('Cannot read the acceptance runs started for the', output)
        dispatcher.assert_not_called()

    def test_the_protection_read_starts_at_the_due_slot(self):
        reader = unittest.mock.MagicMock(
            side_effect=[[recorded(MORNING, 50)], []])
        dispatcher = unittest.mock.MagicMock()
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token',
                                                   'GITHUB_SHA': 'deadbeef'}), \
                unittest.mock.patch.object(checker, 'datetime', frozen(MORNING)), \
                unittest.mock.patch.object(checker, 'read_runs', reader), \
                unittest.mock.patch.object(checker, 'dispatch', dispatcher), \
                contextlib.redirect_stdout(output):
            self.assertEqual(checker.main(['--repository', 'owner/repo',
                                           '--dispatch-missing']), 0)
        self.assertEqual(reader.call_args_list[1].kwargs['fetch'].keywords['since'],
                         YESTERDAY_SLOT)
        dispatcher.assert_called_once()

    def guard_output(self, reads, argv=(), moment=MORNING):
        """Run the slot guard and return its exit status, log and step output."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output'
            result, output, _ = self.run_main(
                reads=reads, moment=moment,
                argv=['--slot-covered', '--run-id', '500', '--output', str(path), *argv])
            written = path.read_text(encoding='utf-8') if path.exists() else ''
        return result, output, written

    def test_a_slot_another_full_run_started_starts_no_matrix(self):
        result, output, written = self.guard_output(
            [[recorded(MORNING, 2, identifier=41, status='in_progress', conclusion=None)]])
        self.assertEqual(result, 0)
        self.assertIn('already has a full acceptance run', output)
        self.assertIn(TODAY_SLOT.isoformat(), output)
        self.assertEqual(written, 'start=false\n')

    def test_a_slot_without_a_full_run_starts_its_matrix(self):
        result, output, written = self.guard_output([[]])
        self.assertEqual(result, 0)
        self.assertIn('has no full acceptance run yet', output)
        self.assertEqual(written, 'start=true\n')

    def test_a_failed_full_run_does_not_stop_the_matrix(self):
        result, _output, written = self.guard_output(
            [[recorded(MORNING, 2, identifier=41, conclusion='failure')]])
        self.assertEqual(result, 0)
        self.assertEqual(written, 'start=true\n')

    def test_a_run_never_counts_itself(self):
        result, _output, written = self.guard_output(
            [[recorded(MORNING, 0.1, identifier=500)]])
        self.assertEqual(result, 0)
        self.assertEqual(written, 'start=true\n')

    def test_an_unreadable_slot_fails_closed(self):
        result, output, written = self.guard_output([api_error(503)])
        self.assertEqual(result, 1)
        self.assertIn('Cannot read the acceptance runs started for the', output)
        self.assertEqual(written, '')

    def test_the_guard_reads_since_its_own_slot(self):
        reader = unittest.mock.MagicMock(return_value=[])
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token',
                                                       'GITHUB_SHA': 'deadbeef'}), \
                    unittest.mock.patch.object(checker, 'datetime', frozen(MORNING)), \
                    unittest.mock.patch.object(checker, 'read_runs', reader), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(checker.main([
                    '--repository', 'owner/repo', '--slot-covered', '--run-id', '500',
                    '--output', str(Path(directory) / 'output')]), 0)
        self.assertEqual(reader.call_args.kwargs['fetch'].keywords['since'], TODAY_SLOT)

    def test_the_core_tier_never_reads_or_stands_down(self):
        reader = unittest.mock.MagicMock()
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output'
            with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token',
                                                       'GITHUB_SHA': 'deadbeef'}), \
                    unittest.mock.patch.object(checker, 'datetime', frozen(MORNING)), \
                    unittest.mock.patch.object(checker, 'read_runs', reader), \
                    contextlib.redirect_stdout(output):
                result = checker.main([
                    '--repository', 'owner/repo', '--slot-covered', '--tier', 'core',
                    '--run-id', '500', '--output', str(path)])
            written = path.read_text(encoding='utf-8')
        self.assertEqual(result, 0)
        self.assertEqual(written, 'start=true\n')
        reader.assert_not_called()

    def test_the_guard_requires_the_run_it_answers_for(self):
        identity = {name: value for name, value in os.environ.items()
                    if name != 'GITHUB_RUN_ID'}
        identity['GITHUB_TOKEN'] = 'token'
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output'
            with unittest.mock.patch.dict(os.environ, identity, clear=True), \
                    unittest.mock.patch.object(checker, 'datetime', frozen(MORNING)), \
                    unittest.mock.patch.object(checker, 'read_runs',
                                               unittest.mock.MagicMock(return_value=[])), \
                    contextlib.redirect_stdout(output):
                result = checker.main(['--repository', 'owner/repo', '--slot-covered',
                                       '--output', str(path)])
            written = path.read_text(encoding='utf-8') if path.exists() else ''
        self.assertEqual(result, 1)
        self.assertIn('--run-id is required', output.getvalue())
        self.assertEqual(written, '')

    def test_the_afternoon_check_reads_only_the_scheduled_runs(self):
        reader = unittest.mock.MagicMock(return_value=[recorded(AFTERNOON, 3.9)])
        output = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'token',
                                                   'GITHUB_SHA': 'deadbeef'}), \
                unittest.mock.patch.object(checker, 'datetime', frozen(AFTERNOON)), \
                unittest.mock.patch.object(checker, 'read_runs', reader), \
                contextlib.redirect_stdout(output):
            self.assertEqual(checker.main(['--repository', 'owner/repo']), 0)
        self.assertEqual(reader.call_args, unittest.mock.call('owner/repo', 'token'))

    def test_an_invalid_slot_fails_closed(self):
        result, output, _ = self.run_main(runs=[recorded(MORNING, 1)],
                                          argv=['--slot', 'midnight'])
        self.assertEqual(result, 1)
        self.assertIn('Cannot evaluate the scheduled acceptance runs', output)


if __name__ == '__main__':
    unittest.main()
