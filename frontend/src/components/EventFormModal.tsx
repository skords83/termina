// frontend/src/components/EventFormModal.tsx
//
// Modal für Erstellen und Bearbeiten von Terminen.
// Unterstützt Serientermine (RRULE).
// Verwendet custom DatePicker statt nativem <input type="date">.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createEvent, updateEvent } from "../api/write";
import { RecurrenceFields } from "./RecurrenceFields";
import { rulePart } from "../utils/recurrence";
import { useStore } from "../store";
import { useToast } from "./Toast";
import type { CalendarEvent, CreateEventPayload, WriteError } from "../types";

interface Calendar {
  id: string;
  name: string;
  color: string;
  can_write?: boolean;
}

interface BaseProps {
  calendars: Calendar[];
  events?: CalendarEvent[];
  onClose: () => void;
  onSaved: (uid: string, event: CalendarEvent, scope?: EditScope, newUid?: string) => void;
}

interface CreateProps extends BaseProps {
  mode: "create";
  defaultDate?: string;
  defaultCalendarId?: string;
  duplicateFrom?: CalendarEvent;
  event?: never;
}

interface EditProps extends BaseProps {
  mode: "edit";
  event: CalendarEvent;
  defaultDate?: never;
  defaultCalendarId?: never;
}

type Props = CreateProps | EditProps;

// ── RRULE-Helpers ─────────────────────────────────────────────────────────────

type RecurFreq = "none" | "DAILY" | "WEEKLY" | "MONTHLY" | "YEARLY";

const FREQ_LABELS: Record<RecurFreq, string> = {
  none: "Nicht wiederholen",
  DAILY: "Täglich",
  WEEKLY: "Wöchentlich",
  MONTHLY: "Monatlich",
  YEARLY: "Jährlich",
};

function parseRrule(rrule: string | null | undefined): {
  freq: RecurFreq;
  until: string;
  count: string;
  extraParts: string;
} {
  if (!rrule) return { freq: "none", until: "", count: "", extraParts: "" };
  const freqMatch = rrule.match(/FREQ=([A-Z]+)/);
  const untilMatch = rrule.match(/UNTIL=(\d{8}(?:T\d{6}Z?)?)/);
  const countMatch = rrule.match(/COUNT=(\d+)/);
  const freq = (freqMatch?.[1] ?? "none") as RecurFreq;
  const rawUntil = untilMatch?.[1] ?? "";
  const until = rawUntil
    ? `${rawUntil.slice(0, 4)}-${rawUntil.slice(4, 6)}-${rawUntil.slice(6, 8)}`
    : "";
  const count = countMatch?.[1] ?? "";
  const extraParts = rrule
    .split(";")
    .filter(
      (p) => !p.startsWith("FREQ=") && !p.startsWith("UNTIL=") && !p.startsWith("COUNT=")
    )
    .join(";");
  return { freq, until, count, extraParts };
}

function buildRrule(
  freq: RecurFreq,
  until: string,
  count: string,
  extraParts: string,
  allDay: boolean
): string | null {
  if (freq === "none") return null;
  let s = `FREQ=${freq}`;
  if (extraParts) s += `;${extraParts}`;
  if (count) {
    s += `;COUNT=${count}`;
  } else if (until) {
    const compact = until.replace(/-/g, "");
    s += `;UNTIL=${compact}${allDay ? "" : "T235959Z"}`;
  }
  return s;
}

// ── Datum/Zeit-Helpers ────────────────────────────────────────────────────────

function toLocalDatetimeValue(isoStr: string): string {
  if (!isoStr.endsWith("Z") && !isoStr.includes("+")) {
    return isoStr.slice(0, 16);
  }
  const d = new Date(isoStr);
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}`
  );
}

function toLocalDateValue(isoStr: string, exclusiveEnd = false): string {
  if (exclusiveEnd) {
    const [y, m, d] = isoStr.slice(0, 10).split("-").map(Number);
    const dt = new Date(y, m - 1, d - 1);
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
  }
  return isoStr.slice(0, 10);
}

function localDatetimeToISO(localStr: string): string {
  return `${localStr}:00`;
}

function makeDefaultStart(defaultDate?: string): string {
  if (defaultDate) return `${defaultDate}T09:00`;
  const inOneHour = new Date(Date.now() + 60 * 60 * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${inOneHour.getFullYear()}-${pad(inOneHour.getMonth() + 1)}-${pad(inOneHour.getDate())}` +
    `T${pad(inOneHour.getHours())}:00`
  );
}

function addHour(localDatetime: string, minutes = 60): string {
  const date = new Date(localDatetime);
  date.setMinutes(date.getMinutes() + minutes);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth()+1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function describeWriteError(err: WriteError): string {
  switch (err.type) {
    case "bad_request":
      return err.message;
    case "conflict":
      return "Der Termin wurde zwischenzeitlich extern geändert. Bitte Seite neu laden.";
    case "not_found":
      return "Termin oder Kalender nicht gefunden (404).";
    case "caldav_down":
      return "CalDAV-Server ist gerade nicht erreichbar. Bitte später erneut versuchen.";
    case "auth":
      return "Authentifizierung fehlgeschlagen. Bitte neu einloggen.";
    default:
      return `Unbekannter Fehler (${(err as { type: string; status?: number }).status ?? "?"}).`;
  }
}

// ── Custom DatePicker ─────────────────────────────────────────────────────────

const DE_MONTHS = [
  "Januar",
  "Februar",
  "März",
  "April",
  "Mai",
  "Juni",
  "Juli",
  "August",
  "September",
  "Oktober",
  "November",
  "Dezember",
];
const DE_DAYS_SHORT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"];

interface DatePickerProps {
  value: string; // "YYYY-MM-DD"
  min?: string; // "YYYY-MM-DD"
  onChange: (val: string) => void;
  disabled?: boolean;
}

function DatePicker({ value, min, onChange, disabled }: DatePickerProps) {
  const pad = (n: number) => String(n).padStart(2, "0");
  const [y, m, d] = value
    ? value.split("-").map(Number)
    : [
        new Date().getFullYear(),
        new Date().getMonth() + 1,
        new Date().getDate(),
      ];

  const [open, setOpen] = useState(false);
  const [viewYear, setViewYear] = useState(y || new Date().getFullYear());
  const [viewMonth, setViewMonth] = useState(
    (m || new Date().getMonth() + 1) - 1,
  ); // 0-based
  const containerRef = useRef<HTMLDivElement>(null);

  // Schließen bei Klick außerhalb
  useEffect(() => {
    if (!open) return;
    const handler = (e: MouseEvent) => {
      if (
        containerRef.current &&
        !containerRef.current.contains(e.target as Node)
      ) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [open]);

  // Sync view wenn value extern geändert wird
  useEffect(() => {
    if (value) {
      const [vy, vm] = value.split("-").map(Number);
      setViewYear(vy);
      setViewMonth(vm - 1);
    }
  }, [value]);

  const today = new Date();
  const todayStr = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`;

  // Erster Tag des Monats (0=So,1=Mo,...), wir wollen Mo=0
  const firstDay = new Date(viewYear, viewMonth, 1);
  const firstDow = (firstDay.getDay() + 6) % 7; // Mo-basiert
  const daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();

  // Vormonatstage zum Auffüllen
  const daysInPrev = new Date(viewYear, viewMonth, 0).getDate();
  const cells: { dateStr: string; inMonth: boolean }[] = [];
  for (let i = firstDow - 1; i >= 0; i--) {
    const prevD = daysInPrev - i;
    const pm = viewMonth === 0 ? 12 : viewMonth;
    const py = viewMonth === 0 ? viewYear - 1 : viewYear;
    cells.push({ dateStr: `${py}-${pad(pm)}-${pad(prevD)}`, inMonth: false });
  }
  for (let i = 1; i <= daysInMonth; i++) {
    cells.push({
      dateStr: `${viewYear}-${pad(viewMonth + 1)}-${pad(i)}`,
      inMonth: true,
    });
  }
  // Nachmonatstage
  const remaining = 42 - cells.length;
  for (let i = 1; i <= remaining; i++) {
    const nm = viewMonth === 11 ? 1 : viewMonth + 2;
    const ny = viewMonth === 11 ? viewYear + 1 : viewYear;
    cells.push({ dateStr: `${ny}-${pad(nm)}-${pad(i)}`, inMonth: false });
  }

  const prevMonth = () => {
    if (viewMonth === 0) {
      setViewMonth(11);
      setViewYear((v) => v - 1);
    } else setViewMonth((v) => v - 1);
  };
  const nextMonth = () => {
    if (viewMonth === 11) {
      setViewMonth(0);
      setViewYear((v) => v + 1);
    } else setViewMonth((v) => v + 1);
  };

  const displayValue = value ? `${pad(d)}.${pad(m)}.${y}` : "–";

  return (
    <div ref={containerRef} className="date-picker">
      {/* Trigger */}
      <button
        type="button"
        disabled={disabled}
        onClick={() => !disabled && setOpen((o) => !o)}
        className={`date-picker-trigger${open ? " date-picker-trigger--open" : ""}`}
      >
        <svg
          width="13"
          height="13"
          viewBox="0 0 16 16"
          fill="none"
          className="date-picker-trigger-icon"
        >
          <rect
            x="1"
            y="2"
            width="14"
            height="13"
            rx="2"
            stroke="currentColor"
            strokeWidth="1.5"
          />
          <path
            d="M5 1v2M11 1v2M1 6h14"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
        </svg>
        <span style={{ flex: 1 }}>{displayValue}</span>
      </button>

      {/* Dropdown */}
      {open && (
        <div className="date-picker-panel">
          {/* Header */}
          <div className="date-picker-header">
            <button
              type="button"
              className="date-picker-nav"
              onClick={prevMonth}
              aria-label="Vorheriger Monat"
            >
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                <path
                  d="M8 2L4 6l4 4"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </button>
            <span className="date-picker-month">
              {DE_MONTHS[viewMonth]} {viewYear}
            </span>
            <button
              type="button"
              className="date-picker-nav"
              onClick={nextMonth}
              aria-label="Nächster Monat"
            >
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                <path
                  d="M4 2l4 4-4 4"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </button>
          </div>

          {/* Wochentag-Header */}
          <div className="date-picker-weekrow">
            {DE_DAYS_SHORT.map((dn) => (
              <div key={dn} className="date-picker-weekday">
                {dn}
              </div>
            ))}
          </div>

          {/* Tage */}
          <div className="date-picker-grid">
            {cells.map(({ dateStr, inMonth }) => {
              const isSelected = dateStr === value;
              const isToday = dateStr === todayStr;
              const isDisabled = !!min && dateStr < min;
              const classes = [
                "date-picker-day",
                isSelected && "date-picker-day--selected",
                !isSelected && isToday && "date-picker-day--today",
                !inMonth && "date-picker-day--muted",
                isDisabled && "date-picker-day--disabled",
              ]
                .filter(Boolean)
                .join(" ");
              return (
                <button
                  key={dateStr}
                  type="button"
                  disabled={isDisabled}
                  onClick={() => {
                    if (!isDisabled) {
                      onChange(dateStr);
                      setOpen(false);
                    }
                  }}
                  className={classes}
                  aria-current={isToday ? "date" : undefined}
                  aria-label={dateStr}
                >
                  {parseInt(dateStr.split("-")[2], 10)}
                </button>
              );
            })}
          </div>

          {/* Footer */}
          <div className="date-picker-footer">
            <button
              type="button"
              className="date-picker-footer-btn"
              onClick={() => {
                onChange("");
                setOpen(false);
              }}
            >
              Löschen
            </button>
            <button
              type="button"
              className="date-picker-footer-btn date-picker-footer-btn--accent"
              onClick={() => {
                onChange(todayStr);
                setOpen(false);
              }}
            >
              Heute
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

// ── Scope-Dialog ──────────────────────────────────────────────────────────────

type EditScope = "single" | "future" | "all";

interface ScopeDialogProps {
  onSelect: (scope: EditScope) => void;
  onCancel: () => void;
}

function ScopeDialog({ onSelect, onCancel }: ScopeDialogProps) {
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCancel();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [onCancel]);

  return (
    <div className="modal-backdrop" onClick={onCancel}>
      <div className="rec-dialog" onClick={(e) => e.stopPropagation()}>
        <div className="rec-dialog-header">
          <h3 className="rec-dialog-title">Serientermin bearbeiten</h3>
          <p className="rec-dialog-sub">
            Welche Termine sollen geändert werden?
          </p>
        </div>
        <div className="rec-dialog-options">
          <button className="rec-option" onClick={() => onSelect("single")}>
            <div className="rec-option-title">Nur dieser Termin</div>
            <div className="rec-option-desc">
              Nur diese eine Instanz wird geändert. Die Serie bleibt bestehen.
            </div>
          </button>
          <button className="rec-option" onClick={() => onSelect("future")}>
            <div className="rec-option-title">Dieser und alle folgenden</div>
            <div className="rec-option-desc">
              Änderungen gelten ab diesem Termin für alle folgenden Instanzen.
            </div>
          </button>
          <button className="rec-option" onClick={() => onSelect("all")}>
            <div className="rec-option-title">Alle Termine der Serie</div>
            <div className="rec-option-desc">
              Änderungen gelten für alle Termine der Serie.
            </div>
          </button>
        </div>
        <div className="rec-dialog-footer">
          <button className="rec-cancel" onClick={onCancel}>
            Abbrechen
          </button>
        </div>
      </div>
    </div>
  );
}

// ── DateTimeField: DatePicker + optional Zeitfeld ─────────────────────────────

interface DateTimeFieldProps {
  value: string; // allDay: "YYYY-MM-DD", sonst "YYYY-MM-DDTHH:MM"
  allDay: boolean;
  min?: string; // "YYYY-MM-DD" oder "YYYY-MM-DDTHH:MM"
  onChange: (val: string) => void;
  disabled?: boolean;
}

function DateTimeField({
  value,
  allDay,
  min,
  onChange,
  disabled,
}: DateTimeFieldProps) {
  const datePart = value?.slice(0, 10) ?? "";
  const timePart = value?.slice(11, 16) ?? "09:00";
  const minDate = min?.slice(0, 10);

  const handleDateChange = (newDate: string) => {
    if (allDay) {
      onChange(newDate);
    } else {
      onChange(newDate ? `${newDate}T${timePart}` : "");
    }
  };

  const handleTimeChange = (newTime: string) => {
    onChange(`${datePart}T${newTime}`);
  };

  if (allDay) {
    return (
      <DatePicker
        value={datePart}
        min={minDate}
        onChange={handleDateChange}
        disabled={disabled}
      />
    );
  }

  return (
    <div className="event-datetime-fields">
      <div className="event-date-field">
        <DatePicker
          value={datePart}
          min={minDate}
          onChange={handleDateChange}
          disabled={disabled}
        />
      </div>
      <input
        type="time"
        aria-label="Uhrzeit"
        value={timePart}
        disabled={disabled}
        onChange={(e) => handleTimeChange(e.target.value)}
        className="form-input form-time-input"
      />
    </div>
  );
}

// ── Hauptkomponente ───────────────────────────────────────────────────────────

export function EventFormModal({
  calendars: allCalendars,
  events = [],
  onClose,
  onSaved,
  ...props
}: Props) {
  const { showToast } = useToast();
  const user = useStore(s => s.user);
  const calendars = allCalendars.filter(c => c.can_write !== false);

  const isEdit = props.mode === "edit";
  const existingEvent = isEdit ? props.event : undefined;
  const duplicateFrom = props.mode === "create" ? props.duplicateFrom : undefined;
  const prefillEvent = existingEvent ?? duplicateFrom;

  const [editScope, setEditScope] = useState<EditScope | null>(
    isEdit && existingEvent?.is_recurring ? null : "all",
  );

  const defaultStartStr = prefillEvent
    ? prefillEvent.all_day
      ? toLocalDateValue(prefillEvent.start)
      : toLocalDatetimeValue(prefillEvent.start)
    : makeDefaultStart(props.mode === "create" ? props.defaultDate : undefined);

  const defaultEndStr = prefillEvent
    ? prefillEvent.all_day
      ? toLocalDateValue(prefillEvent.end, true)
      : toLocalDatetimeValue(prefillEvent.end)
    : addHour(defaultStartStr, user?.default_duration_minutes);

  const defaultCalId = prefillEvent
    ? prefillEvent.calendar_id
    : props.mode === "create" && props.defaultCalendarId
      ? props.defaultCalendarId
      : (calendars.find(c => c.id === user?.default_calendar_id)?.id ?? calendars[0]?.id ?? "");

  const [summary, setSummary] = useState(prefillEvent?.summary ?? "");
  const [calendarId, setCalendarId] = useState(calendars.some(c => c.id === defaultCalId) ? defaultCalId : calendars[0]?.id ?? "");
  const [reminders, setReminders] = useState<number[]>(prefillEvent
    ? prefillEvent.reminders ?? []
    : user?.default_reminder_minutes != null ? [user.default_reminder_minutes] : []);
  const [allDay, setAllDay] = useState(prefillEvent?.all_day ?? false);
  const [startStr, setStartStr] = useState(defaultStartStr);
  const [endStr, setEndStr] = useState(defaultEndStr);
  const [location, setLocation] = useState(prefillEvent?.location ?? "");
  const [description, setDescription] = useState(
    prefillEvent?.description ?? "",
  );
  const [duration, setDuration] = useState(prefillEvent && !prefillEvent.all_day ? (new Date(defaultEndStr).getTime() - new Date(defaultStartStr).getTime()) / 60000 : user?.default_duration_minutes ?? 60);
  const [saving, setSaving] = useState(false);

  const initialRrule = parseRrule(prefillEvent?.rrule);
  const [recurFreq, setRecurFreq] = useState<RecurFreq>(initialRrule.freq);
  const [recurUntil, setRecurUntil] = useState(initialRrule.until);
  const [recurCount, setRecurCount] = useState(initialRrule.count);
  const [recurEndMode, setRecurEndMode] = useState<"never" | "until" | "count">(
    initialRrule.count ? "count" : initialRrule.until ? "until" : "never"
  );
  const [recurExtraParts, setRecurExtraParts] = useState(initialRrule.extraParts);

  const summaryRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (editScope === null) return;
    const previous = document.activeElement as HTMLElement | null;
    const viewport = window.visualViewport;
    const resize = () => {
      const backdrop = dialogRef.current?.parentElement;
      if (backdrop && viewport) {
        backdrop.style.height = `${viewport.height}px`;
        backdrop.style.top = `${viewport.offsetTop}px`;
      }
    };
    resize();
    viewport?.addEventListener("resize", resize);
    viewport?.addEventListener("scroll", resize);
    return () => {
      viewport?.removeEventListener("resize", resize);
      viewport?.removeEventListener("scroll", resize);
      previous?.focus();
    };
  }, [editScope]);

  useEffect(() => {
    if (editScope !== null) summaryRef.current?.focus();
  }, [editScope]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [onClose]);

  const handleAllDayToggle = () => {
    if (!allDay) {
      setStartStr(startStr.slice(0, 10));
      setEndStr(endStr.slice(0, 10));
    } else {
      setStartStr(`${startStr}T09:00`);
      setEndStr(addHour(`${startStr}T09:00`, duration));
    }
    setAllDay((v) => !v);
  };

  const handleStartChange = (val: string) => {
    setStartStr(val);
    if (!allDay && Number.isFinite(new Date(val).getTime())) setEndStr(addHour(val, duration));
    if (allDay && val > endStr) setEndStr(val);
  };

  const buildPayload = (): CreateEventPayload => ({
    calendar_id: calendarId,
    summary: summary.trim(),
    start: prefillEvent && allDay === prefillEvent.all_day && startStr === defaultStartStr
      ? prefillEvent.start : allDay ? startStr : localDatetimeToISO(startStr),
    end: prefillEvent && allDay === prefillEvent.all_day && endStr === defaultEndStr
      ? prefillEvent.end : allDay
      ? (() => {
          const [y, m, d] = endStr.split("-").map(Number);
          const dt = new Date(y, m - 1, d + 1);
          const pad = (n: number) => String(n).padStart(2, "0");
          return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
        })()
      : localDatetimeToISO(endStr),
    all_day: allDay,
    location: location === prefillEvent?.location ? location : location.trim() || null,
    description: description === prefillEvent?.description ? description : description.trim() || null,
    reminders,
    rrule: allDay === prefillEvent?.all_day && recurFreq === initialRrule.freq && recurUntil === initialRrule.until && recurCount === initialRrule.count && recurExtraParts === initialRrule.extraParts
      ? prefillEvent?.rrule ?? null : buildRrule(recurFreq, recurUntil, recurCount, recurExtraParts, allDay),
  });

  const overlap = useMemo(() => {
    if (allDay || !startStr || !endStr) return null;
    const candStart = new Date(localDatetimeToISO(startStr)).getTime();
    const candEnd = new Date(localDatetimeToISO(endStr)).getTime();
    if (!(candEnd > candStart)) return null;

    for (const other of events) {
      if (other.all_day) continue;
      if (existingEvent && other.uid === existingEvent.uid) continue;
      const otherStart = new Date(other.start).getTime();
      const otherEnd = new Date(other.end).getTime();
      if (otherStart < candEnd && otherEnd > candStart) {
        const pad = (n: number) => String(n).padStart(2, "0");
        const d = new Date(other.start);
        const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
        return { summary: other.summary, time };
      }
    }
    return null;
  }, [allDay, startStr, endStr, events, existingEvent]);

  const interval = Number(rulePart(recurExtraParts, 'INTERVAL') || 1);
  const monthDay = Number(rulePart(recurExtraParts, 'BYMONTHDAY') || 1);
  const recurrenceValid = recurFreq === "none" || (Number.isInteger(interval) && interval >= 1 && interval <= 999 &&
    (recurEndMode !== "count" || (Number.isInteger(Number(recurCount)) && Number(recurCount) >= 1)) &&
    (recurEndMode !== "until" || (recurUntil.length === 10 && recurUntil >= startStr.slice(0,10))) &&
    (recurFreq !== 'MONTHLY' || !/^\d+$/.test(rulePart(recurExtraParts,'BYMONTHDAY')) || (monthDay >= 1 && monthDay <= 31)));

  const handleSubmit = useCallback(async () => {
    if (!summary.trim() || !calendarId) return;
    setSaving(true);
    try {
      if (!recurrenceValid) return;
      const payload = buildPayload();
      let uid: string;
      let savedEvent: CalendarEvent;
      let newUid: string | undefined;

      if (isEdit) {
        const result = await updateEvent(existingEvent!.uid, {
          ...payload,
          etag: existingEvent!.etag!,
          ...(editScope === "single" && existingEvent!.recurrence_id
            ? { recurrence_id: existingEvent!.recurrence_id }
            : {}),
          ...(editScope === "future" && existingEvent!.recurrence_id
            ? { recurrence_id: existingEvent!.recurrence_id, mode: "future" as const }
            : {}),
        });
        uid = result.uid;
        newUid = result.new_uid;
        savedEvent = {
          ...existingEvent!,
          ...payload,
          uid,
          all_day: payload.all_day ?? false,
          location: payload.location ?? undefined,
        };
      } else {
        const result = await createEvent(payload);
        uid = result.uid;
        savedEvent = {
          uid,
          calendar_id: payload.calendar_id,
          summary: payload.summary,
          start: payload.start,
          end: payload.end,
          all_day: payload.all_day ?? false,
          location: payload.location ?? undefined,
          description: payload.description,
          reminders: payload.reminders,
          etag: null,
          is_recurring: !!payload.rrule,
          rrule: payload.rrule,
        };
      }

      showToast(isEdit ? "Termin gespeichert" : "Termin erstellt", "success");
      onSaved(uid, savedEvent, isEdit ? editScope ?? undefined : undefined, newUid);
      onClose();
    } catch (err) {
      const writeErr = err as WriteError;
      showToast(describeWriteError(writeErr), "error");
      if (writeErr.type === "conflict") onClose();
    } finally {
      setSaving(false);
    }
  }, [
    summary,
    calendarId,
    allDay,
    startStr,
    endStr,
    location,
    description,
    reminders,
    recurCount,
    recurExtraParts,
    recurFreq,
    recurUntil,
    recurEndMode,
    recurrenceValid,
    isEdit,
    existingEvent,
    editScope,
    showToast,
    onSaved,
    onClose,
  ]);

  const canSave = (allDay || isEdit || (Number.isInteger(duration) && duration > 0)) && Number.isFinite(new Date(startStr).getTime()) && Number.isFinite(new Date(endStr).getTime()) && (allDay ? endStr >= startStr : endStr > startStr) && recurrenceValid && summary.trim().length > 0 && calendars.some(c => c.id === calendarId);

  if (editScope === null) {
    return (
      <ScopeDialog
        onSelect={(scope) => setEditScope(scope)}
        onCancel={onClose}
      />
    );
  }

  return (
    <div
      className="modal-backdrop event-form-backdrop"
      onClick={(e) => e.target === e.currentTarget && onClose()}
    >
      <div ref={dialogRef} className="form-modal event-form" onKeyDown={e => {
        if (e.key !== "Tab") return;
        const elements = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), summary')).filter(el => el.getClientRects().length > 0);
        const first = elements[0], last = elements[elements.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
        if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
      }} role="dialog" aria-modal="true" aria-labelledby="event-form-title">
        {/* Header */}
        <div className="form-modal-header">
          <h2 id="event-form-title" className="form-modal-title">
            {isEdit ? "Termin bearbeiten" : duplicateFrom ? "Termin duplizieren" : "Neuer Termin"}
          </h2>
          <button
            className="form-modal-close"
            onClick={onClose}
            aria-label="Schließen"
          >
            ×
          </button>
        </div>

        <div className="event-form-body">
        <fieldset className="event-calendars">
          <legend className="form-label">Kalender</legend>
          <div className="event-calendar-list">
            {calendars.map(cal => <button type="button" key={cal.id}
              className="event-calendar-choice" aria-pressed={calendarId === cal.id}
              disabled={isEdit && existingEvent?.is_recurring}
              onClick={() => { setCalendarId(cal.id); summaryRef.current?.focus(); }}>
              <span className="event-calendar-dot" style={{ background: cal.color }} /><span className="event-calendar-name">{cal.name}</span>
            </button>)}
          </div>
          {!calendars.length && <p role="alert">Kein beschreibbarer Kalender verfügbar.</p>}
          {isEdit && existingEvent?.is_recurring && <p className="form-hint">Wiederkehrende Termine können den Kalender nicht wechseln.</p>}
        </fieldset>
        {/* Titel */}
        <div className="form-field">
          <label className="form-label" htmlFor="event-summary">
            Titel *
          </label>
          <input
            id="event-summary"
            ref={summaryRef}
            className="form-input"
            value={summary}
            onChange={(e) => setSummary(e.target.value)}
            onKeyDown={(e) =>
              e.key === "Enter" && canSave && !saving && handleSubmit()
            }
            placeholder="Terminbezeichnung"
          />
        </div>

        {/* Datum/Zeit-Sektion */}
        <div className="form-section">
          <div className="form-section-head">
            <span className="form-label">Datum &amp; Zeit</span>
            <label className="form-toggle">
              <input
                type="checkbox"
                className="form-toggle-checkbox"
                checked={allDay}
                onChange={handleAllDayToggle}
              />
              <span className="form-toggle-label">Ganztägig</span>
            </label>
          </div>
          <div className="form-date-row">
            <span className="form-date-row-label">Datum{!allDay && " / Beginn"}</span>
            <div className="event-date-field">
              <DateTimeField
                value={startStr}
                allDay={allDay}
                onChange={handleStartChange}
              />
            </div>
          </div>
          {!allDay && !isEdit ? <div className="form-date-row">
            <label className="form-date-row-label" htmlFor="event-duration">Dauer</label>
            <div className="event-duration-fields">
            <div className="event-duration-input">
            <input id="event-duration" type="number" min="1" step="1" aria-describedby="event-duration-unit event-end-time" className="form-input event-duration" value={duration}
              onChange={e => { const minutes = Number(e.target.value); setDuration(minutes); if (minutes > 0 && startStr) setEndStr(addHour(startStr, minutes)); }} />
            <span id="event-duration-unit">Minuten</span>
            </div>
            <span id="event-end-time" className="event-end-time">Ende <strong>{endStr.slice(11,16)} Uhr</strong>{endStr.slice(0,10) !== startStr.slice(0,10) ? ` (${endStr.slice(0,10).split("-").reverse().join(".")})` : ""}</span>
            </div>
          </div> : <>
          <div className="form-date-row">
            <span className="form-date-row-label">Bis</span>
            <div className="event-date-field">
              <DateTimeField
                value={endStr}
                allDay={allDay}
                min={startStr.slice(0, 10)}
                onChange={val => { setEndStr(val); if (!allDay) setDuration((new Date(val).getTime() - new Date(startStr).getTime()) / 60000); }}
              />
            </div>
          </div>
          </>}
          {overlap && (
            <p className="form-hint">
              Kollidiert mit: {overlap.summary}, {overlap.time}
            </p>
          )}
        </div>

        <details className="event-more-options">
          <summary>Weitere Optionen
            <span className="form-hint">{[recurFreq !== "none" && "Wiederholung", location && "Ort", reminders.length > 0 && `${reminders.length} Erinnerung(en): ${reminders.map(n => n === 0 ? "zum Beginn" : `${n} Min. vorher`).join(", ")}`, description && "Beschreibung"].filter(Boolean).join(" · ")}</span>
          </summary>
        {/* Wiederholung */}
        <div className="form-section">
          <label className="form-label">Wiederholung</label>
          <div className="form-field">
            <label className="form-sublabel" htmlFor="event-recur-freq">
              Häufigkeit
            </label>
            <select
              id="event-recur-freq"
              className="form-select"
              value={recurFreq}
              onChange={(e) => {
                setRecurFreq(e.target.value as RecurFreq);
                if (e.target.value === "none") {
                  setRecurUntil("");
                  setRecurCount("");
                  setRecurEndMode("never");
                }
                setRecurExtraParts("");
              }}
              disabled={editScope === "single"}
            >
              {(Object.keys(FREQ_LABELS) as RecurFreq[]).map((f) => (
                <option key={f} value={f}>
                  {FREQ_LABELS[f]}
                </option>
              ))}
            </select>
          </div>

          <RecurrenceFields freq={recurFreq} parts={recurExtraParts} onChange={setRecurExtraParts} disabled={editScope === "single"} start={startStr} />

          {recurFreq !== "none" && (
            <div className="form-field">
              <label className="form-sublabel" htmlFor="event-recur-end-mode">
                Ende
              </label>
              <select
                id="event-recur-end-mode"
                className="form-select"
                value={recurEndMode}
                onChange={(e) => {
                  const mode = e.target.value as "never" | "until" | "count";
                  setRecurEndMode(mode);
                  if (mode !== "until") setRecurUntil("");
                  if (mode !== "count") setRecurCount("");
                }}
                disabled={editScope === "single"}
              >
                <option value="never">Kein Enddatum</option>
                <option value="until">Endet am</option>
                <option value="count">Nach Anzahl Wiederholungen</option>
              </select>
            </div>
          )}

          {recurFreq !== "none" && recurEndMode === "until" && (
            <div className="form-field">
              <DatePicker
                value={recurUntil}
                min={startStr.slice(0, 10)}
                onChange={setRecurUntil}
                disabled={editScope === "single"}
              />
            </div>
          )}

          {recurFreq !== "none" && recurEndMode === "count" && (
            <div className="form-field">
              <input
                type="number"
                min={1}
                step={1}
                className="form-input"
                placeholder="Anzahl Wiederholungen"
                aria-label="Anzahl Wiederholungen"
                value={recurCount}
                onChange={(e) => setRecurCount(e.target.value)}
                disabled={editScope === "single"}
              />
            </div>
          )}

          {(editScope === "single") && (
            <p className="form-recur-note">
              Die Wiederholung kann für einen einzelnen Termin nicht geändert werden.
            </p>
          )}
        </div>

        {/* Ort */}
        <div className="form-field">
          <label className="form-label" htmlFor="event-location">
            Ort
          </label>
          <input
            id="event-location"
            className="form-input"
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            placeholder="Optional"
          />
        </div>

        {/* Beschreibung */}
        <div className="form-field">
          <fieldset className="reminder-options">
            <legend className="form-label">Erinnerungen</legend>
            {[...new Set([0,5,15,30,60,1440,10080,...reminders])].sort((a,b) => a-b).map(n => <label key={n}>
              <input type="checkbox" checked={reminders.includes(n)} disabled={!reminders.includes(n) && reminders.length >= 5} onChange={e => setReminders(e.target.checked ? [...reminders,n] : reminders.filter(value => value !== n))} />
              {n === 0 ? "Zum Beginn" : n >= 1440 ? `${n/1440} Tage vorher` : `${n} Minuten vorher`}
            </label>)}
          </fieldset>
          <p className="form-hint">Bis zu fünf Erinnerungen über deine verbundene Kalender-App.</p>
          {calendars.length === 0 && <p role="alert">Kein beschreibbarer Kalender verfügbar.</p>}
          <label className="form-label" htmlFor="event-description">
            Beschreibung
          </label>
          <textarea
            id="event-description"
            className="form-textarea"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="Optional"
          />
        </div>

        </details>
        </div>
        {/* Footer */}
        <div className="form-modal-footer">
          <button className="btn-secondary" onClick={onClose}>
            Abbrechen
          </button>
          <button
            className="btn-primary"
            onClick={handleSubmit}
            disabled={!canSave || saving}
          >
            {saving && <span className="btn-spinner" aria-hidden="true" />}
            {saving ? "Speichert…" : "Speichern"}
          </button>
        </div>
      </div>
    </div>
  );
}
