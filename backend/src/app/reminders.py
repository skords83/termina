"""Relative DISPLAY alarms supported by calendar apps (minutes before DTSTART)."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from icalendar import Alarm

BERLIN = ZoneInfo("Europe/Berlin")


def is_managed_alarm(component) -> bool:
    trigger = component.get("TRIGGER")
    return (component.name == "VALARM" and str(component.get("ACTION", "")) == "DISPLAY"
            and trigger is not None and isinstance(trigger.dt, timedelta)
            and trigger.params.get("RELATED", "START") == "START"
            and trigger.dt.total_seconds() <= 0 and trigger.dt.total_seconds() % 60 == 0)


def read_reminders(component) -> list[int]:
    return sorted({int(-alarm["TRIGGER"].dt.total_seconds() // 60)
                   for alarm in component.subcomponents if is_managed_alarm(alarm)})


def read_feed_reminders(component, start: datetime | None, end: datetime | None) -> list[int]:
    """Alarms of a read-only source, also with absolute or end-related triggers.

    Only for sources Termina never writes back to: on writable events these
    alarms stay untouched in the original data (see `is_managed_alarm`).
    `start`/`end` are naive Berlin wall-clock times as stored in the DB.
    Alarms after the start cannot be expressed as "minutes before" and are left out.
    """
    minutes = set(read_reminders(component))
    for alarm in component.walk("VALARM"):
        trigger = alarm.get("TRIGGER")
        if start is None or trigger is None or str(alarm.get("ACTION", "")).upper() != "DISPLAY":
            continue
        begins = _instant(start)
        if isinstance(trigger.dt, timedelta):
            if str(trigger.params.get("RELATED", "START")).upper() != "END":
                continue
            fires = _instant(end or start) + trigger.dt
        elif isinstance(trigger.dt, datetime) and "RRULE" not in component:
            # An absolute trigger fires once, not before every occurrence of a series.
            fires = _instant(trigger.dt)
        else:
            continue
        before = (begins - fires).total_seconds()
        if before >= 0 and before % 60 == 0:
            minutes.add(int(before // 60))
    return sorted(minutes)


def _instant(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=BERLIN)).astimezone(timezone.utc)


def set_reminders(component, minutes: list[int]) -> None:
    component.subcomponents = [alarm for alarm in component.subcomponents if not is_managed_alarm(alarm)]
    for value in sorted(set(minutes)):
        alarm = Alarm()
        alarm.add("ACTION", "DISPLAY")
        alarm.add("DESCRIPTION", str(component.get("SUMMARY", "Termin")))
        alarm.add("TRIGGER", -timedelta(minutes=value))
        component.add_component(alarm)


def copy_alarms(source, target) -> None:
    if source is not None:
        for component in source.subcomponents:
            if component.name == "VALARM":
                target.add_component(deepcopy(component))
