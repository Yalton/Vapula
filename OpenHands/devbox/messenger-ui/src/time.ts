/** Times for the UI, in the browser's own zone. Every function gives "" for an unusable time. */

const MINUTE = 60_000, HOUR = 60 * MINUTE, DAY = 24 * HOUR;

/** Milliseconds for an ISO time; a time without a zone is UTC (the agent server's). */
export function when(iso: unknown): number {
  if (typeof iso !== "string") return NaN;
  return Date.parse(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
}

function startOfDay(ms: number) {
  const d = new Date(ms);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

function sameYear(a: number, b: number) {
  return new Date(a).getFullYear() === new Date(b).getFullYear();
}

function shortDate(ms: number, now: number, locale?: string) {
  return new Date(ms).toLocaleDateString(locale, { month: "short", day: "numeric", ...(sameYear(ms, now) ? {} : { year: "numeric" }) });
}

/** "just now", "5 min ago", "3 h ago", "Yesterday", a weekday within a week, else "Sep 20". */
export function relativeTime(ms: number, now = Date.now(), locale?: string): string {
  if (Number.isNaN(ms)) return "";
  const ago = now - ms;
  if (ago < MINUTE) return "just now";
  if (ago < HOUR) return `${Math.floor(ago / MINUTE)} min ago`;
  if (ago < DAY && startOfDay(ms) === startOfDay(now)) return `${Math.floor(ago / HOUR)} h ago`;
  const days = Math.round((startOfDay(now) - startOfDay(ms)) / DAY);  // round: a DST day is 23 or 25 h
  if (days === 1) return "Yesterday";
  if (days < 7) return new Date(ms).toLocaleDateString(locale, { weekday: "short" });
  return shortDate(ms, now, locale);
}

/** The time of day, with the date when not today and the year when not this year. */
export function clockTime(ms: number, now = Date.now(), locale?: string): string {
  if (Number.isNaN(ms)) return "";
  const time = new Date(ms).toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });
  return startOfDay(ms) === startOfDay(now) ? time : `${shortDate(ms, now, locale)}, ${time}`;
}

/** The full local date and time, for a tooltip. */
export function fullTime(ms: number, locale?: string): string {
  if (Number.isNaN(ms)) return "";
  return new Date(ms).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
}

/** "45 s", "12 min", "1 h 5 min". */
export function duration(ms: number): string {
  if (!(ms >= 0)) return "";
  if (ms < MINUTE) return `${Math.floor(ms / 1000)} s`;
  if (ms < HOUR) return `${Math.floor(ms / MINUTE)} min`;
  const hours = Math.floor(ms / HOUR), minutes = Math.floor((ms % HOUR) / MINUTE);
  return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
}

/** "<1m", "4m", "2h 5m", "1d 2h": how long, short enough for a graph box. */
export function shortDuration(ms: number): string {
  if (!(ms >= 0)) return "";
  if (ms < MINUTE) return "<1m";
  if (ms < HOUR) return `${Math.floor(ms / MINUTE)}m`;
  const [big, bigUnit, small, smallUnit] = ms < DAY
    ? [Math.floor(ms / HOUR), "h", Math.floor((ms % HOUR) / MINUTE), "m"]
    : [Math.floor(ms / DAY), "d", Math.floor((ms % DAY) / HOUR), "h"];
  return small ? `${big}${bigUnit} ${small}${smallUnit}` : `${big}${bigUnit}`;
}
