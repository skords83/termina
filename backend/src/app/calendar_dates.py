"""Civil dates for RFC 5545 DATE properties. DTEND is already exclusive."""
from datetime import date, datetime, time, timedelta

from icalendar import Calendar
from icalendar.prop import vDDDLists, vDDDTypes


def parse_calendar(data: str | bytes) -> Calendar:
    """Parse iCalendar data so that VALUE=DATE always yields `date` values.

    RFC 5545 (3.2.19) forbids TZID on DATE properties, but some publishers send
    `DTSTART;TZID=Europe/Berlin;VALUE=DATE:20270112`. icalendar turns that into
    a timezone-aware midnight, which is indistinguishable from a timed event.
    The declared value type wins here; the meaningless TZID is dropped.
    """
    calendar = Calendar.from_ical(data)
    for component in calendar.walk("VEVENT"):
        for key in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            prop = component.get(key)
            if isinstance(prop, vDDDTypes) and _is_mistyped_date(prop, prop.dt):
                component[key] = _with_params(vDDDTypes(prop.dt.date()), prop)
        for key in ("EXDATE", "RDATE"):
            entries = component.get(key)
            if entries is None:
                continue
            fixed = [
                _with_params(vDDDLists([item.dt.date() for item in entry.dts]), entry)
                if isinstance(entry, vDDDLists) and all(_is_mistyped_date(entry, item.dt) for item in entry.dts)
                else entry
                for entry in (entries if isinstance(entries, list) else [entries])
            ]
            component[key] = fixed if isinstance(entries, list) else fixed[0]
    return calendar


def _is_mistyped_date(prop, value) -> bool:
    return (str(prop.params.get("VALUE", "")).upper() == "DATE"
            and isinstance(value, datetime) and value.time() == time.min)


def _with_params(new, old):
    for key, value in old.params.items():
        if key.upper() not in ("TZID", "VALUE"):
            new.params[key] = value
    new.params["VALUE"] = "DATE"
    return new


def civil_date(value: date) -> date:
    return value.date() if isinstance(value, datetime) else value


def day_span(start: date, end: date | None) -> tuple[date, date]:
    first = civil_date(start)
    last = civil_date(end) if end else first
    return first, last if last > first else first + timedelta(days=1)


def date_until(rule):
    """Older Termina forms supplied T235959Z even for DATE recurrences."""
    if rule and rule.get("UNTIL"):
        rule["UNTIL"] = [civil_date(value) for value in rule["UNTIL"]]
    return rule
