"""External feeds whose DATE properties carry a TZID (e.g. municipal waste calendars)."""
import io
from datetime import date, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import events as events_api
from app.auth.dependencies import get_current_user
from app.caldav import sync, write
from app.calendar_dates import parse_calendar
from app.db import session as db_session
from app.db.models import Base, Calendar, Event, EventOverride, User
from app.ics import build_export_calendar, parse_ics_preview, split_ics_for_import

FEED = "https://feed.test/waste.ics"
DAY = timedelta(days=1)
D = ";TZID=Europe/Berlin;VALUE=DATE:"
ALARM = ("BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:x", "TRIGGER:-PT360M", "END:VALARM")


def vevent(*lines, uid="tree"):
    return ["BEGIN:VEVENT", f"UID:{uid}", "SUMMARY:Abfuhr", *lines, "END:VEVENT"]


def ics(*events):
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *(l for e in events for l in e), "END:VCALENDAR", ""])


@pytest.fixture
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.fixture(params=["feed", "subscribed"])
def pull(request, db, monkeypatch):
    """Runs one sync of `text` through either external calendar path."""
    def run(text, tag="t1"):
        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(text.encode()))
        if request.param == "feed":
            assert sync._sync_ics_feed(db, {"url": FEED, "name": "Abfuhr"})
        else:
            assert sync._sync_subscribed_calendar(db, {
                "url": FEED, "name": "Abfuhr", "color": None, "ctag": tag, "source_url": FEED})
        db.expire_all()
        return db.query(Event).order_by(Event.start).all()
    return run


def api(db, first, last):
    app = FastAPI()
    app.include_router(events_api.router, prefix="/api")
    app.dependency_overrides[events_api.get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=1, email="a@test", display_name="A", password_hash="", role="admin")
    response = TestClient(app).get("/api/events", params={"from": first, "to": last})
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("lines,start,end", [
    ((f"DTSTART{D}20270112", f"DTEND{D}20270113"), (2027, 1, 12), (2027, 1, 13)),
    ((f"DTSTART{D}20270112", f"DTEND{D}20270115"), (2027, 1, 12), (2027, 1, 15)),
    ((f"DTSTART{D}20270112",), (2027, 1, 12), (2027, 1, 13)),
    ((f"DTSTART{D}20270112", f"DTEND{D}20270112"), (2027, 1, 12), (2027, 1, 13)),
    ((f"DTSTART{D}20270112", "DURATION:P2D"), (2027, 1, 12), (2027, 1, 14)),
    ((f"DTSTART{D}20270328", f"DTEND{D}20270329"), (2027, 3, 28), (2027, 3, 29)),
    ((f"DTSTART{D}20271031", f"DTEND{D}20271101"), (2027, 10, 31), (2027, 11, 1)),
    (("DTSTART;VALUE=DATE;TZID=America/New_York:20270112", "DTEND;VALUE=DATE;TZID=America/New_York:20270113"),
     (2027, 1, 12), (2027, 1, 13)),
    (("DTSTART;VALUE=DATE:20270112", "DTEND;VALUE=DATE:20270113"), (2027, 1, 12), (2027, 1, 13)),
])
def test_external_date_events_are_all_day(db, pull, lines, start, end):
    [event] = pull(ics(vevent(*lines)))
    assert event.all_day
    assert (event.start, event.end) == (datetime(*start), datetime(*end))
    [row] = api(db, "2027-01-01T00:00:00", "2028-01-01T00:00:00")
    assert row["all_day"] is True
    assert (row["start"], row["end"]) == (date(*start).isoformat(), date(*end).isoformat())
    # The exclusive end is not an additional day.
    assert api(db, event.end.isoformat(), (event.end + DAY).isoformat()) == []


@pytest.mark.parametrize("first,last", [
    ("20270112T000000", "20270113T000000"),
    ("20270112T220000", "20270113T020000"),
    ("20270112T090000", "20270112T100000"),
])
def test_external_timed_events_stay_timed(db, pull, first, last):
    [event] = pull(ics(vevent(f"DTSTART;TZID=Europe/Berlin:{first}", f"DTEND;TZID=Europe/Berlin:{last}")))
    assert not event.all_day
    assert (event.start, event.end) == (datetime.fromisoformat(first), datetime.fromisoformat(last))
    [row] = api(db, "2027-01-12T00:00:00", "2027-01-13T00:00:00")
    assert row["all_day"] is False and row["start"].endswith("+01:00")


def test_external_series_applies_exceptions(db, pull):
    series = ics(
        vevent(f"DTSTART{D}20270327", f"DTEND{D}20270328", "RRULE:FREQ=DAILY;COUNT=5",
               f"EXDATE{D}20270328", *ALARM),
        vevent(f"RECURRENCE-ID{D}20270329", f"DTSTART{D}20270405", f"DTEND{D}20270407"))
    pull(series)
    rows = api(db, "2027-03-01T00:00:00", "2027-05-01T00:00:00")
    assert sorted((r["start"], r["end"]) for r in rows) == [
        ("2027-03-27", "2027-03-28"), ("2027-03-30", "2027-03-31"),
        ("2027-03-31", "2027-04-01"), ("2027-04-05", "2027-04-07")]
    assert db.query(EventOverride).count() == 2
    # An exception withdrawn at the source disappears here as well.
    pull(ics(vevent(f"DTSTART{D}20270327", f"DTEND{D}20270328", "RRULE:FREQ=DAILY;COUNT=5")), tag="t2")
    assert db.query(EventOverride).count() == 0
    assert len(api(db, "2027-03-01T00:00:00", "2027-05-01T00:00:00")) == 5


def alarm(trigger):
    return ("BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:x", trigger, "END:VALARM")


@pytest.mark.parametrize("trigger,expected", [
    ("TRIGGER:-PT360M", [360]),
    ("TRIGGER;RELATED=END:-P1DT1H", [60]),
    ("TRIGGER;VALUE=DATE-TIME:20270111T170000Z", [360]),  # 18:00 in Berlin
    ("TRIGGER:PT9H", []),  # after the start: not representable as "minutes before"
])
def test_external_reminders(pull, trigger, expected):
    text = ics(vevent(f"DTSTART{D}20270112", f"DTEND{D}20270113", *alarm(trigger)))
    [event] = pull(text)
    assert event.reminders == expected
    [event] = pull(text, tag="t2")
    assert event.reminders == expected


def test_absolute_trigger_is_not_repeated_for_a_series(pull):
    [event] = pull(ics(vevent(f"DTSTART{D}20270112", "RRULE:FREQ=DAILY;COUNT=2",
                              *alarm("TRIGGER;VALUE=DATE-TIME:20270111T170000Z"))))
    assert event.reminders == []


def test_cached_timed_rows_are_corrected_although_the_source_is_unchanged(db, pull):
    import hashlib
    text = ics(vevent(f"DTSTART{D}20270112", f"DTEND{D}20270113", *ALARM))
    # Both tags as stored by the previous release.
    old_tag = hashlib.sha256(text.encode()).hexdigest()[:16]
    db.add(Calendar(id=FEED, name="Abfuhr", color="#123456", ctag=old_tag, read_only=True))
    db.add(Event(uid="tree", remote_uid="tree", calendar_id=FEED, summary="Abfuhr", all_day=False,
                 start=datetime(2027, 1, 12), end=datetime(2027, 1, 13), reminders=[360]))
    db.commit()
    [event] = pull(text, tag=old_tag)
    assert (event.uid, event.all_day, event.reminders) == ("tree", True, [360])
    calendar = db.query(Calendar).one()
    assert calendar.read_only and calendar.color == "#123456"
    # The second run is skipped again.
    event.summary = "marker"
    db.commit()
    assert pull(text, tag=old_tag)[0].summary == "marker"


def test_caldav_rows_are_reread_only_when_dtstart_is_a_date(db, monkeypatch):
    bad = ics(vevent(f"DTSTART{D}20270112", f"DTEND{D}20270113", uid="bad"))
    timed = ics(vevent("DTSTART:20270111T230000Z", "DTEND:20270112T230000Z", uid="timed"),)
    for cal, uid, raw in (("a", "bad", bad), ("b", "timed", timed)):
        db.add(Calendar(id=cal, name=cal, ctag="c"))
        db.add(Event(uid=uid, remote_uid=uid, calendar_id=cal, etag="e", raw_ical=raw, all_day=False,
                     start=datetime(2027, 1, 12), end=datetime(2027, 1, 13)))
    db.commit()
    monkeypatch.setattr(db_session, "engine", db.get_bind())
    db_session.apply_migrations()
    db.expire_all()
    assert db.get(Event, "bad").etag is None and db.get(Calendar, "a").ctag is None
    assert db.get(Event, "timed").etag == "e" and db.get(Calendar, "b").ctag == "c"
    assert sync._upsert_event(db, "a", "e", bad, "a/bad.ics", {}, set())
    db.commit()
    assert db.get(Event, "bad").all_day
    db_session.apply_migrations()
    db.expire_all()
    assert db.get(Event, "bad").etag == "e"


def test_import_and_export_emit_plain_dates():
    data = ics(vevent(f"DTSTART{D}20270112", f"DTEND{D}20270113", "RRULE:FREQ=DAILY;COUNT=3",
                      f"EXDATE{D}20270113"),
               vevent(f"RECURRENCE-ID{D}20270114", f"DTSTART{D}20270120")).encode()
    preview = parse_ics_preview(data)[0]
    assert preview["all_day"] and (preview["start"], preview["end"]) == (date(2027, 1, 12), date(2027, 1, 13))
    [(_, imported)] = split_ics_for_import(data)
    for line in (b"DTSTART;VALUE=DATE:20270112", b"DTEND;VALUE=DATE:20270113", b"EXDATE;VALUE=DATE:20270113",
                 b"RECURRENCE-ID;VALUE=DATE:20270114"):
        assert line + b"\r\n" in imported
    assert b"TZID" not in imported
    event = Event(uid="x", calendar_id="c", summary="x", all_day=True,
                  start=datetime(2027, 1, 12), end=datetime(2027, 1, 13))
    assert b"DTSTART;VALUE=DATE:20270112\r\n" in build_export_calendar([event], {})


def test_moving_a_date_event_with_tzid_keeps_it_all_day():
    cal = parse_calendar(ics(vevent(f"DTSTART{D}20270112", f"DTEND{D}20270113")))
    write._apply_move_all(cal, write._find_master(cal), datetime(2027, 1, 12), datetime(2027, 1, 14), True)
    assert b"DTSTART;VALUE=DATE:20270114\r\n" in cal.to_ical()


def test_unrelated_parameters_survive_normalisation():
    cal = parse_calendar(ics(vevent(f"RECURRENCE-ID;RANGE=THISANDFUTURE{D}20270112", f"DTSTART{D}20270112")))
    prop = cal.walk("VEVENT")[0]["RECURRENCE-ID"]
    assert prop.dt == date(2027, 1, 12)
    assert prop.params["RANGE"] == "THISANDFUTURE" and "TZID" not in prop.params
