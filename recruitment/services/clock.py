"""Time rules: the one place a date-time becomes a calendar date, and when an event counts as
held. The office runs on Manila time, so a date-time is turned into a date only through
`local_day`; a bare `.date()` on an aware date-time gives the UTC date, which is the wrong day
between midnight and 8 a.m. (finding F3). A test fails on any `.date()` call outside this
module. The suite-wide `event_not_held_yet` patch targets this module.
"""

from datetime import datetime, timedelta

from django.utils import timezone

# A date this far from today is almost always a mistyped year (2099, 1990). The forms that
# take a date check it with far_ahead / long_ago, so the typo is caught before notices go out.
A_YEAR = timedelta(days=366)


def local_day(when):
    """The Manila calendar date of an aware date-time."""
    return timezone.localtime(when).date()


def _as_day(day):
    return local_day(day) if isinstance(day, datetime) else day


def far_ahead(day, within=A_YEAR):
    """True for a date (or date-time) more than a year after today."""
    return _as_day(day) > timezone.localdate() + within


def long_ago(day, within=A_YEAR):
    """True for a date (or date-time) more than a year before today."""
    return _as_day(day) < timezone.localdate() - within


def plain_day(day):
    """A date as people write it: December 7, 2026."""
    day = _as_day(day)
    return f"{day:%B} {day.day}, {day.year}"


def far_ahead_message(day):
    return f"Check the year: {plain_day(day)} is more than a year from now."


def long_ago_message(day):
    return f"Check the year: {plain_day(day)} is more than a year ago."


def event_not_held_yet(when):
    """True while a scheduled exam/interview is still in the future (results for it can't be
    finalized yet). One function so both guards, and the test suite, share the rule."""
    return bool(when and when > timezone.now())


def event_held_by(when, day):
    """True when an event scheduled at `when` had taken place by the date `day`."""
    return local_day(when) <= day


def not_held_yet_message(event, when):
    """Why results can't be finalized yet: the exam/interview is still in the future."""
    local = timezone.localtime(when)
    return (
        f"The {event} is scheduled for {local:%B} {local.day}, {local.year} at "
        f"{local:%I:%M %p}".replace(" at 0", " at ")
        + f". Its results can be finalized once it has taken place; you can save them as a draft until then."
    )
