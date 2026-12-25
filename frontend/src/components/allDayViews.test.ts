// Jede Ansicht zeigt einen Ganztagstermin genau an seinen belegten Tagen.
// Gerendert wird das echte Markup der Komponenten, ohne DOM-Umgebung.
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { CalendarEvent } from "../types";
import AgendaView from "./AgendaView";
import DayView from "./DayView";
import { MonthView } from "./MonthView";
import WeekView from "./WeekView";
import { formatAllDayRange } from "../utils/datetime";

const make = (start: string, end: string, all_day = true): CalendarEvent => ({
  uid: "tree", calendar_id: "waste", summary: "Weihnachtsbaum", start, end, all_day,
  location: null, etag: null, description: null, is_recurring: false, recurrence_id: null,
  rrule: null, can_write: false,
} as unknown as CalendarEvent);

const calendars = [{ id: "waste", name: "Abfuhr", color: "#ff6600", can_write: false }];
const noop = () => {};

function render(view: unknown, date: Date, event: CalendarEvent): string {
  return renderToStaticMarkup(createElement(view as ComponentType<Record<string, unknown>>, {
    currentDate: date, year: date.getFullYear(), month: date.getMonth(), today: date,
    events: [event], calendars, visibleCalendarIds: new Set(["waste"]),
    onEventClick: noop, onDayClick: noop, onDayOpen: noop, onEventResize: noop,
  }));
}
const count = (html: string, needle: string) => html.split(needle).length - 1;

const one = make("2027-01-12", "2027-01-13");
const three = make("2027-01-12", "2027-01-15");
const timed = make("2027-01-12T00:00:00+01:00", "2027-01-13T00:00:00+01:00", false);
const day = (d: number) => new Date(2027, 0, d);

describe("Ganztagstermine in den Ansichten", () => {
  it("Tagesansicht: nur an belegten Tagen, im Ganztagsbereich", () => {
    expect(count(render(DayView, day(12), one), "day-allday-event-text")).toBe(1);
    expect(render(DayView, day(11), one)).not.toContain("Weihnachtsbaum");
    expect(render(DayView, day(13), one)).not.toContain("Weihnachtsbaum");
    expect(render(DayView, day(14), three)).toContain("Weihnachtsbaum");
    expect(render(DayView, day(15), three)).not.toContain("Weihnachtsbaum");
  });

  it("Wochenansicht: ein Eintrag je belegtem Tag", () => {
    expect(count(render(WeekView, day(12), one), "week-allday-event-text")).toBe(1);
    expect(count(render(WeekView, day(12), three), "week-allday-event-text")).toBe(3);
  });

  it("Monatsansicht: ein Block je belegtem Tag, ohne Uhrzeit", () => {
    const html = render(MonthView, day(12), one);
    expect(count(html, "event-item--block")).toBe(1);
    expect(html).not.toContain("event-item--continues");
    expect(html).not.toContain("event-time");
    expect(count(render(MonthView, day(12), three), "event-item--block")).toBe(3);
  });

  it("Agenda: belegte Tage mit der Angabe Ganztägig", () => {
    expect(count(render(AgendaView, day(10), one), "Ganztägig")).toBe(1);
    expect(count(render(AgendaView, day(10), three), "Ganztägig")).toBe(3);
  });

  it("zeitgebundene Termine landen nicht im Ganztagsbereich", () => {
    expect(render(DayView, day(12), timed)).not.toContain("day-allday-event-text");
    expect(render(WeekView, day(12), timed)).not.toContain("week-allday-event-text");
    expect(render(AgendaView, day(12), timed)).not.toContain("Ganztägig");
  });
});

describe("formatAllDayRange", () => {
  const long = { weekday: "long", day: "numeric", month: "long", year: "numeric" } as const;
  it("nennt bei einem Tag nur diesen Tag", () => {
    expect(formatAllDayRange("2027-01-12", "2027-01-13", long)).toBe("Dienstag, 12. Januar 2027");
  });
  it("nennt den letzten belegten Tag, auch über die Zeitumstellung", () => {
    expect(formatAllDayRange("2027-03-27", "2027-03-30", long))
      .toBe("Samstag, 27. März 2027 – Montag, 29. März 2027");
  });
});
