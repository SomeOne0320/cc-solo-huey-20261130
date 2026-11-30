import datetime
import os
import time
import unittest

from huey import crontab
from huey.api import MemoryHuey
from huey.api import PeriodicTask
from huey.consumer import Scheduler
from huey.exceptions import InvalidTimezone
from huey.tests.base import BaseTestCase
from huey.utils import get_timezone
from huey.utils import localtime_in
from huey.utils import normalize_time


try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9.
    ZoneInfo = None


UTC = datetime.timezone.utc
TOKYO = 'Asia/Tokyo'
NEW_YORK = 'America/New_York'


def utc(*args):
    """Naive UTC timestamp, matching the scheduler's default (utc=True)."""
    return datetime.datetime(*args)


@unittest.skipIf(ZoneInfo is None, 'zoneinfo is required')
class TestTimezoneHelpers(unittest.TestCase):
    def test_get_timezone(self):
        self.assertIsNone(get_timezone(None))
        self.assertIsInstance(get_timezone(TOKYO), ZoneInfo)
        tz = datetime.timezone.utc
        self.assertIs(get_timezone(tz), tz)

    def test_get_timezone_invalid(self):
        with self.assertRaises(InvalidTimezone) as ctx:
            get_timezone('Not/A_Timezone')
        # InvalidTimezone is a ValueError, for backwards compatibility.
        self.assertIsInstance(ctx.exception, ValueError)

        with self.assertRaises(ValueError):
            get_timezone(123)

    def test_localtime_in(self):
        # 2026-11-30 00:00 UTC is 09:00 in Tokyo.
        local, fold = localtime_in(utc(2026, 11, 30, 0, 0), ZoneInfo(TOKYO))
        self.assertEqual(local, datetime.datetime(2026, 11, 30, 9, 0))
        self.assertEqual(fold, 0)

        # ... and 19:00 on the previous day in New York.
        local, fold = localtime_in(utc(2026, 11, 30, 0, 0),
                                   ZoneInfo(NEW_YORK))
        self.assertEqual(local, datetime.datetime(2026, 11, 29, 19, 0))
        self.assertEqual(fold, 0)

    def test_localtime_in_fold(self):
        ny = ZoneInfo(NEW_YORK)
        # First occurrence of 1:30am (EDT, fold=0).
        local, fold = localtime_in(utc(2026, 11, 1, 5, 30), ny)
        self.assertEqual(local, datetime.datetime(2026, 11, 1, 1, 30))
        self.assertEqual(fold, 0)
        # Second occurrence of 1:30am (EST, fold=1).
        local, fold = localtime_in(utc(2026, 11, 1, 6, 30), ny)
        self.assertEqual(local, datetime.datetime(2026, 11, 1, 1, 30))
        self.assertEqual(fold, 1)


class TestTimezonePeriodicTask(BaseTestCase):
    def get_huey(self):
        # Pin the instance to UTC so the tests are independent of the host's
        # local timezone.
        return MemoryHuey(utc=True)

    def test_periodic_task_timezone_attribute(self):
        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=TOKYO)
        def tokyo_task():
            pass

        self.assertIsInstance(tokyo_task.task_class().timezone, ZoneInfo)
        self.assertEqual(str(tokyo_task.task_class().timezone), TOKYO)

    def test_periodic_task_no_timezone(self):
        @self.huey.periodic_task(crontab(minute='0'))
        def plain_task():
            pass

        self.assertIsNone(plain_task.task_class().timezone)

    def test_invalid_timezone_at_registration(self):
        with self.assertRaises(InvalidTimezone):
            @self.huey.periodic_task(crontab(minute='0'),
                                     timezone='Nowhere/Invalid')
            def bad_task():
                pass

        # The task was not registered.
        self.assertEqual(self.huey._registry.periodic_tasks, [])

    def test_invalid_timezone_raised_before_decorating(self):
        # The timezone is validated by the decorator factory itself, so the
        # error surfaces even before a function is passed in.
        with self.assertRaises(InvalidTimezone):
            self.huey.periodic_task(crontab(minute='0'), timezone='nope')

    def test_timezone_accepts_tzinfo_instance(self):
        tz = ZoneInfo(TOKYO)

        @self.huey.periodic_task(crontab(minute='0', hour='9'), timezone=tz)
        def tokyo_task():
            pass

        self.assertIs(tokyo_task.task_class().timezone, tz)

    def test_two_regions_same_instant(self):
        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=TOKYO)
        def tokyo_handoff():
            pass

        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=NEW_YORK)
        def new_york_handoff():
            pass

        def names_at(timestamp):
            return [t.name for t in self.huey.read_periodic(timestamp)]

        # 09:00 New York (EST, UTC-5) == 14:00 UTC, and 09:00 Tokyo == 00:00
        # UTC. At 00:00 UTC it is still 19:00 the previous day in New York.
        self.assertEqual(names_at(utc(2026, 11, 30, 14, 0)),
                         ['new_york_handoff'])
        self.assertEqual(names_at(utc(2026, 11, 30, 0, 0)),
                         ['tokyo_handoff'])

    def test_same_instant_different_local_dates(self):
        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=TOKYO)
        def tokyo_daily():
            pass

        @self.huey.periodic_task(crontab(minute='0', hour='21'),
                                 timezone=NEW_YORK)
        def new_york_daily():
            pass

        # The same UTC instant yields different local dates in each region.
        # 2026-12-01 00:00 UTC is 09:00 on Dec-01 in Tokyo (matches), but
        # 19:00 on Nov-30 in New York (no match). 2026-12-01 02:00 UTC is
        # 11:00 Dec-01 in Tokyo (no match) but 21:00 on Nov-30 in New York
        # (matches) -- different local dates at the same instant.
        self.assertEqual(
            [t.name for t in self.huey.read_periodic(utc(2026, 12, 1, 0, 0))],
            ['tokyo_daily'])
        self.assertEqual(
            [t.name for t in self.huey.read_periodic(utc(2026, 12, 1, 2, 0))],
            ['new_york_daily'])

    def test_spring_forward_skipped_minute(self):
        # US DST begins 2026-03-08 at 02:00 local (EST -> EDT). The local
        # minutes 02:00-02:59 do not exist and must not be "caught up".
        @self.huey.periodic_task(crontab(minute='30', hour='*'),
                                 timezone=NEW_YORK)
        def every_half_hour():
            pass

        def names_at(timestamp):
            return [t.name for t in self.huey.read_periodic(timestamp)]

        # 01:30 EST == 06:30 UTC.
        self.assertEqual(names_at(utc(2026, 3, 8, 6, 30)), ['every_half_hour'])
        # 02:30 does not exist. 03:30 EDT == 07:30 UTC.
        self.assertEqual(names_at(utc(2026, 3, 8, 7, 30)), ['every_half_hour'])
        # There is no UTC instant whose New York local time is 02:30, so no
        # additional enqueue happens on the skip.
        ts = utc(2026, 3, 8, 6, 0)
        while ts <= utc(2026, 3, 8, 8, 0):
            local = localtime_in(ts, ZoneInfo(NEW_YORK))[0]
            if local.hour == 2:
                self.assertEqual(names_at(ts), [], ts)
            ts += datetime.timedelta(minutes=1)

    def test_spring_forward_skipped_hour_task(self):
        # A task scheduled inside the skipped hour (02:00-02:59 local) simply
        # does not run that day: no "catch-up" fires it at 03:00.
        @self.huey.periodic_task(crontab(minute='30', hour='2'),
                                 timezone=NEW_YORK)
        def inside_gap():
            pass

        def names_at(timestamp):
            return [t.name for t in self.huey.read_periodic(timestamp)]

        # Scan the whole skipped window in one-minute steps, 01:00-04:00 local.
        ts = utc(2026, 3, 8, 6, 0)  # 01:00 EST.
        end = utc(2026, 3, 8, 8, 0)  # 04:00 EDT.
        matches = []
        while ts <= end:
            if names_at(ts):
                matches.append(ts)
            ts += datetime.timedelta(minutes=1)
        self.assertEqual(matches, [])

    def test_fall_back_ambiguous_time_enqueued_once(self):
        # US DST ends 2026-11-01 at 02:00 local (EDT -> EST). The local time
        # 01:00-01:59 occurs twice. Only the first occurrence fires.
        @self.huey.periodic_task(crontab(minute='30', hour='1'),
                                 timezone=NEW_YORK)
        def nightly():
            pass

        def names_at(timestamp):
            return [t.name for t in self.huey.read_periodic(timestamp)]

        # First 01:30 (EDT) == 05:30 UTC -> runs.
        self.assertEqual(names_at(utc(2026, 11, 1, 5, 30)), ['nightly'])
        # Second 01:30 (EST) == 06:30 UTC -> skipped (already ran).
        self.assertEqual(names_at(utc(2026, 11, 1, 6, 30)), [])
        # The rule only matches 01:30, so 01:31 is not a match either way.
        self.assertEqual(names_at(utc(2026, 11, 1, 6, 31)), [])

    def test_fall_back_all_minutes_once(self):
        @self.huey.periodic_task(crontab(minute='*', hour='1'),
                                 timezone=NEW_YORK)
        def every_minute():
            pass

        def names_at(timestamp):
            return [t.name for t in self.huey.read_periodic(timestamp)]

        # Every minute of the first 01:00-01:59 hour (EDT) fires.
        for minute in range(60):
            ts = utc(2026, 11, 1, 5, minute)
            self.assertEqual(names_at(ts), ['every_minute'], ts)
        # And none of the repeated hour (EST) fires again.
        for minute in range(60):
            ts = utc(2026, 11, 1, 6, minute)
            self.assertEqual(names_at(ts), [], ts)
        # 02:00 EST == 07:00 UTC; cron only matches hour=1, so no fire.
        self.assertEqual(names_at(utc(2026, 11, 1, 7, 0)), [])

    def test_timezone_with_utc_false_instance(self):
        self.huey.utc = False
        os_tz = os.environ.get('TZ')
        os.environ['TZ'] = 'UTC'
        time.tzset()
        self.addCleanup(self._restore_tz, os_tz)

        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=TOKYO)
        def tokyo_task():
            pass

        # Timestamps on a utc=False instance are local time (here UTC).
        names = [t.name for t in self.huey.read_periodic(
            datetime.datetime(2026, 11, 30, 0, 0))]
        self.assertEqual(names, ['tokyo_task'])

    def _restore_tz(self, os_tz):
        if os_tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = os_tz
        time.tzset()

    def test_validator_still_gets_naive_datetime(self):
        seen = []

        def validate(timestamp):
            seen.append(timestamp)
            return True

        @self.huey.periodic_task(validate, timezone=TOKYO)
        def custom():
            pass

        self.huey.read_periodic(utc(2026, 11, 30, 0, 0))
        self.assertEqual(seen, [datetime.datetime(2026, 11, 30, 9, 0)])
        self.assertIsNone(seen[0].tzinfo)

    def test_validator_not_called_for_ambiguous_time(self):
        seen = []

        def validate(timestamp):
            seen.append(timestamp)
            return True

        @self.huey.periodic_task(validate, timezone=NEW_YORK)
        def custom():
            pass

        # First 01:30 local (EDT) -> custom rule sees it.
        self.huey.read_periodic(utc(2026, 11, 1, 5, 30))
        self.assertEqual(seen, [datetime.datetime(2026, 11, 1, 1, 30)])
        # Second 01:30 local (EST) -> suppressed without consulting the rule.
        self.huey.read_periodic(utc(2026, 11, 1, 6, 30))
        self.assertEqual(len(seen), 1)

    def test_read_periodic_defaults_to_now(self):
        @self.huey.periodic_task(crontab(minute='*'), timezone=TOKYO)
        def every_minute():
            pass

        # No timestamp: uses the instance clock, still applies the timezone.
        self.assertEqual([t.name for t in self.huey.read_periodic()],
                         ['every_minute'])

    def test_periodic_task_retries_use_wall_clock(self):
        # Retries / delayed tasks are unaffected: only the periodic validator
        # is timezone-aware.
        @self.huey.periodic_task(crontab(minute='0'), timezone=TOKYO,
                                 retries=2, retry_delay=60)
        def task():
            pass

        self.assertEqual(task.task_class.default_retries, 2)
        self.assertEqual(task.task_class.default_retry_delay, 60)

    def test_delayed_task_eta_unaffected(self):
        @self.huey.task()
        def delayed(n):
            return n

        eta = datetime.datetime(2026, 11, 30, 12, 0)
        task = delayed.s(1, eta=eta)
        # A periodic task's timezone does not change how a delayed task's eta
        # is normalized for the instance.
        self.assertEqual(task.eta, normalize_time(eta=eta, utc=self.huey.utc))

    def test_periodic_task_is_periodic(self):
        @self.huey.periodic_task(crontab(minute='0'), timezone=TOKYO)
        def task():
            pass

        self.assertTrue(issubclass(task.task_class, PeriodicTask))
        self.assertEqual(
            [t.name for t in self.huey._registry.periodic_tasks], ['task'])


@unittest.skipIf(ZoneInfo is None, 'zoneinfo is required')
class TestTimezoneScheduler(BaseTestCase):
    # Drive the real Scheduler with an injected "now" timestamp so the whole
    # enqueue path is exercised against a fixed clock on one machine.
    def get_huey(self):
        return MemoryHuey(utc=True)

    def setUp(self):
        super(TestTimezoneScheduler, self).setUp()
        self.scheduler = Scheduler(
            self.huey, stop_flag=_NullStopFlag(), interval=1, periodic=True)
        # Prevent the scheduler's internal monotonic-clock bookkeeping from
        # skipping our (simulated) iterations.
        self.scheduler._next_loop = time.monotonic() + 3600
        self.scheduler.sleep_for_interval = lambda *a: None

        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=TOKYO, name='tokyo_handoff')
        def tokyo_handoff():
            pass

        @self.huey.periodic_task(crontab(minute='0', hour='9'),
                                 timezone=NEW_YORK, name='new_york_handoff')
        def new_york_handoff():
            pass

    def run_scheduler_at(self, timestamp):
        self.scheduler.enqueue_periodic_tasks(timestamp)
        return [t.name for t in self.huey.pending()]

    def drain(self):
        out = []
        while True:
            task = self.huey.dequeue()
            if task is None:
                return out
            out.append(task.name)

    def test_scheduler_enqueues_regions_at_local_nine(self):
        # Tokyo 09:00 == 00:00 UTC; New York 09:00 == 14:00 UTC (EST).
        self.assertEqual(self.run_scheduler_at(utc(2026, 11, 30, 0, 0)),
                         ['tokyo_handoff'])
        self.assertEqual(self.drain(), ['tokyo_handoff'])
        self.assertEqual(self.run_scheduler_at(utc(2026, 11, 30, 14, 0)),
                         ['new_york_handoff'])
        self.assertEqual(self.drain(), ['new_york_handoff'])

    def test_scheduler_spring_forward(self):
        # New York 09:00 local is 14:00 UTC in winter, but 13:00 UTC once DST
        # is in effect. The task follows the local clock.
        self.assertEqual(self.run_scheduler_at(utc(2026, 3, 7, 14, 0)),
                         ['new_york_handoff'])
        self.drain()
        self.assertEqual(self.run_scheduler_at(utc(2026, 3, 8, 14, 0)), [])
        self.assertEqual(self.run_scheduler_at(utc(2026, 3, 9, 13, 0)),
                         ['new_york_handoff'])

    def test_scheduler_fall_back_once(self):
        # On the day DST ends, 09:00 local occurs once (EST, 14:00 UTC).
        # The ambiguous hour is 01:00-01:59, which this rule does not use.
        self.assertEqual(self.run_scheduler_at(utc(2026, 11, 1, 14, 0)),
                         ['new_york_handoff'])
        self.drain()
        self.assertEqual(self.run_scheduler_at(utc(2026, 11, 1, 15, 0)), [])


class _NullStopFlag(object):
    def wait(self, timeout=None):
        return False

    def is_set(self):
        return False

    def set(self):
        pass
