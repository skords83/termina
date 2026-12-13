from __future__ import annotations

import logging
from datetime import datetime, timedelta, date as date_cls
from typing import Optional, Literal
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_BERLIN = ZoneInfo("Europe/Berlin")


def _dt_to_iso(dt: datetime | None, all_day: bool) -> str | None:
    """Serialisiert ein DB-Datetime als timezone-aware ISO-String.

    All-Day: nur Datum ("YYYY-MM-DD") — kein Uhrzeit-Anteil.
    Timed: Berlin-Offset anfügen ("+02:00"/"+01:00"), damit der Client
    die Zeit korrekt anzeigt, unabhängig von seiner lokalen Timezone.
    """
    if dt is None:
        return None
    if all_day:
        return dt.strftime("%Y-%m-%d")
    return dt.replace(tzinfo=_BERLIN).isoformat()

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from app.calendar_dates import day_span
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Annotated
from sqlalchemy.orm import Session

from app.activity import Change, record, prepare_trash, snapshot
from app.auth import service
from app.auth.dependencies import get_current_user
from app.caldav.write import (
    create_event,
    update_event,
    update_event_future,
    delete_event,
    delete_occurrence,
    delete_future_occurrences,
    move_event,
    move_event_calendar,
    resize_event,
    restore_occurrence,
    ConflictError,
    CalDAVTimeoutError,
)
from app.caldav.sync import run_sync
from app.api.event_shares import _instance_has_drift_preloaded, _naive, _series_has_drift
from app.db.models import Event, EventOverride, EventShare, EventShareInstanceState, User
from app.db.session import get_db

router = APIRouter()


# ── Pydantic-Schemas ──────────────────────────────────────────────────────────

def _to_dt(v: datetime | date_cls) -> datetime:
    """Normalisiert date → datetime(midnight). datetime bleibt unverändert."""
    if isinstance(v, datetime):
        return v
    return datetime(v.year, v.month, v.day, 0, 0, 0)


ReminderMinutes = Annotated[int, Field(ge=0, le=40320)]


def validate_recurrence(value, info):
    if not value:
        return value
    from datetime import timezone
    from dateutil.rrule import rrulestr
    from icalendar import vRecur
    try:
        rule = vRecur.from_ical(value)
        if not rule.get("FREQ"):
            raise ValueError("FREQ fehlt")
        for key in ("INTERVAL", "COUNT"):
            if key in rule and (len(rule[key]) != 1 or int(rule[key][0]) < 1):
                raise ValueError(f"{key} muss positiv sein")
        if "COUNT" in rule and "UNTIL" in rule:
            raise ValueError("COUNT und UNTIL schließen sich aus")
        until = rule.get("UNTIL", [None])[0]
        date_limit = isinstance(until, date_cls) and not isinstance(until, datetime)
        if date_limit and not info.data.get("all_day"):
            raise ValueError("Zeitgebundene Termine benötigen UNTIL mit Uhrzeit")
        rrulestr(value, dtstart=datetime(2000, 1, 1, tzinfo=None if date_limit else timezone.utc))
    except Exception as exc:
        raise ValueError("Ungültige Wiederholungsregel") from exc
    return value


class EventDates(BaseModel):
    start: datetime | date_cls
    end: datetime | date_cls
    all_day: bool = False

    @model_validator(mode="after")
    def normalize_dates(self):
        if self.all_day:
            self.start, self.end = day_span(self.start, self.end)
        return self


class EventCreate(EventDates):
    calendar_id: str
    summary: str
    reminders: list[ReminderMinutes] | None = Field(default=None, max_length=5)
    location: str | None = None
    description: str | None = None
    rrule: str | None = Field(default=None, max_length=2048)
    _valid_rrule = field_validator("rrule")(validate_recurrence)


class EventUpdate(EventDates):
    etag: str | None = None
    summary: str
    reminders: list[ReminderMinutes] | None = Field(default=None, max_length=5)
    location: str | None = None
    description: str | None = None
    rrule: str | None = Field(default=None, max_length=2048)
    _valid_rrule = field_validator("rrule")(validate_recurrence)
    # Nur gesetzt, wenn der Termin in einen anderen Kalender verschoben wird.
    # Nur für nicht-wiederkehrende Termine unterstützt (siehe put_event).
    calendar_id: str | None = None
    # Bei Serien-Edit mit scope="single": recurrence_id der zu ändernden Instanz.
    # Das Backend legt dann einen EventOverride an statt den Master zu ändern.
    recurrence_id: datetime | None = None
    # Bei Serien-Edit mit scope="future": recurrence_id ist der Split-Punkt.
    # Die Serie wird an dieser Stelle per UNTIL getrennt, ein neues Event
    # übernimmt mit den geänderten Feldern ab dort. mode=None ⇒ wie bisher
    # aus recurrence_id ableiten (single vs. all).
    mode: Literal["single", "future", "all"] | None = None


class EventMove(BaseModel):
    mode: Literal["single", "future", "all"]
    etag: str | None = None
    original_start: datetime
    new_start: datetime
    new_end: datetime
    recurrence_id: datetime | None = None


class EventResize(BaseModel):
    mode: Literal["single", "future", "all"]
    etag: str | None = None
    occurrence_start: datetime
    new_end: datetime
    recurrence_id: datetime | None = None


class OccurrenceRestore(BaseModel):
    etag: str | None = None
    recurrence_id: datetime


# ── RRULE-Expansion mit Override-Anwendung ────────────────────────────────────

def _summary_with_age(summary: str | None, birth_year: int | None, occurrence_year: int) -> str | None:
    """Hängt das Alter an, wenn das Event ein Geburtsjahr trägt (z.B. Geburtstage)."""
    if summary is None or birth_year is None:
        return summary
    return f"{summary} ({occurrence_year - birth_year})"


def expand_rrule_event(
    event: Event,
    from_: datetime,
    to: datetime,
    overrides: dict[str, EventOverride] | None = None,
    drift_fn=None,
) -> list[dict]:
    overrides = overrides or {}

    try:
        from dateutil.rrule import rrulestr

        master_start: datetime = event.start
        master_end = event.end or master_start + (timedelta(days=1) if event.all_day else timedelta(hours=1))
        duration: timedelta = master_end - master_start

        rrule_str = event.rrule
        if "DTSTART" not in rrule_str:
            dtstart_str = master_start.strftime("DTSTART:%Y%m%dT%H%M%S\n")
            rrule_str = dtstart_str + rrule_str

        rule = rrulestr(rrule_str, ignoretz=True)
        instances = rule.between(
            from_ - max(duration, timedelta(0)),
            to + timedelta(days=1),
            inc=True,
        )

        # Moved occurrences belong to their actual window, even when the
        # original recurrence date lies outside it. Keep the original identity.
        instances = sorted(set(instances) | {
            ov.recurrence_id for ov in overrides.values()
            if ov.start is not None and ov.start < to
            and (ov.end or ov.start + duration) > from_
        })
        result = []
        for inst in instances:
            inst_key = inst.isoformat()
            override = overrides.get(inst_key)

            if override is not None:
                ov_start = override.start
                ov_end = override.end if override.end is not None else (
                    ov_start + duration if ov_start is not None else None
                )
                if ov_start is None:
                    continue
                if ov_start >= to or (ov_end is not None and ov_end <= from_):
                    continue

                result.append({
                    "uid": event.uid,
                    "calendar_id": event.calendar_id,
                    "summary": _summary_with_age(override.summary or event.summary, event.birth_year, inst.year),
                    "start": _dt_to_iso(ov_start, event.all_day),
                    "end": _dt_to_iso(ov_end, event.all_day),
                    "all_day": event.all_day,
                    "location": override.location if override.location is not None else event.location,
                    "etag": event.etag,
                    "description": override.description if override.description is not None else event.description,
                    "is_recurring": True,
                    "recurrence_id": inst.isoformat(),
                    "rrule": event.rrule,
                    "reminders": override.reminders if override.reminders is not None else (event.reminders or []),
                    "shared_drift": drift_fn(event.uid, inst.isoformat()) if drift_fn else False,
                })
            else:
                inst_start: datetime = inst
                inst_end: datetime = inst + duration
                if inst_start >= to or inst_end <= from_:
                    continue

                result.append({
                    "uid": event.uid,
                    "calendar_id": event.calendar_id,
                    "summary": _summary_with_age(event.summary, event.birth_year, inst.year),
                    "start": _dt_to_iso(inst_start, event.all_day),
                    "end": _dt_to_iso(inst_end, event.all_day),
                    "all_day": event.all_day,
                    "location": event.location,
                    "etag": event.etag,
                    "description": event.description,
                    "is_recurring": True,
                    "recurrence_id": inst.isoformat(),
                    "rrule": event.rrule,
                "reminders": event.reminders or [],
                    "shared_drift": drift_fn(event.uid, inst.isoformat()) if drift_fn else False,
                })

        return result

    except Exception as exc:
        logger.warning(
            "RRULE-Expansion fehlgeschlagen für Event %s (%r): %s — liefere Master-Event als Fallback",
            event.uid,
            event.rrule,
            exc,
        )
        if event.start is not None and event.start < to and (event.end is None or event.end > from_):
            return [{
                "uid": event.uid,
                "calendar_id": event.calendar_id,
                "summary": _summary_with_age(event.summary, event.birth_year, event.start.year),
                "start": _dt_to_iso(event.start, event.all_day),
                "end": _dt_to_iso(event.end, event.all_day),
                "all_day": event.all_day,
                "location": event.location,
                "etag": event.etag,
                "description": event.description,
                "is_recurring": True,
                "recurrence_id": event.start.isoformat() if event.start else None,
                "rrule": event.rrule,
                "reminders": event.reminders or [],
                "shared_drift": drift_fn(event.uid, event.start.isoformat()) if drift_fn and event.start else False,
            }]
        return []


# ── Helpers ──────────────────────────────────────────────────────────────────

def _strip_rrule_str(rrule_str: str, keys_to_remove: set[str]) -> str:
    """Entfernt bestimmte Keys (z.B. UNTIL, COUNT) aus einem RRULE-String."""
    upper = {k.upper() for k in keys_to_remove}
    parts = []
    for p in rrule_str.split(";"):
        if "=" in p:
            key = p.split("=", 1)[0].upper()
            if key in upper:
                continue
        parts.append(p)
    return ";".join(parts)


# ── GET ───────────────────────────────────────────────────────────────────────

@router.get("/events")
def get_events(
    from_: datetime = Query(alias="from"),
    to: datetime = Query(),
    calendar_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    accessible = service.accessible_calendar_ids(db, user)
    q = db.query(Event)
    if calendar_id:
        service.ensure_calendar_access(db, user, calendar_id)
        q = q.filter(Event.calendar_id == calendar_id)
    elif accessible is not None:
        q = q.filter(Event.calendar_id.in_(accessible))

    non_rrule = (
        q.filter(Event.rrule.is_(None), Event.start < to, Event.end > from_)
        .all()
    )
    rrule_events = q.filter(
        Event.rrule.isnot(None),
    ).all()

    all_events_by_uid: dict[str, Event] = {e.uid: e for e in non_rrule + rrule_events}
    shares_by_source: dict[str, list[EventShare]] = {}
    if all_events_by_uid:
        for share in db.query(EventShare).filter(EventShare.source_uid.in_(all_events_by_uid.keys())).all():
            shares_by_source.setdefault(share.source_uid, []).append(share)

    # Fix 5 (Performance): alle EventShareInstanceState-Zeilen fuer die betroffenen
    # Shares in einer Query vorladen, statt pro expandierter Instanz einzeln zu fragen.
    all_share_ids = [s.id for shares in shares_by_source.values() for s in shares]
    instance_states_by_key: dict[tuple[int, datetime], EventShareInstanceState] = {}
    if all_share_ids:
        for state in (
            db.query(EventShareInstanceState)
            .filter(EventShareInstanceState.share_id.in_(all_share_ids))
            .all()
        ):
            instance_states_by_key[(state.share_id, state.source_recurrence_id)] = state

    overrides_by_uid: dict[str, dict[str, EventOverride]] = {}
    if rrule_events:
        uids = [e.uid for e in rrule_events]
        all_overrides = (
            db.query(EventOverride)
            .filter(EventOverride.master_uid.in_(uids))
            .all()
        )
        for ov in all_overrides:
            if ov.recurrence_id is None:
                continue
            overrides_by_uid.setdefault(ov.master_uid, {})[ov.recurrence_id.isoformat()] = ov

    def drift_fn(uid: str, recurrence_id: str | None) -> bool:
        shares = shares_by_source.get(uid)
        if not shares:
            return False
        source = all_events_by_uid[uid]
        for share in shares:
            if _series_has_drift(share, source):
                return True
            if recurrence_id is not None:
                rid_dt = datetime.fromisoformat(recurrence_id)
                # overrides_by_uid ist mit demselben inst.isoformat()-Schluessel befuellt,
                # den expand_rrule_event auch fuer den eigenen Override-Lookup nutzt --
                # kein zusaetzlicher Query noetig, um dasselbe Objekt wiederzuverwenden.
                override = overrides_by_uid.get(uid, {}).get(recurrence_id)
                state = instance_states_by_key.get((share.id, _naive(rid_dt)))
                if _instance_has_drift_preloaded(share, source, rid_dt, override, state):
                    return True
        return False

    result = []

    for e in non_rrule:
        result.append({
            "uid": e.uid,
            "calendar_id": e.calendar_id,
            "summary": e.summary,
            "start": _dt_to_iso(e.start, e.all_day),
            "end": _dt_to_iso(e.end, e.all_day),
            "all_day": e.all_day,
            "location": e.location,
            "etag": e.etag,
            "description": e.description,
            "is_recurring": False,
            "recurrence_id": None,
            "rrule": None,
            "reminders": e.reminders or [],
            "shared_drift": drift_fn(e.uid, None),
        })

    for e in rrule_events:
        result.extend(expand_rrule_event(e, from_, to, overrides_by_uid.get(e.uid, {}), drift_fn))

    return result


# ── GET /search ─────────────────────────────────────────────────────────────

# Suchfenster für Serientermine: weit genug für ein Ein-Personen-Kalender-Setup,
# ohne bei jeder Suche unbegrenzt viele Instanzen expandieren zu müssen.
_SEARCH_WINDOW = timedelta(days=3 * 365)


def _text_matches(item: dict, needle: str) -> bool:
    for field in ("summary", "location", "description"):
        val = item.get(field)
        if val and needle in val.lower():
            return True
    return False


def _parse_start_dt(item: dict) -> datetime:
    start_str = item["start"]
    return (
        datetime.fromisoformat(start_str)
        if "T" in start_str
        else datetime.strptime(start_str, "%Y-%m-%d")
    ).replace(tzinfo=None)


@router.get("/events/search")
def search_events(
    q: str = Query(min_length=1),
    calendar_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    needle = q.strip().lower()
    if not needle:
        return []

    accessible = service.accessible_calendar_ids(db, user)
    base = db.query(Event)
    if calendar_id:
        service.ensure_calendar_access(db, user, calendar_id)
        base = base.filter(Event.calendar_id == calendar_id)
    elif accessible is not None:
        base = base.filter(Event.calendar_id.in_(accessible))

    # Case-insensitive Substring-Suche (inkl. Umlaute) läuft in Python, nicht in
    # SQL: SQLite's LOWER()/LIKE ist nur für ASCII case-insensitive.
    non_rrule = base.filter(Event.rrule.is_(None)).all()
    rrule_events = base.filter(Event.rrule.isnot(None)).all()

    now = datetime.now(_BERLIN).replace(tzinfo=None)
    window_from = now - _SEARCH_WINDOW
    window_to = now + _SEARCH_WINDOW

    result = []

    for e in non_rrule:
        item = {
            "uid": e.uid,
            "calendar_id": e.calendar_id,
            "summary": e.summary,
            "start": _dt_to_iso(e.start, e.all_day),
            "end": _dt_to_iso(e.end, e.all_day),
            "all_day": e.all_day,
            "location": e.location,
            "etag": e.etag,
            "description": e.description,
            "is_recurring": False,
            "recurrence_id": None,
            "rrule": None,
            "reminders": e.reminders or [],
        }
        if _text_matches(item, needle):
            result.append(item)

    overrides_by_uid: dict[str, dict[str, EventOverride]] = {}
    if rrule_events:
        uids = [e.uid for e in rrule_events]
        all_overrides = (
            db.query(EventOverride)
            .filter(EventOverride.master_uid.in_(uids))
            .all()
        )
        for ov in all_overrides:
            if ov.recurrence_id is None:
                continue
            overrides_by_uid.setdefault(ov.master_uid, {})[ov.recurrence_id.isoformat()] = ov

    for e in rrule_events:
        instances = expand_rrule_event(e, window_from, window_to, overrides_by_uid.get(e.uid, {}))
        matches = [item for item in instances if _text_matches(item, needle)]
        if not matches:
            continue
        # Eine Serie taucht sonst mit jedem Vorkommen im Suchfenster (bis zu
        # 6 Jahre bei Geburtstagen) einzeln auf. Stattdessen nur das naechste
        # anstehende Vorkommen zeigen, oder falls keins mehr ansteht das
        # zuletzt vergangene.
        upcoming = [item for item in matches if _parse_start_dt(item) >= now]
        if upcoming:
            result.append(min(upcoming, key=_parse_start_dt))
        else:
            result.append(max(matches, key=_parse_start_dt))

    def _sort_key(item: dict):
        start_dt = _parse_start_dt(item)
        if start_dt >= now:
            return (0, start_dt.timestamp())
        return (1, -start_dt.timestamp())

    result.sort(key=_sort_key)
    return result[:50]


# ── POST: Erstellen ───────────────────────────────────────────────────────────

@router.post("/events", status_code=201)
def post_event(
    body: EventCreate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    service.ensure_calendar_write(db, user, body.calendar_id)
    try:
        uid = create_event(
            calendar_id=body.calendar_id,
            summary=body.summary,
            start=_to_dt(body.start),
            end=_to_dt(body.end),
            all_day=body.all_day,
            location=body.location,
            description=body.description,
            rrule=body.rrule,
            reminders=body.reminders if body.reminders is not None else ([user.default_reminder_minutes] if user.default_reminder_minutes is not None else []),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    created = body.model_dump(mode="json")
    if created['reminders'] is None:
        created['reminders'] = [user.default_reminder_minutes] if user.default_reminder_minutes is not None else []
    record(db, user, body.calendar_id, uid, "create", None, created)
    background.add_task(run_sync)
    return {"uid": uid}


# ── PUT: Bearbeiten ───────────────────────────────────────────────────────────

@router.put("/events/{uid}")
def put_event(
    uid: str,
    body: EventUpdate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    event = db.query(Event).filter(Event.uid == uid).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event nicht gefunden")
    service.ensure_calendar_write(db, user, event.calendar_id)
    change = Change(db, user, event, "update", body)

    start_dt = _to_dt(body.start)
    end_dt = _to_dt(body.end)

    rid_naive = body.recurrence_id.replace(tzinfo=None) if body.recurrence_id else None

    # ── Scope: Dieser und alle folgenden ──────────────────────────────────────
    if body.mode == "future":
        if rid_naive is None:
            raise HTTPException(status_code=400, detail="recurrence_id ist für mode='future' erforderlich")
        if not event.rrule:
            raise HTTPException(status_code=400, detail="mode='future' nur für rekurrente Events erlaubt")

        try:
            new_uid = update_event_future(
                rrule=body.rrule,
                replace_rrule="rrule" in body.model_fields_set,
                calendar_id=event.calendar_id,
                uid=event.remote_uid or uid,
                etag=body.etag,
                summary=body.summary,
                start=start_dt,
                end=end_dt,
                all_day=body.all_day,
                location=body.location,
                description=body.description,
                reminders=body.reminders,
                recurrence_id=body.recurrence_id,
            )
        except ConflictError:
            raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except CalDAVTimeoutError as e:
            raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

        until_dt = rid_naive - timedelta(seconds=1)
        until_str = until_dt.strftime("%Y%m%d" if event.all_day else "%Y%m%dT%H%M%S")
        new_master_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"})
        event.rrule = f"{new_master_rrule};UNTIL={until_str}" if new_master_rrule else f"UNTIL={until_str}"

        db.query(EventOverride).filter(
            EventOverride.master_uid == uid,
            EventOverride.recurrence_id >= rid_naive,
        ).delete(synchronize_session=False)

        db.add(Event(
            uid=new_uid,
            calendar_id=event.calendar_id,
            etag=None,
            summary=body.summary,
            start=start_dt.replace(tzinfo=None) if start_dt.tzinfo else start_dt,
            end=end_dt.replace(tzinfo=None) if end_dt.tzinfo else end_dt,
            all_day=body.all_day,
            rrule=body.rrule if "rrule" in body.model_fields_set else new_master_rrule,
            location=body.location,
            description=body.description,
            reminders=body.reminders if body.reminders is not None else event.reminders,
            raw_ical=None,
        ))
        db.commit()

        change.finish()
        background.add_task(run_sync)
        return {"uid": uid, "new_uid": new_uid}

    # ── Scope: Nur diese Instanz ──────────────────────────────────────────────
    if rid_naive is not None:
        existing_ov = (
            db.query(EventOverride)
            .filter(
                EventOverride.master_uid == uid,
                EventOverride.recurrence_id == rid_naive,
            )
            .first()
        )
        start_naive = start_dt.replace(tzinfo=None)
        end_naive = end_dt.replace(tzinfo=None)

        if existing_ov is not None:
            existing_ov.summary = body.summary
            existing_ov.start = start_naive
            existing_ov.end = end_naive
            existing_ov.location = body.location
            existing_ov.description = body.description
            if body.reminders is not None:
                existing_ov.reminders = body.reminders
        else:
            db.add(EventOverride(
                master_uid=uid,
                recurrence_id=rid_naive,
                summary=body.summary,
                start=start_naive,
                end=end_naive,
                location=body.location,
                description=body.description,
                reminders=body.reminders if body.reminders is not None else event.reminders,
            ))

        try:
            update_event(
                calendar_id=event.calendar_id,
                uid=event.remote_uid or uid,
                etag=body.etag,
                summary=body.summary,
                start=start_dt,
                end=end_dt,
                all_day=body.all_day,
                location=body.location,
                description=body.description,
                rrule=event.rrule,
                reminders=body.reminders,
                recurrence_id=body.recurrence_id,
            )
        except ConflictError:
            raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except CalDAVTimeoutError as e:
            raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

        db.commit()
        change.finish()
        background.add_task(run_sync)
        return {"uid": uid}

    # ── Scope: Alle Termine der Serie (oder normaler Termin) ──────────────────

    # Kalenderwechsel: CalDAV-Kalender sind eigene Collections, ein Event kann
    # nicht per PUT "umgehängt" werden. Nur für nicht-wiederkehrende Termine
    # unterstützt (siehe Rückfrage an Nutzer) – bei Serien wäre unklar, wie
    # Overrides/Instanzen mitwandern sollen.
    if body.calendar_id and body.calendar_id != event.calendar_id:
        if event.rrule:
            raise HTTPException(
                status_code=400,
                detail="Kalenderwechsel wird für wiederkehrende Termine nicht unterstützt",
            )
        service.ensure_calendar_write(db, user, body.calendar_id)

        try:
            move_event_calendar(
                old_calendar_id=event.calendar_id,
                new_calendar_id=body.calendar_id,
                uid=event.remote_uid or uid,
                etag=body.etag,
                summary=body.summary,
                start=start_dt,
                end=end_dt,
                all_day=body.all_day,
                location=body.location,
                description=body.description,
                reminders=body.reminders,
            )
        except ConflictError:
            raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except CalDAVTimeoutError as e:
            raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

        event.calendar_id = body.calendar_id
        for key in ('summary', 'all_day', 'location', 'description'):
            setattr(event, key, getattr(body, key))
        event.start = _naive(start_dt)
        event.end = _naive(end_dt)
        if body.reminders is not None:
            event.reminders = body.reminders
        db.commit()

        change.finish()
        background.add_task(run_sync)
        return {"uid": uid}

    try:
        update_event(
            calendar_id=event.calendar_id,
            uid=event.remote_uid or uid,
            etag=body.etag,
            summary=body.summary,
            start=start_dt,
            end=end_dt,
            all_day=body.all_day,
            location=body.location,
            description=body.description,
            rrule=body.rrule,
            reminders=body.reminders,
        )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    for key in ('summary', 'all_day', 'location', 'description', 'rrule'):
        setattr(event, key, getattr(body, key))
    event.start = _naive(start_dt)
    event.end = _naive(end_dt)
    if body.reminders is not None:
        event.reminders = body.reminders
    change.finish(snapshot(event))
    background.add_task(run_sync)
    return {"uid": uid}


# ── POST /move: Verschieben (DnD) ─────────────────────────────────────────────

@router.post("/events/{uid}/move")
def post_move(
    uid: str,
    body: EventMove,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    event = db.query(Event).filter(Event.uid == uid).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event nicht gefunden")
    service.ensure_calendar_write(db, user, event.calendar_id)
    change = Change(db, user, event, "move", body)

    if body.mode in ("single", "future") and body.recurrence_id is None:
        raise HTTPException(
            status_code=400,
            detail=f"recurrence_id ist für mode='{body.mode}' erforderlich",
        )

    if body.mode in ("single", "future") and not event.rrule:
        raise HTTPException(
            status_code=400,
            detail=f"mode='{body.mode}' nur für rekurrente Events erlaubt",
        )

    try:
        result = move_event(
            mode=body.mode,
            calendar_id=event.calendar_id,
            uid=event.remote_uid or uid,
            etag=body.etag,
            original_start=body.original_start,
            new_start=body.new_start,
            new_end=body.new_end,
            all_day=event.all_day,
            recurrence_id=body.recurrence_id,
        )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    # Lokale DB sofort aktualisieren
    if body.mode == "all":
        delta = body.new_start.replace(tzinfo=None) - body.original_start.replace(tzinfo=None)
        if event.start is not None:
            event.start = event.start + delta
        if event.end is not None:
            event.end = event.end + delta
        for ov in db.query(EventOverride).filter(EventOverride.master_uid == uid).all():
            if ov.recurrence_id is not None:
                ov.recurrence_id = ov.recurrence_id + delta
            if ov.start is not None:
                ov.start = ov.start + delta
            if ov.end is not None:
                ov.end = ov.end + delta
        db.commit()

    elif body.mode == "single":
        rid_naive = body.recurrence_id.replace(tzinfo=None) if body.recurrence_id else None
        if rid_naive is not None:
            existing_ov = (
                db.query(EventOverride)
                .filter(
                    EventOverride.master_uid == uid,
                    EventOverride.recurrence_id == rid_naive,
                )
                .first()
            )
            new_start_naive = body.new_start.replace(tzinfo=None)
            new_end_naive = body.new_end.replace(tzinfo=None)
            if existing_ov is not None:
                existing_ov.start = new_start_naive
                existing_ov.end = new_end_naive
            else:
                db.add(EventOverride(
                    master_uid=uid,
                    recurrence_id=rid_naive,
                    start=new_start_naive,
                    end=new_end_naive,
                ))
            db.commit()

    elif body.mode == "future":
        rid_naive = body.recurrence_id.replace(tzinfo=None) if body.recurrence_id else None
        new_start_naive = body.new_start.replace(tzinfo=None)
        new_end_naive = body.new_end.replace(tzinfo=None)

        if rid_naive is not None and event.rrule:
            until_dt = rid_naive - timedelta(seconds=1)
            until_str = until_dt.strftime("%Y%m%d" if event.all_day else "%Y%m%dT%H%M%S")
            new_master_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"})
            event.rrule = f"{new_master_rrule};UNTIL={until_str}" if new_master_rrule else f"UNTIL={until_str}"

            db.query(EventOverride).filter(
                EventOverride.master_uid == uid,
                EventOverride.recurrence_id >= rid_naive,
            ).delete(synchronize_session=False)

        if "new_uid" in result and result["new_uid"]:
            fresh_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"}) if event.rrule else None
            db.add(Event(
                uid=result["new_uid"],
                calendar_id=event.calendar_id,
                etag=None,
                summary=event.summary,
                start=new_start_naive,
                end=new_end_naive,
                all_day=event.all_day,
                rrule=new_master_rrule if (rid_naive is not None and event.rrule) else fresh_rrule,
                location=event.location,
                description=event.description,
                reminders=event.reminders,
                raw_ical=None,
            ))

        db.commit()

    change.finish_move()
    background.add_task(run_sync)

    response = {"uid": uid}
    if "new_uid" in result:
        response["new_uid"] = result["new_uid"]
    return response


# ── POST /resize: Dauer ändern (Drag am unteren Rand) ─────────────────────────

@router.post("/events/{uid}/resize")
def post_resize(
    uid: str,
    body: EventResize,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    event = db.query(Event).filter(Event.uid == uid).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event nicht gefunden")
    service.ensure_calendar_write(db, user, event.calendar_id)
    change = Change(db, user, event, "resize", body)

    if body.mode in ("single", "future") and body.recurrence_id is None:
        raise HTTPException(
            status_code=400,
            detail=f"recurrence_id ist für mode='{body.mode}' erforderlich",
        )

    if body.mode in ("single", "future") and not event.rrule:
        raise HTTPException(
            status_code=400,
            detail=f"mode='{body.mode}' nur für rekurrente Events erlaubt",
        )

    try:
        result = resize_event(
            mode=body.mode,
            calendar_id=event.calendar_id,
            uid=event.remote_uid or uid,
            etag=body.etag,
            occurrence_start=body.occurrence_start,
            new_end=body.new_end,
            all_day=event.all_day,
            recurrence_id=body.recurrence_id,
        )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    # Lokale DB sofort aktualisieren
    if body.mode == "all":
        occ_naive = body.occurrence_start.replace(tzinfo=None)
        new_end_naive = body.new_end.replace(tzinfo=None)
        duration = new_end_naive - occ_naive
        if event.start is not None and event.end is not None:
            event.end = event.start + duration
        for ov in db.query(EventOverride).filter(EventOverride.master_uid == uid).all():
            if ov.start is not None:
                ov.end = ov.start + duration
        db.commit()

    elif body.mode == "single":
        rid_naive = body.recurrence_id.replace(tzinfo=None) if body.recurrence_id else None
        if rid_naive is not None:
            existing_ov = (
                db.query(EventOverride)
                .filter(
                    EventOverride.master_uid == uid,
                    EventOverride.recurrence_id == rid_naive,
                )
                .first()
            )
            occ_naive = body.occurrence_start.replace(tzinfo=None)
            new_end_naive = body.new_end.replace(tzinfo=None)
            if existing_ov is not None:
                existing_ov.end = new_end_naive
            else:
                db.add(EventOverride(
                    master_uid=uid,
                    recurrence_id=rid_naive,
                    start=occ_naive,
                    end=new_end_naive,
                ))
            db.commit()

    elif body.mode == "future":
        rid_naive = body.recurrence_id.replace(tzinfo=None) if body.recurrence_id else None
        occ_naive = body.occurrence_start.replace(tzinfo=None)
        new_end_naive = body.new_end.replace(tzinfo=None)

        if rid_naive is not None and event.rrule:
            until_dt = rid_naive - timedelta(seconds=1)
            until_str = until_dt.strftime("%Y%m%d" if event.all_day else "%Y%m%dT%H%M%S")
            new_master_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"})
            event.rrule = f"{new_master_rrule};UNTIL={until_str}" if new_master_rrule else f"UNTIL={until_str}"

            db.query(EventOverride).filter(
                EventOverride.master_uid == uid,
                EventOverride.recurrence_id >= rid_naive,
            ).delete(synchronize_session=False)

        if "new_uid" in result and result["new_uid"]:
            fresh_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"}) if event.rrule else None
            db.add(Event(
                uid=result["new_uid"],
                calendar_id=event.calendar_id,
                etag=None,
                summary=event.summary,
                start=occ_naive,
                end=new_end_naive,
                all_day=event.all_day,
                rrule=new_master_rrule if (rid_naive is not None and event.rrule) else fresh_rrule,
                location=event.location,
                description=event.description,
                reminders=event.reminders,
                raw_ical=None,
            ))

        db.commit()

    change.finish_move()
    background.add_task(run_sync)

    response = {"uid": uid}
    if "new_uid" in result:
        response["new_uid"] = result["new_uid"]
    return response


# ── POST /restore-occurrence: EXDATE entfernen (Undo für Einzel-Löschung) ─────

@router.post("/events/{uid}/restore-occurrence")
def post_restore_occurrence(
    uid: str,
    body: OccurrenceRestore,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    event = db.query(Event).filter(Event.uid == uid).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event nicht gefunden")
    service.ensure_calendar_write(db, user, event.calendar_id)
    change = Change(db, user, event, "restore", body)

    try:
        restore_occurrence(
            calendar_id=event.calendar_id,
            uid=event.remote_uid or uid,
            etag=body.etag,
            recurrence_id=body.recurrence_id,
            all_day=event.all_day,
        )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    rid_naive = body.recurrence_id.replace(tzinfo=None)
    db.query(EventOverride).filter(
        EventOverride.master_uid == uid,
        EventOverride.recurrence_id == rid_naive,
        EventOverride.start.is_(None),
    ).delete(synchronize_session=False)
    db.commit()

    change.finish()
    background.add_task(run_sync)
    return {"uid": uid}


# ── DELETE: Löschen ───────────────────────────────────────────────────────────

@router.delete("/events/{uid}", status_code=204)
def delete_event_endpoint(
    uid: str,
    background: BackgroundTasks,
    etag: str | None = Query(None),
    recurrence_id: str | None = Query(None),
    mode: Literal["single", "future", "all"] | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    event = db.query(Event).filter(Event.uid == uid).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event nicht gefunden")
    service.ensure_calendar_write(db, user, event.calendar_id)
    if mode in ("single", "future") and not recurrence_id:
        raise HTTPException(status_code=400, detail="recurrence_id ist erforderlich")
    scope = "future" if mode == "future" else "single" if recurrence_id else "all"
    if recurrence_id:
        try:
            datetime.fromisoformat(recurrence_id)
        except ValueError:
            raise HTTPException(400, "Ungültige recurrence_id")
        if not event.rrule:
            raise HTTPException(400, "Einzelne Vorkommen gibt es nur bei Serienterminen")
    change = Change(db, user, event, "delete", scope=scope, recurrence_id=recurrence_id)
    trash = prepare_trash(db, user, event, scope, recurrence_id)

    def save_snapshot(raw):
        trash.raw_ical = raw.decode() if isinstance(raw, bytes) else raw
        db.commit()

    def finish_delete():
        trash.state = "deleted"
        change.finish(scope=scope, recurrence_id=recurrence_id)


    # Diese und alle folgenden Instanzen einer Serie löschen (UNTIL-Split)
    if recurrence_id is not None and mode == "future":
        from datetime import datetime as dt_cls
        try:
            rid_dt = dt_cls.fromisoformat(recurrence_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Ungültige recurrence_id")
        if not event.rrule:
            raise HTTPException(status_code=400, detail="mode='future' nur für rekurrente Events erlaubt")

        try:
            delete_future_occurrences(
                snapshot_callback=save_snapshot,
                calendar_id=event.calendar_id,
                uid=event.remote_uid or uid,
                etag=etag,
                recurrence_id=rid_dt,
                all_day=event.all_day,
            )
        except ConflictError:
            raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except CalDAVTimeoutError as e:
            raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

        rid_naive = rid_dt.replace(tzinfo=None) if rid_dt.tzinfo else rid_dt
        until_dt = rid_naive - timedelta(seconds=1)
        until_str = until_dt.strftime("%Y%m%d" if event.all_day else "%Y%m%dT%H%M%S")
        new_master_rrule = _strip_rrule_str(event.rrule, {"UNTIL", "COUNT"})
        event.rrule = f"{new_master_rrule};UNTIL={until_str}" if new_master_rrule else f"UNTIL={until_str}"

        db.query(EventOverride).filter(
            EventOverride.master_uid == uid,
            EventOverride.recurrence_id >= rid_naive,
        ).delete(synchronize_session=False)
        finish_delete()
        background.add_task(run_sync)
        return

    # Einzelne Instanz einer Serie löschen (EXDATE)
    if recurrence_id is not None:
        try:
            from datetime import datetime as dt_cls
            rid_dt = dt_cls.fromisoformat(recurrence_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Ungültige recurrence_id")

        try:
            delete_occurrence(
                snapshot_callback=save_snapshot,
                calendar_id=event.calendar_id,
                uid=event.remote_uid or uid,
                etag=etag,
                recurrence_id=rid_dt,
                all_day=event.all_day,
            )
        except ConflictError:
            raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except CalDAVTimeoutError as e:
            raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

        # Vorhandenen Override für diese Instanz löschen und neuen mit start=None anlegen
        rid_naive = rid_dt.replace(tzinfo=None)
        db.query(EventOverride).filter(
            EventOverride.master_uid == uid,
            EventOverride.recurrence_id == rid_naive,
        ).delete(synchronize_session=False)
        db.add(EventOverride(
            master_uid=uid,
            recurrence_id=rid_naive,
            start=None,
            end=None,
        ))
        finish_delete()
        background.add_task(run_sync)
        return

    # Ganzes Event löschen
    try:
        delete_event(
            snapshot_callback=save_snapshot,
            calendar_id=event.calendar_id,
            uid=event.remote_uid or uid,
            etag=etag,
        )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Extern geändert – bitte neu laden")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CalDAVTimeoutError as e:
        raise HTTPException(status_code=503, detail=f"CalDAV-Server nicht erreichbar: {e}")

    share_ids = [
        row[0] for row in db.query(EventShare.id).filter(
            (EventShare.source_uid == uid) | (EventShare.shared_uid == uid)
        ).all()
    ]
    if share_ids:
        db.query(EventShareInstanceState).filter(
            EventShareInstanceState.share_id.in_(share_ids)
        ).delete(synchronize_session=False)
        db.query(EventShare).filter(EventShare.id.in_(share_ids)).delete(synchronize_session=False)

    db.query(EventOverride).filter(EventOverride.master_uid == uid).delete(synchronize_session=False)
    db.delete(event)
    finish_delete()