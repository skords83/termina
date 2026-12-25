import logging
from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.calendar_dates import parse_calendar
from app.config import settings
from app.db.models import Base

logger = logging.getLogger(__name__)

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},  # SQLite only
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Jede Zeile: (index_name, DDL-Statement)
# IF NOT EXISTS macht alle Statements idempotent — sicher bei jedem Start.
_MIGRATIONS: list[tuple[str, str]] = [
    (
        "ix_events_calendar_start_end",
        "CREATE INDEX IF NOT EXISTS ix_events_calendar_start_end"
        " ON events(calendar_id, start, end)",
    ),
    (
        "ix_events_start",
        "CREATE INDEX IF NOT EXISTS ix_events_start ON events(start)",
    ),
]

# SQLite kennt kein "ADD COLUMN IF NOT EXISTS" — hier per PRAGMA geprüft statt
# über die obige rein deklarative Liste.
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("events", "reminders", "ALTER TABLE events ADD COLUMN reminders JSON NOT NULL DEFAULT '[]'"),
    ("event_overrides", "reminders", "ALTER TABLE event_overrides ADD COLUMN reminders JSON"),
    ("calendars", "read_only", "ALTER TABLE calendars ADD COLUMN read_only BOOLEAN NOT NULL DEFAULT 0"),
    ("user_calendar_access", "can_write", "ALTER TABLE user_calendar_access ADD COLUMN can_write BOOLEAN NOT NULL DEFAULT 1"),
    ("users", "default_calendar_id", "ALTER TABLE users ADD COLUMN default_calendar_id VARCHAR"),
    ("users", "default_duration_minutes", "ALTER TABLE users ADD COLUMN default_duration_minutes INTEGER NOT NULL DEFAULT 60"),
    ("users", "default_view", "ALTER TABLE users ADD COLUMN default_view VARCHAR NOT NULL DEFAULT 'month'"),
    ("users", "default_reminder_minutes", "ALTER TABLE users ADD COLUMN default_reminder_minutes INTEGER"),
    ("events", "birth_year", "ALTER TABLE events ADD COLUMN birth_year INTEGER"),
    ("events", "remote_uid", "ALTER TABLE events ADD COLUMN remote_uid VARCHAR"),
]


def create_tables() -> None:
    Base.metadata.create_all(bind=engine)


def apply_migrations() -> None:
    """Idempotente Schema-Migrationen für bestehende Datenbanken.

    create_all() legt Indizes nur beim ersten Anlegen einer Tabelle an.
    Diese Funktion stellt sicher, dass Indizes auch in vorhandenen DBs
    vorhanden sind. IF NOT EXISTS macht jeden Lauf sicher.
    """
    with engine.connect() as conn:
        for name, ddl in _MIGRATIONS:
            conn.execute(text(ddl))
            logger.debug("Migration angewendet: %s", name)

        for table, column, ddl in _COLUMN_MIGRATIONS:
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if column not in existing:
                conn.execute(text(ddl))
                logger.info("Spalte hinzugefügt: %s.%s", table, column)
                if table == "events" and column in ("remote_uid", "reminders"):
                    conn.execute(text("UPDATE calendars SET ctag = NULL"))
                    conn.execute(text("UPDATE events SET etag = NULL"))

        _reread_misread_dates(conn)
        conn.commit()


def _reread_misread_dates(conn) -> None:
    """Lässt CalDAV-Termine neu einlesen, deren DATE-Beginn als Uhrzeit gespeichert wurde.

    Betrifft nur Originaldaten mit `TZID` + `VALUE=DATE`. Termine werden nicht
    selbst geändert; ohne ETag/CTag holt der nächste Sync sie erneut vom Server.
    Echte Mitternachtstermine (DATE-TIME) bleiben unberührt.
    """
    rows = conn.execute(text(
        "SELECT uid, calendar_id, raw_ical FROM events"
        " WHERE all_day = 0 AND etag IS NOT NULL AND raw_ical LIKE '%VALUE=DATE%'"
    )).all()
    for uid, calendar_id, raw in rows:
        try:
            master = next(c for c in parse_calendar(raw).walk("VEVENT") if "RECURRENCE-ID" not in c)
            misread = not isinstance(master["DTSTART"].dt, datetime)
        except Exception:
            continue  # unlesbare Altdaten bleiben, wie sie sind
        if misread:
            conn.execute(text("UPDATE events SET etag = NULL WHERE uid = :uid"), {"uid": uid})
            conn.execute(text("UPDATE calendars SET ctag = NULL WHERE id = :id"), {"id": calendar_id})
            logger.info("Ganztagstermin wird neu eingelesen: %s", uid)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
