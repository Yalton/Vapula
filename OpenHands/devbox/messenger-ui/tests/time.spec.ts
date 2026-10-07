import { expect, test } from "@playwright/test";
import { clockTime, duration, fullTime, relativeTime, shortDuration, when } from "../src/time";

// Local-time dates, so the expectations hold in any time zone.
const now = new Date(2026, 9, 5, 15, 30).getTime();
const at = (month: number, day: number, hour = 12, minute = 0, year = 2026) => new Date(year, month - 1, day, hour, minute).getTime();

test("when reads ISO times with or without a zone, else NaN", () => {
  expect(when("2026-10-01T10:00:00Z")).toBe(Date.UTC(2026, 9, 1, 10));
  expect(when("2026-10-01T10:00:00")).toBe(Date.UTC(2026, 9, 1, 10));
  expect(when("2026-10-01T12:00:00+02:00")).toBe(Date.UTC(2026, 9, 1, 10));
  expect(when(undefined)).toBeNaN();
  expect(when("nope")).toBeNaN();
});

test("relativeTime is relative within a week, then a short date", () => {
  expect(relativeTime(now - 20_000, now, "en-US")).toBe("just now");
  expect(relativeTime(now + 5_000, now, "en-US")).toBe("just now");
  expect(relativeTime(now - 5 * 60_000, now, "en-US")).toBe("5 min ago");
  expect(relativeTime(now - 3 * 3_600_000, now, "en-US")).toBe("3 h ago");
  expect(relativeTime(at(10, 4, 23, 50), now, "en-US")).toBe("Yesterday");
  expect(relativeTime(at(10, 1), now, "en-US")).toBe("Thu");
  expect(relativeTime(at(9, 20), now, "en-US")).toBe("Sep 20");
  expect(relativeTime(at(12, 30, 12, 0, 2025), now, "en-US")).toBe("Dec 30, 2025");
  expect(relativeTime(NaN, now, "en-US")).toBe("");
});

test("clockTime drops the date today and the year this year", () => {
  expect(clockTime(at(10, 5, 9, 5), now, "en-US")).toBe("9:05 AM");
  expect(clockTime(at(10, 3, 14, 5), now, "en-US")).toBe("Oct 3, 2:05 PM");
  expect(clockTime(at(12, 30, 8, 0, 2025), now, "en-US")).toBe("Dec 30, 2025, 8:00 AM");
  expect(clockTime(NaN, now, "en-US")).toBe("");
});

test("fullTime has the date and the time", () => {
  expect(fullTime(at(10, 3, 14, 5), "en-US")).toBe("Oct 3, 2026, 2:05 PM");
  expect(fullTime(NaN, "en-US")).toBe("");
});

test("duration rounds to the largest useful units", () => {
  expect(duration(0)).toBe("0 s");
  expect(duration(45_400)).toBe("45 s");
  expect(duration(12 * 60_000 + 30_000)).toBe("12 min");
  expect(duration(65 * 60_000)).toBe("1 h 5 min");
  expect(duration(2 * 3_600_000)).toBe("2 h");
  expect(duration(-1)).toBe("");
  expect(duration(NaN)).toBe("");
});

test("shortDuration is compact enough for a graph box", () => {
  const m = 60_000;
  expect([0, 59_000, 4 * m, 59 * m, 60 * m, 125 * m, 26 * 60 * m, 48 * 60 * m].map(shortDuration))
    .toEqual(["<1m", "<1m", "4m", "59m", "1h", "2h 5m", "1d 2h", "2d"]);
  expect([NaN, -1].map(shortDuration)).toEqual(["", ""]);
});
