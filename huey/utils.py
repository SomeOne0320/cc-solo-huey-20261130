from collections import namedtuple
import calendar
import contextlib
import datetime
import os
import sys
import threading
import time
import warnings

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    from zoneinfo import ZoneInfo
    from zoneinfo import ZoneInfoNotFoundError
except ImportError:  # Python < 3.9.
    ZoneInfo = ZoneInfoNotFoundError = None

from huey.exceptions import InvalidTimezone


if sys.version_info < (3, 12):
    utcnow = datetime.datetime.utcnow
else:
    def utcnow():
        return (datetime.datetime
                .now(datetime.timezone.utc)
                .replace(tzinfo=None))


Error = namedtuple('Error', ('metadata',))


class _Skipped(object):
    def __repr__(self):
        return 'SKIPPED'
    def __reduce__(self):
        return 'SKIPPED'

SKIPPED = _Skipped()

ChordConfig = namedtuple('ChordConfig', ('cid', 'size', 'idx', 'callback'))


def load_class(s):
    path, klass = s.rsplit('.', 1)
    __import__(path)
    mod = sys.modules[path]
    return getattr(mod, klass)


def is_naive(dt):
    """
    Determines if a given datetime.datetime is naive.
    The concept is defined in Python's docs:
    http://docs.python.org/library/datetime.html#datetime.tzinfo
    Assuming value.tzinfo is either None or a proper datetime.tzinfo,
    value.utcoffset() implements the appropriate logic.
    """
    return dt.utcoffset() is None


def make_naive(dt):
    """
    Makes an aware datetime.datetime naive in local time zone.
    """
    tt = dt.utctimetuple()
    ts = calendar.timegm(tt)
    local_tt = time.localtime(ts)
    return datetime.datetime(*local_tt[:6])


def aware_to_utc(dt):
    """
    Converts an aware datetime.datetime in UTC time zone.
    """
    return dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def local_to_utc(dt):
    """
    Converts a naive local datetime.datetime in UTC time zone.
    """
    return datetime.datetime(*time.gmtime(time.mktime(dt.timetuple()))[:6])


def get_timezone(timezone):
    """
    Resolve ``timezone`` to a :py:class:`datetime.tzinfo` instance.

    Accepts ``None`` (returns ``None``), a ``tzinfo`` instance, or an IANA
    timezone name such as ``'America/New_York'``. Invalid names raise
    :py:class:`InvalidTimezone` (a ``ValueError`` subclass).
    """
    if timezone is None:
        return None
    elif isinstance(timezone, str):
        if ZoneInfo is None:
            raise InvalidTimezone(
                'zoneinfo is not available in this Python version.')
        try:
            return ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise InvalidTimezone('Invalid timezone: %r' % timezone)
    elif isinstance(timezone, datetime.tzinfo):
        return timezone
    raise InvalidTimezone('Invalid timezone: %r' % (timezone,))


def localtime_in(timestamp, timezone, utc=True):
    """
    Convert a naive Huey timestamp into the local wall-clock time of
    ``timezone``.

    Huey timestamps are naive. When ``utc=True`` they represent UTC, otherwise
    they represent the local time of the machine running the consumer. The
    result is a naive :py:class:`datetime.datetime` whose fields reflect the
    local date and time in ``timezone``. Returns a ``(datetime, fold)`` tuple;
    ``fold`` is ``1`` for the second occurrence of an ambiguous local time
    (i.e. when the clocks are turned back and the same wall-clock time is seen
    twice).
    """
    if timestamp.tzinfo is not None:
        aware = timestamp
    elif utc:
        aware = timestamp.replace(tzinfo=datetime.timezone.utc)
    else:
        # Attach the local timezone of this machine. The ``fold`` attribute is
        # meaningful here, since a naive local timestamp during a backward DST
        # transition is ambiguous.
        aware = timestamp.astimezone()

    local = aware.astimezone(timezone)
    return local.replace(tzinfo=None), local.fold


def normalize_expire_time(expires, utc=True):
    if isinstance(expires, datetime.datetime):
        return normalize_time(eta=expires, utc=utc)
    return normalize_time(delay=expires, utc=utc)


def normalize_time(eta=None, delay=None, utc=True):
    if (delay is None) == (eta is None):
        raise ValueError('Specify either an eta (datetime) or delay (seconds)')
    elif delay is not None:
        method = (utc and utcnow or
                  datetime.datetime.now)
        if not isinstance(delay, datetime.timedelta):
            delay = datetime.timedelta(seconds=delay)
        return method() + delay
    elif not isinstance(eta, datetime.datetime):
        raise ValueError('eta must be a datetime instance')
    else:
        has_tz = not is_naive(eta)
        if utc:
            if not has_tz:
                eta = local_to_utc(eta)
            else:
                eta = aware_to_utc(eta)
        elif has_tz:
            # Convert TZ-aware into naive localtime.
            eta = make_naive(eta)
        return eta


def encode(s):
    if isinstance(s, bytes):
        return s
    elif isinstance(s, str):
        return s.encode('utf8')
    elif s is not None:
        return str(s).encode('utf8')


class FileLock(object):
    def __init__(self, filename):
        if fcntl is None:
            warnings.warn('FileLock not supported on this platform. Please '
                          'use a different storage implementation.')
        self.filename = filename
        # Each thread flocks its own fd. A shared fd is clobbered under
        # thread contention, leaking the flock and deadlocking every process.
        self._local = threading.local()

        dirname = os.path.dirname(filename)
        if not os.path.exists(dirname):
            os.makedirs(dirname)

    def acquire(self):
        flags = os.O_CREAT | os.O_TRUNC | os.O_RDWR
        self._local.fd = fd = os.open(self.filename, flags)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)

    def release(self):
        fd = getattr(self._local, 'fd', None)
        if fd is not None:
            self._local.fd = None
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


@contextlib.contextmanager
def noop_context():
    yield
