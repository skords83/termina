"""Civil dates for RFC 5545 DATE properties. DTEND is already exclusive."""
from datetime import date, datetime, timedelta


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
