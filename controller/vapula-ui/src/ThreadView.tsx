import { FormEvent, ReactNode, useEffect, useId, useMemo, useRef, useState } from "react";
import { EventMessage, shouldRenderEvent } from "#/components/conversation-events/chat";
import { ArrowLeft, ArrowUp, CheckCircle2, ChevronDown, CircleAlert, ExternalLink, Gauge, GitBranch, LoaderCircle, MessagesSquare, RotateCcw, Square, Trash2, UserRoundCog, X } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Activity, api, ApiError, CachedEvent, Contact, Goal, isAuthLost, LiveUsage, OwnerMessage, PastGate, stream, Thread } from "./api";
import { PastGateSelect } from "./NewTask";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";
import { PieceGraph } from "./PieceGraph";
import { ImagePreview } from "#/components/features/images/image-preview";
import { ChangeTeam, stateLabel } from "./TeamJobs";
import { tierOf } from "./TeamForm";
import { type Actor, AGENT_MESSAGE, addressLabel, contactFor, eventActor, latestSnapshots, messageTouches, nestChildren, pieceOpen, toolSummary } from "./timeline";
import { clockTime, duration, fullTime, shortDuration, when } from "./time";


type Entry =
  | { kind: "event"; at: number; event: CachedEvent["event"]; seq: number; series: number; bead_seq: number; origin?: CachedEvent["origin"]; index: number; actor: Actor | null; sectionStart?: boolean }
  | { kind: "message"; at: number; message: OwnerMessage; key: number };
type EventEntry = Extract<Entry, { kind: "event" }>;
type DisplayEntry = Entry
  | { kind: "activity"; events: EventEntry[]; series: number; bead_seq: number; actor: Actor | null; sectionStart?: boolean }
  | { kind: "tokens"; events: EventEntry[]; series: number; bead_seq: number; actor: Actor | null; sectionStart?: boolean };

const benignFallback = /^Warning: Falling back from WebSockets to HTTPS transport\. unexpected status 403 Forbidden: protocol upgrade not allowed, url: wss?:\/\/[^\s]+\/v1\/responses\s*/;
const openCodeTypes = new Set(["token", "tool_call", "step_start", "step_finish", "error", "compaction", "execution_complete"]);
/** A team lead's message to the owner (SAY_TYPE in vapula/team_engine.py). */
const SAY = "fleet.say";
/** The prompt a worker was started on, once per attempt (PROMPT_TYPE in vapula/worker_events.py). */
const PROMPT = "fleet.prompt";

/** Keep the stored event intact; omit a known broker transport notice from the UI. */
function displayEvent(event: CachedEvent["event"]): CachedEvent["event"] {
  const action = event.action;
  if (event.kind !== "ActionEvent" || !action || typeof action !== "object") return event;
  const details = action as Record<string, unknown>;
  if (details.kind !== "FinishAction" || typeof details.message !== "string") return event;
  const message = details.message.replace(benignFallback, "");
  return message === details.message ? event : { ...event, action: { ...details, message } };
}

/** Agent events and the owner's messages in one timeline, ordered by time; a team job's events carry who wrote them. */
function timeline(visible: CachedEvent[], messages: OwnerMessage[], thread: Thread | null): Entry[] {
  const entries: Entry[] = visible.map(({ event, seq, series, bead_seq, origin, role, piece_id }, index) => ({ kind: "event", at: when(event.timestamp), event, seq, series, bead_seq, origin, index,
    actor: eventActor(role, piece_id, thread?.team, thread?.pieces, seq) }));
  messages.forEach((message, key) => entries.push({ kind: "message", at: when(message.created_at), message, key }));
  // Stable: anything without a usable time keeps its place relative to its own kind.
  let previousSection: string | undefined;
  // At the same time, an attempt's prompt comes before what the worker did with it.
  const rank = (entry: Entry) => entry.kind === "event" && entry.event.type === PROMPT ? 0 : 1;
  return entries
    .map((entry, order) => ({ entry, order }))
    .sort((a, b) => (Number.isNaN(a.entry.at) || Number.isNaN(b.entry.at) ? a.order - b.order
      : a.entry.at - b.entry.at || rank(a.entry) - rank(b.entry) || a.order - b.order))
    .map(({ entry }) => {
      if (entry.kind !== "event") return entry;
      const section = `${entry.series}:${entry.bead_seq}`;
      const sectionStart = section !== previousSection;
      previousSection = section;
      return { ...entry, sectionStart };
    });
}

function contentText(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map((part) => typeof part === "string" ? part
    : part && typeof part === "object" && "text" in part ? String(part.text ?? "") : "").join("");
  return "";
}

function agentText(event: CachedEvent["event"]): string {
  if (event.type === SAY) return contentText(event.text);
  if (event.type === "error") return `Error: ${contentText(event.error) || "Unknown agent error"}`;
  if (event.kind === "AgentErrorEvent") return `Error: ${contentText(event.error) || "Unknown agent error"}`;
  if (event.kind === "MessageEvent") {
    const message = event.llm_message as { role?: string; content?: unknown } | undefined;
    const content = message?.content;
    const textOnly = typeof content === "string" || (Array.isArray(content) && content.every((part) =>
      typeof part === "string" || (part && typeof part === "object" && (part.type === "text" || part.type == null) && typeof part.text === "string")));
    return message?.role === "assistant" && textOnly ? contentText(content) : "";
  }
  if (event.kind === "ActionEvent") {
    const action = event.action as { kind?: string; message?: unknown } | undefined;
    return action?.kind === "FinishAction" ? contentText(action.message) : "";
  }
  return "";
}

function isConversationEvent(event: CachedEvent["event"]) {
  return event.type === "fleet.screenshot" || event.type === PROMPT || event.type === AGENT_MESSAGE || event.kind === "MessageEvent" || event.kind === "StreamingDeltaEvent" || Boolean(agentText(event));
}

function screenshotId(event: CachedEvent["event"]): number | null {
  return event.type === "fleet.screenshot" && typeof event.attempt_id === "number" &&
    Number.isSafeInteger(event.attempt_id) && event.attempt_id > 0 ? event.attempt_id : null;
}

function isUserMessage(event: CachedEvent["event"]) {
  return event.kind === "MessageEvent" && (event.llm_message as { role?: string } | undefined)?.role === "user";
}

function activityLabel(event: CachedEvent["event"]): string {
  if (event.kind === "ActionEvent") {
    const action = event.action as { command?: string; kind?: string; path?: string } | undefined;
    return action?.command ? `Ran ${action.command}` : action?.path ? `Edited ${action.path}` : `Tool: ${action?.kind ?? "action"}`;
  }
  if (event.kind === "ObservationEvent") return "Tool result";
  if (event.type === "tool_call") return `${String(event.tool ?? "Tool")} · ${String(event.status ?? "working")}`;
  return String(event.type ?? event.kind ?? "Update").replaceAll("_", " ");
}

const sameActor = (a: Actor | null, b: Actor | null) => a?.label === b?.label && a?.agent === b?.agent;

function groupEntries(entries: Entry[]): DisplayEntry[] {
  const grouped: DisplayEntry[] = [];
  for (const entry of entries) {
    if (entry.kind === "message" || isConversationEvent(entry.event)) { grouped.push(entry); continue; }
    const kind = entry.event.type === "token" ? "tokens" : "activity";
    const previous = grouped[grouped.length - 1];
    if (previous && (previous.kind === "activity" || previous.kind === "tokens") && previous.kind === kind
      && previous.series === entry.series && previous.bead_seq === entry.bead_seq && !entry.sectionStart && sameActor(previous.actor, entry.actor)) {
      previous.events.push(entry);
    } else if (kind === "tokens") grouped.push({ kind: "tokens", events: [entry], series: entry.series, bead_seq: entry.bead_seq, actor: entry.actor, sectionStart: entry.sectionStart });
    else grouped.push({ kind: "activity", events: [entry], series: entry.series, bead_seq: entry.bead_seq, actor: entry.actor, sectionStart: entry.sectionStart });
  }
  return grouped;
}

/** A small time of day with the full date and time as its tooltip; nothing for an unusable time. */
function Stamp({ at, className = "" }: { at: number; className?: string }) {
  if (Number.isNaN(at)) return null;
  return <time data-testid="stamp" dateTime={new Date(at).toISOString()} title={fullTime(at)} className={`shrink-0 tabular-nums ${className}`}>{clockTime(at)}</time>;
}

type Span = { start: number; end: number };

/** First and last event time of each series:bead section, in timeline order. */
function sectionSpans(entries: Entry[]): Map<string, Span> {
  const spans = new Map<string, Span>();
  for (const entry of entries) {
    if (entry.kind !== "event" || Number.isNaN(entry.at)) continue;
    const key = `${entry.series}:${entry.bead_seq}`;
    const span = spans.get(key);
    if (!span) spans.set(key, { start: entry.at, end: entry.at });
    else { span.start = Math.min(span.start, entry.at); span.end = Math.max(span.end, entry.at); }
  }
  return spans;
}

function sectionLabel(thread: Thread, series: number, beadSeq: number) {
  const plan = thread.bead_plans?.find((p) => p.series === series);
  const title = plan?.beads.find((b) => b.seq === beadSeq)?.title ?? "";
  return beadSeq === 0 ? `Planning · series ${series + 1}` :
    `Bead ${beadSeq}/${plan?.beads.length ?? 0}: ${title} · series ${series + 1}`;
}

function eventBody(event: CachedEvent["event"], all: CachedEvent["event"][], index: number, visibleLength: number) {
  return openCodeTypes.has(String(event.type ?? "")) ? <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-(--surface-sunken) p-3 text-xs text-slate-300">{String(event.output ?? event.error ?? event.content ?? "").slice(0, 4000)}</pre> :
    <EventMessage event={event as never} messages={all as never} isLastMessage={index === visibleLength - 1} isInLast10Actions={index >= visibleLength - 10} />;
}

/** A Task subagent's own tool calls, collapsed under the task that started it. */
function ChildActivity({ events }: { events: { event: CachedEvent["event"] }[] }) {
  const [open, setOpen] = useState(false);
  return <details data-testid="child-activity" className="group/child mt-2 rounded-lg border border-white/8 bg-white/[.02]"
    onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2"><ChevronDown size={13} className="transition group-open/child:rotate-180" />
      <span>Subagent activity · {events.length} update{events.length === 1 ? "" : "s"}</span><span className="ml-auto truncate text-slate-500 max-sm:hidden">{toolSummary(events.map((item) => item.event))}</span></summary>
    {open && <div className="ml-3 space-y-3 border-l border-white/10 py-2 pl-3 pr-3">{events.map(({ event }) => <div key={String(event.id)} data-event-id={String(event.id)} className="min-w-0 overflow-hidden">
      <div className="mb-1 truncate text-xs text-slate-400">{activityLabel(event)}</div>
      {eventBody(event, [], 0, 0)}
    </div>)}</div>}
  </details>;
}

function ActivityBlock({ events, all, visibleLength, subagents, actor, defaultOpen = false }: { events: EventEntry[]; all: CachedEvent["event"][]; visibleLength: number; subagents: Map<string, { event: CachedEvent["event"] }[]>; actor: Actor | null; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  return <details className="activity-group group rounded-xl border border-white/8 bg-white/[.025] text-xs text-slate-400"
    open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="flex cursor-pointer list-none items-center gap-2 px-4 py-2.5"><ChevronDown size={15} className="transition group-open:rotate-180" />
      <span>{actor?.label ?? "Agent"} activity · {events.length} update{events.length === 1 ? "" : "s"}</span><span className="ml-auto truncate text-slate-500 max-sm:hidden">{toolSummary(events.map((item) => item.event)) || activityLabel(events[0].event)}</span>
      <Stamp at={events[0].at} className="text-slate-500 max-sm:ml-auto" /></summary>
    {open && <div className="space-y-3 border-t border-white/8 px-4 py-3">{events.map((item) => {
      const nested = item.event.type === "tool_call" && item.event.callId ? subagents.get(String(item.event.callId)) : undefined;
      return <div key={String(item.event.id)} data-event-id={String(item.event.id)} className="min-w-0 overflow-hidden">
        <div className="mb-1 truncate text-xs text-slate-400">{activityLabel(item.event)}</div>
        {eventBody(item.event, all, item.index, visibleLength)}
        {nested && <ChildActivity events={nested} />}
      </div>;
    })}</div>}
  </details>;
}

/** A message between the team's agents, or the owner's to one of them: "Clio · p2 → Lead" over its text.
 * Delivery is not shown: there are no read receipts yet. */
function AgentMessageRow({ event, at, seq, label }: { event: CachedEvent["event"]; at: number; seq: number; label: (address: string, seq?: number) => string }) {
  const from = label(String(event.from ?? ""), seq), to = label(String(event.to ?? ""), seq);
  return <div data-testid="agent-message" className="rounded-xl border border-white/8 bg-white/[.025] px-4 py-2 text-xs text-slate-400">
    <div className="flex min-w-0 items-center gap-2">
      <MessagesSquare size={14} aria-hidden="true" className="shrink-0 text-violet-300" />
      <span data-testid="agent-message-route" className="min-w-0 truncate font-medium text-slate-200">{from} → {to}</span>
      {event.urgent === true && <span data-testid="agent-message-urgent" className="shrink-0 rounded bg-rose-400/15 px-1.5 py-0.5 text-[11px] font-semibold text-rose-200">urgent</span>}
      <Stamp at={at} className="ml-auto text-[11px] text-slate-500" />
    </div>
    <div className="mt-1 whitespace-pre-wrap break-words pl-[22px] text-sm leading-6 text-slate-300">{contentText(event.text)}</div>
  </div>;
}

/** The prompt the worker was started on: its attempt's first message, folded when long. */
function KickoffPrompt({ text, at }: { text: string; at: number }) {
  const long = text.length > PROMPT_FOLD_CHARS || text.split("\n").length > PROMPT_FOLD_LINES;
  const [open, setOpen] = useState(!long);
  const id = useId();
  return <section data-testid="kickoff-prompt" aria-label="Prompt sent to the agent"
    className="rounded-2xl border border-white/10 bg-(--surface-card) px-4 py-3">
    <div className="mb-2 flex items-baseline gap-2 text-xs">
      <span className="rounded-md bg-violet-400/15 px-1.5 py-0.5 text-[11px] font-semibold uppercase tracking-[.12em] text-violet-200">Prompt</span>
      <span className="text-slate-400">sent to the agent when it started</span>
      <Stamp at={at} className="ml-auto text-[11px] text-slate-500" />
    </div>
    <div id={id} data-testid="kickoff-prompt-text" className={`whitespace-pre-wrap break-words font-mono text-xs leading-5 text-slate-200 ${open ? "" : "prompt-folded max-h-28 overflow-hidden"}`}>{text}</div>
    {long && <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}
      className="mt-2 inline-flex items-center gap-1 rounded-md text-xs text-violet-200 hover:text-white">
      <ChevronDown size={14} aria-hidden="true" className={`transition ${open ? "rotate-180" : ""}`} />{open ? "Show less" : "Show the whole prompt"}</button>}
  </section>;
}

const PROMPT_FOLD_CHARS = 600, PROMPT_FOLD_LINES = 8;
/** Past this long without a worker event, the indicator stops spinning and says so. */
const STALE_MS = 5 * 60_000;
const ACTIVITY_TICK_MS = 15_000;

/** The bottom-of-chat sign that the agent is working, from the newest worker event and the tool still running. */
function WorkingIndicator({ activity, fallback }: { activity: Activity; fallback: number }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ACTIVITY_TICK_MS);
    return () => clearInterval(t);
  }, []);
  // Before the first event, the thread's own last change stands in.
  const last = when(activity.last_event_at);
  const at = Number.isNaN(last) ? fallback : last;
  const idle = Math.max(0, now - at);
  const known = !Number.isNaN(at);
  const stale = known && idle >= STALE_MS;
  const doing = activity.tool ? `Running ${activity.tool}` : "Working";
  return <div data-testid="working-indicator" data-stale={stale ? "true" : "false"} role="status" aria-live="polite"
    className={`flex items-center gap-2.5 rounded-xl border px-4 py-2.5 text-sm ${stale ? "border-amber-300/20 bg-amber-300/7 text-amber-100" : "border-violet-300/15 bg-violet-300/7 text-violet-100"}`}>
    {stale ? <CircleAlert size={16} aria-hidden="true" className="shrink-0 text-amber-300" />
      : <LoaderCircle size={16} aria-hidden="true" className="shrink-0 animate-spin text-violet-300 motion-reduce:animate-none" />}
    <span className="min-w-0 break-words">{stale
      ? <>No activity for {shortDuration(idle)}{activity.tool ? ` · last tool ${activity.tool}` : ""}</>
      : <>{doing}{known ? ` · last activity ${idle < 60_000 ? "just now" : `${shortDuration(idle)} ago`}` : ""}</>}</span>
    {known && <span className="ml-auto shrink-0 text-xs text-slate-500" title={fullTime(at)}>{clockTime(at)}</span>}
  </div>;
}

// "publishing": the work is being checked or published; the page keeps polling so it sees the end.
const LIVE_STATES = ["starting", "planning", "running", "publishing"];
/** States with a worker busy on the thread, team states included (ACTIVE_STATES in vapula/server.py). */
const ACTIVE_STATES = [...LIVE_STATES, "leading", "final-review"];
const USAGE_POLL_MS = 10000;
const count = new Intl.NumberFormat();
const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });

/** Tokens the running worker has spent, against its broker budget when it has one. */
function LiveUsageBar({ usage }: { usage: LiveUsage }) {
  const used = usage.input_tokens + usage.output_tokens;
  const budget = usage.budget;
  const share = budget && budget > 0 ? Math.min(1, used / budget) : 0;
  const tone = share >= 0.9 ? "bg-rose-400" : share >= 0.7 ? "bg-amber-300" : "bg-violet-400";
  const detail = `in ${count.format(usage.input_tokens)} · out ${count.format(usage.output_tokens)} · ${count.format(usage.requests)} request${usage.requests === 1 ? "" : "s"}${usage.active ? ` · ${usage.active} open` : ""}${usage.denied ? ` · ${usage.denied} denied` : ""}`;
  return <div data-testid="live-usage" role="group" aria-label="Live token usage" className="flex items-center gap-3 border-b border-white/8 bg-(--surface-strip) px-5 py-2 text-xs text-slate-400">
    <Gauge size={14} className="shrink-0 text-violet-300" aria-hidden="true" />
    <span className="shrink-0 font-medium text-slate-300">Live usage</span>
    {budget ? <>
      <div className="h-1.5 w-28 shrink-0 overflow-hidden rounded bg-(--surface-track) max-sm:w-16" role="progressbar" aria-label="Token budget used"
        aria-valuemin={0} aria-valuemax={budget} aria-valuenow={Math.min(used, budget)}>
        <div className={`h-full rounded ${tone}`} style={{ width: `${Math.max(share * 100, used > 0 ? 2 : 0)}%` }} />
      </div>
      <span className="shrink-0 tabular-nums text-slate-200" title={`${count.format(used)} of ${count.format(budget)} tokens`}>{compact.format(used)} / {compact.format(budget)} tokens</span>
    </> : <span className="shrink-0 tabular-nums text-slate-200" title={`${count.format(used)} tokens, no token cap`}>{compact.format(used)} tokens</span>}
    <span className="min-w-0 truncate tabular-nums text-slate-500 max-md:hidden">{detail}</span>
  </div>;
}

// An open team job's message box can write to one agent (TEAM_FINISHED in vapula/store.py refuses the rest).
const teamOpen = (thread: Thread) => thread.kind === "team" && Boolean(thread.team)
  && !["done", "merged", "failed", "stopping", "stopped"].includes(thread.state);

/** A ticket thread's bead waits on the owner: its question, and a box to answer it.
 * The answer is kept on the bead and its agent's next run reads it (vap-kwlc). */
function OwnerAnswer({ threadId, question, onAnswered, onAuthLost }:
  { threadId: string; question: { bead: string; question: string }; onAnswered: () => void; onAuthLost: () => void }) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [notice, setNotice] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    setSending(true);
    setNotice("");
    api.message(threadId, text)
      .then(() => { setText(""); setNotice("Answer saved — the bead goes back to its agent"); onAnswered(); })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setNotice(err.message); })
      .finally(() => setSending(false));
  };
  return (
    <form onSubmit={submit} data-testid="owner-answer" className="border-t border-white/8 bg-(--surface-panel) px-4 py-4 sm:px-7">
      <div className="mx-auto max-w-4xl">
        <p className="mb-1 text-sm font-medium text-amber-200">{question.bead} is waiting on you</p>
        {question.question
          ? <div className="mb-3 max-h-56 overflow-y-auto whitespace-pre-wrap rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-200">{question.question}</div>
          : <p className="mb-3 text-sm text-slate-400">The agent's question is in the bead's notes.</p>}
        {notice && <p className="mb-2 text-sm text-amber-200" role="status">{notice}</p>}
        <div className="flex items-end gap-2 rounded-2xl border border-white/10 bg-(--surface-composer) p-1.5 focus-within:border-violet-300/50">
          <textarea aria-label="Answer" value={text} maxLength={4000} rows={3} onChange={(e) => setText(e.target.value)}
            className="min-w-0 flex-1 resize-y bg-transparent px-3 py-2 text-sm text-white outline-none placeholder:text-slate-400"
            placeholder="Answer the agent's questions…" />
          <button disabled={sending || !text.trim()} aria-label="Send answer" className="flex h-10 w-10 items-center justify-center rounded-xl bg-violet-400 text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-40"><ArrowUp size={18} /></button>
        </div>
      </div>
    </form>
  );
}

export function ThreadView({ threadId, contact, contacts, onBack, onDeleted, onAuthLost }:
  { threadId: string; contact: Contact | null; contacts: Contact[]; onBack: () => void;
    onDeleted: () => void; onAuthLost: () => void }) {
  const [thread, setThread] = useState<Thread | null>(null);
  const [events, setEvents] = useState<CachedEvent[]>([]);
  const [text, setText] = useState("");
  const [notice, setNotice] = useState("");
  const [loadError, setLoadError] = useState("");
  const [sending, setSending] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState("");
  const [chatAction, setChatAction] = useState<"stop" | "delete" | "release" | null>(null);
  const [chatActionError, setChatActionError] = useState("");
  const [savingGate, setSavingGate] = useState(false);
  const [gateNote, setGateNote] = useState("");
  const [disconnected, setDisconnected] = useState(false);
  // A team job's piece the timeline is narrowed to.
  const [piece, setPiece] = useState<string | null>(null);
  const [epic, setEpic] = useState<string | null>(null);
  const [teamView, setTeamView] = useState<"map" | "chat">("map");
  // A team job's message box: who it goes to ("lead" is the job's own message route) and whether it is urgent.
  const [to, setTo] = useState("lead");
  const [urgent, setUrgent] = useState(false);
  // What the piece filter did to To: the filter it last saw, the owner's choice from before it moved To, and
  // the builder it moved To to. A filter on an open piece addresses its builder; clearing the filter puts the
  // owner's choice back, unless the owner chose someone else meanwhile.
  const [follow, setFollow] = useState<{ piece: string | null; before: string | null; set: string | null }>(
    { piece: null, before: null, set: null });
  if (follow.piece !== piece) {
    const filtered = thread?.pieces?.find((p) => p.id === piece);
    if (piece === null) {
      if (follow.before !== null && to === follow.set) setTo(follow.before);
      setFollow({ piece: null, before: null, set: null });
    } else if (thread && teamOpen(thread) && filtered && pieceOpen(filtered)) {
      setFollow({ piece, before: follow.before ?? to, set: piece });
      setTo(piece);
    } else setFollow({ ...follow, piece });
  }
  const composer = useRef<HTMLInputElement>(null);
  // Bumped by a piece's "Message builder": the composer takes the focus once the chat shows.
  const [compose, setCompose] = useState(0);
  useEffect(() => { if (compose) composer.current?.focus(); }, [compose]);
  useEffect(() => { setTeamView("map"); setEpic(null); setPiece(null); setTo("lead"); setUrgent(false); }, [threadId]);
  // Esc shows the whole job again, unless a dialog (Change team) has the key.
  useEffect(() => {
    if (piece === null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (e.target instanceof Element && e.target.closest("input, textarea, [contenteditable], dialog, [role=dialog]")) return;
      if (document.querySelector("[role=dialog]")) return;
      setPiece(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [piece]);

  useEffect(() => {
    let closed = false, close = () => {};
    (async () => {
      const first = await api.thread(threadId);
      if (closed) return;
      setThread(first);
      let after = 0, all: CachedEvent[] = [];
      for (;;) {
        const page = await api.events(threadId, after);
        all = all.concat(page.items);
        if (page.items.length === 0) break;
        after = page.next;
      }
      if (closed) return;
      setEvents(all);
      close = stream(threadId, after,
        (e) => setEvents((prev) => (prev.some((p) => p.seq === e.seq) ? prev : [...prev, e])),
        (t) => setThread((prev) => ({ ...prev, ...t })),
        (connected) => setDisconnected(!connected));
    })().catch((err) => {
      if (closed) return;
      if (isAuthLost(err)) onAuthLost();
      else setLoadError(`Could not load thread: ${err.message}`);
    });
    return () => { closed = true; close(); };
  }, [threadId]);

  // Broker usage changes without a thread version bump, so poll it while the worker runs.
  const live = thread ? LIVE_STATES.includes(thread.state) : false;
  useEffect(() => {
    if (!live) return;
    const t = setInterval(() => {
      api.thread(threadId).then((next) => setThread((prev) => ({ ...prev, ...next })))
        .catch((err) => { if (isAuthLost(err)) onAuthLost(); });
    }, USAGE_POLL_MS);
    return () => clearInterval(t);
  }, [threadId, live]);

  const displayEvents = useMemo(() => {
    const outcomes = new Set(events.map((item) => item.event.id).filter((id) => id.startsWith("controller-result-")));
    return events.filter((item) => !item.event.id.startsWith("worker-stopped-") ||
      !outcomes.has(`controller-result-${item.event.id.slice("worker-stopped-".length)}`))
      .map((item) => ({ ...item, event: displayEvent(item.event) }));
  }, [events]);
  const all = useMemo(() => displayEvents.map((e) => e.event), [displayEvents]);
  const { top: shown, children: subagents } = useMemo(() => nestChildren(latestSnapshots(displayEvents)), [displayEvents]);
  const visible = useMemo(() => {
    return shown.filter(({ event, origin, piece_id }) => {
      // A team message shows under its sender's piece and its recipient's.
      if (event.type === AGENT_MESSAGE) return piece === null || messageTouches(event, piece_id, piece);
      if (piece !== null && piece_id !== piece) return false;
      // The owner's message already has its own bubble; its echo would show it twice.
      if (origin === "owner" && isUserMessage(event)) return false;
      return event.kind === "AgentErrorEvent" || event.type === SAY || event.type === PROMPT || event.type === "fleet.screenshot" || openCodeTypes.has(String(event.type ?? "")) || shouldRenderEvent(event as never);
    });
  }, [shown, piece]);
  // The owner's messages belong to no piece.
  const entries = useMemo(() => timeline(visible, piece === null ? thread?.messages ?? [] : [], thread),
    [visible, piece, thread?.messages, thread?.team, thread?.pieces]);
  const grouped = useMemo(() => groupEntries(entries), [entries]);
  // No word from the agent itself, only tool activity: the owner should see the work, not a blank chat.
  const silentRun = grouped.some((e) => e.kind === "activity") && !grouped.some((e) => e.kind === "tokens"
    || (e.kind === "event" && e.event.type !== PROMPT && e.event.type !== SAY && !isUserMessage(e.event)
      && isConversationEvent(e.event)));
  const lastActivity = grouped.map((e) => e.kind).lastIndexOf("activity");
  const spans = useMemo(() => sectionSpans(entries), [entries]);

  /** "2:05 PM · 3 min" beside a section's label; no duration while it may still be running. */
  const sectionTime = (series: number, beadSeq: number) => {
    const span = spans.get(`${series}:${beadSeq}`);
    if (!span) return null;
    const done = !live || [...spans.keys()].at(-1) !== `${series}:${beadSeq}`;
    return <span data-testid="section-time" title={fullTime(span.start)} className="tabular-nums text-slate-600">
      {clockTime(span.start)}{done ? ` · ${duration(span.end - span.start)}` : ""}</span>;
  };

  const send = (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim() || recipient === null) return;
    setSending(true);
    if (recipient !== "lead") {
      // Its fleet.agent-message event arrives on the stream; the refusal (a limit, a finished piece) shows as the notice.
      const sent = text;
      api.agentMessage(threadId, recipient, sent, urgent)
        .then((r) => {
          // What the owner typed while it was sending stays.
          setText((current) => current === sent ? "" : current);
          setUrgent(false);
          const delivery = r.messages.length === 1 ? r.messages[0].delivery : "";
          const skipped = r.skipped.map((s) => `${s.to} skipped: ${s.reason === "repeat" ? "already sent" : s.reason}`);
          setNotice([delivery === "next-run" ? "sent — waits for its next run"
            : delivery === "held" ? "sent — kept for the piece's next builder" : "", ...skipped].filter(Boolean).join(" · "));
        })
        .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setNotice(err.message); })
        .finally(() => setSending(false));
      return;
    }
    api.message(threadId, text)
      .then((r) => {
        setText("");
        setNotice(r.result !== "queued" ? ""
          : thread?.state === "running" ? "queued — will be sent to the agent shortly"
          : "queued — will be sent as a follow-up");
        return api.thread(threadId).then((t) => setThread((prev) => ({ ...prev, ...t })));
      })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setNotice(err.message); })
      .finally(() => setSending(false));
  };

  const retry = () => {
    setRetrying(true);
    setRetryError("");
    api.retry(threadId)
      .then(() => api.thread(threadId))
      .then((t) => setThread((prev) => ({ ...prev, ...t })))
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setRetryError(err.message); })
      .finally(() => setRetrying(false));
  };

  const changePastGate = (value: PastGate) => {
    setSavingGate(true);
    setChatActionError("");
    setGateNote("");
    const live = thread !== null && ["starting", "planning", "running"].includes(thread.state);
    const allowed = value === "on" || (value === "inherit" && Boolean(thread?.agent_past_usage_gate));
    api.setPastGate(threadId, value).then((t) => {
      setThread((prev) => ({ ...prev, ...t }));
      // A worker already running keeps its grant; the gate is checked again at the next launch.
      if (live && !allowed) setGateNote("The running worker continues until it stops; the usage gate applies from the next attempt.");
    })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setChatActionError(err.message); })
      .finally(() => setSavingGate(false));
  };

  const stop = () => {
    setChatAction("stop");
    setChatActionError("");
    api.stop(threadId).then(setThread)
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setChatActionError(err.message); })
      .finally(() => setChatAction(null));
  };

  const release = () => {
    if (!window.confirm("Release this chat? It ends here, and its unpublished work is pushed to a new branch "
      + "you can pull and continue yourself. No pull request is opened.")) return;
    setChatAction("release");
    setChatActionError("");
    api.release(threadId).then((t) => setThread((prev) => ({ ...prev, ...t })))
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setChatActionError(err.message); })
      .finally(() => setChatAction(null));
  };

  const deleteChat = () => {
    const question = thread?.kind === "team"
      ? "Delete this team job, its history and local workspaces? Repositories, branches and pull requests will remain."
      : thread?.kind === "ticket"
        ? "Delete this ticket thread from Vapula? The Gitea issue, branches and pull requests will remain."
        : "Delete this chat and its local workspace? Git branches and pull requests will remain.";
    if (!window.confirm(question)) return;
    setChatAction("delete");
    setChatActionError("");
    api.deleteThread(threadId).then(onDeleted)
      .catch((err) => {
        if (isAuthLost(err)) onAuthLost();
        // Already gone, e.g. an earlier click or another tab finished the delete first.
        else if (err instanceof ApiError && err.status === 404) onDeleted();
        else setChatActionError(err.message);
      })
      .finally(() => setChatAction(null));
  };

  if (!thread) return loadError ? <div className="p-6 text-red-400" role="alert">{loadError}</div>
    : <div className="p-6 text-sm text-neutral-400" role="status">Loading task…</div>;
  // The thread's own agent from the settings, so a bare id never loses the persona name or picture.
  const agent = contacts.find((c) => c.id === thread.contact) ?? thread.contact ?? "agent";
  const identity = agentIdentity(agent);
  const contactOf = (id: string) => contactFor(contacts, id);
  const nameOf = (id: string) => agentIdentity(contactOf(id)).name;
  const label = (address: string, seq?: number) => addressLabel(address, thread.team, thread.pieces ?? [], nameOf, seq);
  const openTeam = teamOpen(thread);
  const openPieces = (thread.pieces ?? []).filter(pieceOpen);
  const recipients = openTeam ? [
    { address: "lead", text: "Lead" },
    ...openPieces.flatMap((p) => [{ address: p.id, text: `${label(p.id)} — ${p.title}` },
      { address: `reviewer:${p.id}`, text: `${label(`reviewer:${p.id}`)} — ${p.title}` }]),
    { address: "final-reviewer", text: label("final-reviewer") },
    ...(openPieces.length ? [{ address: "builders", text: "All builders" }] : []),
  ] : [];
  // A recipient that went away (its piece merged, the job finished): with no draft the box goes back to the
  // lead; with one, nothing is sent (null) until the owner chooses again, so the draft never reaches the lead unasked.
  const gone = to !== "lead" && !recipients.some((r) => r.address === to);
  const recipient = !gone ? to : text.trim() ? null : "lead";
  const choices = recipient === null
    ? [...(recipients.length ? recipients : [{ address: "lead", text: "Lead" }]), { address: to, text: `${label(to)} — can no longer get messages` }]
    : recipients;
  const messageBuilder = (pieceId: string) => {
    // A new filter moves To itself, keeping the owner's choice to put back when the filter clears.
    if (piece === pieceId) setTo(pieceId);
    setPiece(pieceId);
    setTeamView("chat");
    setCompose((n) => n + 1);
  };
  const showMap = thread.kind === "team" && Boolean(thread.team) && teamView === "map";
  const epics = [...(thread.epics ?? [])].sort((a, b) => a.ordinal - b.ordinal);
  const selectedEpic = epics.find((item) => item.epic_id === epic)
    ?? epics.find((item) => item.state === "active") ?? epics.find((item) => item.state === "pending")
    ?? epics.at(-1) ?? null;
  const epicPieces = (thread.pieces ?? []).filter((item) => item.epic_id === selectedEpic?.epic_id);
  const selectedEpicReview = thread.reviews?.filter((r) => r.kind === "epic" && r.piece_id === selectedEpic?.epic_id).at(-1);
  const scopedPieceIds = new Set(epicPieces.map((item) => item.id));
  const epicGraphReviews = (thread.reviews ?? []).filter((r) => r.kind === "piece" && scopedPieceIds.has(r.piece_id));
  if (selectedEpicReview && (selectedEpicReview.verdict !== "approve" || selectedEpic?.approved))
    epicGraphReviews.push({ ...selectedEpicReview, kind: "final" });
  const wholeReview = (thread.reviews ?? []).filter((r) => r.kind === "final").at(-1);
  const latestRisk = (thread.reviews ?? []).filter((r) => r.risk).at(-1);
  // A paused, stalled or stopped chat with no worker running: the owner may release it or hand it off.
  const settled = thread.kind === "direct" && ["usage-wait", "stalled", "stopped"].includes(thread.state) && !thread.released_branch;
  const canHandOff = thread.kind !== "team" && ["usage-wait", "stalled", "stopped", "failed", "needs-you"].includes(thread.state) && !thread.released_branch;
  const releasedUrl = thread.released_branch && thread.repo_url
    ? `${thread.repo_url}/src/branch/${thread.released_branch.split("/").map(encodeURIComponent).join("/")}` : null;
  return (
    <main className="flex h-full min-h-0 flex-col bg-(--surface-main)">
      <header className="flex min-h-20 items-center gap-3 border-b border-white/8 bg-(--surface-panel) px-5">
        <button onClick={onBack} aria-label={thread.kind === "team" ? "Back to team jobs" : "Back to conversations"}
          className={`mr-1 rounded-lg p-2 text-slate-400 hover:bg-white/5 ${thread.kind === "team" ? "" : "hidden max-sm:block"}`}><ArrowLeft size={19} /></button>
        {/* A team job has no one agent to picture. */}
        {thread.kind !== "team" && <AgentAvatar contact={agent} size={42} />}
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">{thread.kind === "team"
            // A team job has no one agent; its request names it.
            ? <h1 className="truncate text-sm font-semibold text-white">{(thread.instruction ?? "").split("\n")[0]}</h1>
            : <span className="truncate text-sm font-semibold text-white">{identity.name}</span>}
            <span className={`state-pill state-${thread.state}`} data-testid="state">{stateLabel(thread.state)}</span>
            {latestRisk?.risk && <span className="rounded-full border border-amber-300/30 px-2 py-0.5 text-xs font-semibold text-amber-200"
              data-testid="review-risk" title={latestRisk.risk_reasons?.join("; ") || "Review risk"}>
              Risk: {latestRisk.risk}</span>}</div>
          {thread.state === "usage-wait" && <div className="mt-1 text-xs text-slate-400" data-testid="resume-at">
            {thread.resume_at && !Number.isNaN(Date.parse(thread.resume_at))
              ? `Resumes around ${new Date(thread.resume_at).toLocaleString()}`
              : "Resumes when usage is checked again"}</div>}
          <div className="mt-1 truncate text-xs text-slate-400">{thread.repo || "New repository"}{thread.repo_created && thread.repo ? " · new" : ""}
            {thread.model ? <span data-testid="thread-model"> · {thread.model}</span> : null}
            {!Number.isNaN(when(thread.created_at)) && <span data-testid="thread-started" title={fullTime(when(thread.created_at))}> · started {clockTime(when(thread.created_at))}</span>}</div>
          {thread.kind === "team" && thread.team && <TeamChips thread={thread} team={thread.team} name={(id) => agentIdentity(contactOf(id)).name} />}
        </div>
        {thread.kind === "team" && thread.team && !["done", "merged", "failed", "stopping", "stopped"].includes(thread.state) && <ChangeTeam thread={thread} contacts={contacts} onAuthLost={onAuthLost}
          onSaved={(saved) => setThread((prev) => ({ ...prev, ...saved }))} />}
        {thread.kind === "direct" && typeof agent !== "string" && agent.tier !== "local" && !thread.goal
          && !["done", "merged", "failed", "stopped"].includes(thread.state) && <label className="flex items-center gap-1.5 text-xs text-slate-400" title="Whether this job may use frontier usage past the fleet usage gate">
          <Gauge size={14} aria-hidden="true" /><span className="sr-only">Usage gate</span>
          <PastGateSelect id="thread-usage-gate" value={thread.past_usage_gate ?? "inherit"} agentAllows={Boolean(thread.agent_past_usage_gate)}
            onChange={changePastGate} disabled={savingGate}
            className="max-w-48 rounded-xl border border-white/10 bg-(--surface-input) px-2 py-2 text-xs text-slate-200 outline-none focus:border-violet-300/50 disabled:opacity-50" />
        </label>}
        {thread.pr_url && <a className="inline-flex items-center gap-1 rounded-xl border border-white/10 px-3 py-2 text-xs text-violet-200 hover:bg-white/5" href={thread.pr_url} target="_blank" rel="noreferrer">PR #{thread.pr_number}<ExternalLink size={13} /></a>}
        {thread.released_branch && <span data-testid="released-branch" title="The unpublished work was pushed here; pull it to continue"
          className="inline-flex min-w-0 max-w-64 items-center gap-1 rounded-xl border border-emerald-300/25 px-3 py-2 text-xs text-emerald-200">
          <GitBranch size={13} className="shrink-0" />{releasedUrl
            ? <a className="truncate hover:underline" href={releasedUrl} target="_blank" rel="noreferrer">{thread.released_branch}</a>
            : <span className="truncate select-all">{thread.released_branch}</span>}</span>}
        {canHandOff && <HandOff thread={thread} contacts={contacts} disabled={chatAction !== null} onAuthLost={onAuthLost}
          onDone={(t) => setThread((prev) => ({ ...prev, ...t }))} />}
        {settled && <button onClick={release} disabled={chatAction !== null} aria-label="Release chat"
          title="End this chat and push its unpublished work to a branch you can pull"
          className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50 max-sm:px-2.5">
          <GitBranch size={14} /><span className="max-sm:hidden">{chatAction === "release" ? "Releasing…" : "Release"}</span></button>}
        {!thread.released_branch && (thread.state === "stalled" || (thread.kind !== "team" && thread.state === "failed") || (thread.kind === "direct" && thread.state === "stopped") || thread.state === "needs-you" || (thread.kind === "direct" && thread.state === "usage-wait")) && <button onClick={retry} disabled={retrying} aria-label={thread.state === "usage-wait" ? "Resume now" : "Retry"} className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50 max-sm:px-2.5"><RotateCcw size={14} /><span className="max-sm:hidden">{thread.state === "usage-wait" ? "Resume now" : retrying ? "Retrying…" : "Retry"}</span></button>}
        {thread.kind === "direct" && !["done", "merged", "stalled", "failed", "stopped"].includes(thread.state) && <button onClick={stop} disabled={chatAction !== null} aria-label="Stop chat" className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50"><Square size={13} />Stop</button>}
        {thread.kind === "team" && !["done", "merged", "failed", "stopped"].includes(thread.state) && <button onClick={stop} disabled={chatAction !== null}
          aria-label={thread.state === "stopping" ? "Retry Stop job" : "Stop job"}
          title="Stop all team workers and close unfinished pull requests; merged work stays merged"
          className="inline-flex items-center gap-1.5 rounded-xl border border-rose-300/20 px-3 py-2 text-xs text-rose-200 hover:bg-rose-300/10 disabled:opacity-50"><Square size={13} />{thread.state === "stopping" ? "Retry Stop" : "Stop job"}</button>}
        {thread.deletable && <button onClick={deleteChat} disabled={chatAction !== null}
          aria-label={thread.kind === "team" ? "Delete job" : thread.kind === "ticket" ? "Delete ticket thread" : "Delete chat"} className="inline-flex items-center gap-1.5 rounded-xl border border-rose-300/20 px-3 py-2 text-xs text-rose-200 hover:bg-rose-300/10 disabled:opacity-50"><Trash2 size={14} />{chatAction === "delete" ? "Deleting…" : "Delete"}</button>}
      </header>
      {thread.live_usage && LIVE_STATES.includes(thread.state) && <LiveUsageBar usage={thread.live_usage} />}
      {loadError && <div className="px-5 py-2 text-sm text-rose-300" role="alert">{loadError}</div>}
      {disconnected && <div className="px-5 py-2 text-sm text-amber-300">Disconnected · reconnecting</div>}
      {retryError && <div className="px-5 py-2 text-sm text-rose-300" role="alert">{retryError}</div>}
      {chatActionError && <div className="px-5 py-2 text-sm text-rose-300" role="alert">{chatActionError}</div>}
      {gateNote && <div className="px-5 py-2 text-xs text-slate-400" role="status" data-testid="usage-gate-note">{gateNote}</div>}
      {thread.reason && <div data-testid="thread-reason" className="border-b border-amber-400/15 bg-amber-400/8 px-5 py-2 text-sm text-amber-200">{thread.reason}</div>}
      {thread.kind === "team" && ["stopping", "stopped"].includes(thread.state) &&
        <div className="border-b border-white/8 bg-(--surface-panel) px-6 py-3 text-center text-sm text-slate-400">
          {thread.state === "stopping" ? "Stopping workers and closing open piece PRs…" : "This job was stopped. Start a new job to continue."}
        </div>}
      {thread.kind === "team" && <div className="flex items-center gap-2 border-b border-white/8 bg-(--surface-panel) px-5 py-2" role="group" aria-label="Team job view">
        <button type="button" aria-pressed={teamView === "map"} onClick={() => setTeamView("map")}
          className={`rounded-lg px-3 py-1.5 text-sm ${teamView === "map" ? "bg-violet-400/20 text-violet-100" : "text-slate-400 hover:bg-white/5 hover:text-white"}`}>Task map</button>
        <button type="button" aria-pressed={teamView === "chat"} onClick={() => setTeamView("chat")}
          className={`rounded-lg px-3 py-1.5 text-sm ${teamView === "chat" ? "bg-violet-400/20 text-violet-100" : "text-slate-400 hover:bg-white/5 hover:text-white"}`}>Chat</button>
        {teamView === "map" && piece !== null && <button type="button" onClick={() => setTeamView("chat")}
          className="ml-auto min-w-0 truncate rounded-lg border border-violet-300/25 px-3 py-1.5 text-sm text-violet-100 hover:bg-white/5">
          View {thread.pieces?.find((p) => p.id === piece)?.title ?? "piece"} activity</button>}
      </div>}
      {showMap && thread.team ? thread.epic_mode ? <div className="min-h-0 flex-1 overflow-auto border-b border-white/8 p-5" data-testid="task-map">
        <section aria-label="Epic sequence" className="mx-auto max-w-6xl">
          <div className="mb-4 flex items-end justify-between gap-3">
            <div><h2 className="text-sm font-semibold text-white">Epic sequence</h2>
              <p className="mt-1 text-xs text-slate-400">Select an epic to inspect its existing task graph and activity.</p></div>
            <span className="text-xs text-slate-400">{epics.length} {epics.length === 1 ? "epic" : "epics"}</span>
          </div>
          {epics.length ? <ol className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {epics.map((item, index) => {
              const review = thread.reviews?.filter((r) => r.kind === "epic" && r.piece_id === item.epic_id).at(-1);
              const status = item.approved ? "accepted" : review?.verdict === "approve" ? "review stale" : item.state;
              return <li key={item.epic_id}>
                <button type="button" aria-pressed={selectedEpic?.epic_id === item.epic_id}
                  onClick={() => { setEpic(item.epic_id); setPiece(null); }}
                  className={`h-full w-full rounded-xl border p-4 text-left transition ${selectedEpic?.epic_id === item.epic_id ? "border-violet-300/50 bg-violet-300/10" : "border-white/10 bg-(--surface-panel) hover:border-white/20"}`}>
                  <span className="flex items-center justify-between gap-3">
                    <span className="text-xs font-semibold uppercase tracking-wider text-violet-200">Step {index + 1}</span>
                    <span className="rounded-full border border-white/10 px-2 py-0.5 text-xs text-slate-300">{stateLabel(status || "pending")}</span>
                  </span>
                  <span className="mt-2 block text-sm font-semibold text-white">{item.title}</span>
                  <span className="mt-1 block line-clamp-3 text-xs leading-5 text-slate-400">{item.description}</span>
                </button>
              </li>;
            })}
          </ol> : <p className="rounded-xl border border-white/10 bg-(--surface-panel) p-5 text-sm text-slate-400" role="status">The lead is preparing the epic sequence…</p>}
          {epics.length > 0 && epics.every((item) => item.state === "merged") && <div className="mt-5 rounded-xl border border-white/10 bg-(--surface-panel) p-4" role="status">
            <p className="text-sm font-semibold text-white">Whole-job final review</p>
            <p className="mt-1 text-xs text-slate-300">{thread.state === "final-review" ? "Review running" :
              wholeReview?.verdict === "approve" && thread.final_approved ? "Approved" :
              wholeReview?.verdict === "gaps" ? `Gaps: ${wholeReview.notes.join("; ")}` :
              wholeReview?.verdict === "approve" ? "Approval needs a fresh review" : "Waiting for review"}</p>
          </div>}
          {selectedEpic && <section className="mt-5 overflow-hidden rounded-xl border border-white/10 bg-(--surface-panel)" aria-label={`Selected epic: ${selectedEpic.title}`}>
            <div className="border-b border-white/8 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3"><div><p className="text-xs font-semibold uppercase tracking-wider text-violet-200">Step {epics.indexOf(selectedEpic) + 1} · selected epic</p>
                <h3 className="mt-1 text-base font-semibold text-white">{selectedEpic.title}</h3></div>
                <span className="rounded-full border border-white/10 px-2.5 py-1 text-xs text-slate-300">{stateLabel(selectedEpic.state || "pending")}</span></div>
              {selectedEpic.description && <p className="mt-3 whitespace-pre-wrap text-sm leading-6 text-slate-300">{selectedEpic.description}</p>}
              {selectedEpic.acceptance && <p className="mt-3 text-xs leading-5 text-slate-400"><strong className="font-medium text-slate-300">Acceptance:</strong> {selectedEpic.acceptance}</p>}
            </div>
            <PieceGraph pieces={epicPieces} reviews={epicGraphReviews}
              team={thread.team} jobState={selectedEpic.state === "active" && thread.state === "final-review"
                ? "final-review" : selectedEpic.state} agent={contactOf} selected={piece} onSelect={setPiece}
              onMessage={openTeam ? messageBuilder : undefined} />
          </section>}
        </section>
      </div> : <PieceGraph pieces={thread.pieces ?? []} reviews={thread.reviews ?? []}
        team={thread.team} jobState={thread.state} agent={contactOf} selected={piece} onSelect={setPiece}
        onMessage={openTeam ? messageBuilder : undefined} /> : <>
      {piece !== null && <div data-testid="piece-filter" role="status"
        className="flex items-center gap-3 border-b border-violet-300/15 bg-violet-300/8 px-5 py-1.5 text-xs text-violet-100">
        <span className="min-w-0 truncate">Showing <strong className="font-semibold">{thread.pieces?.find((p) => p.id === piece)?.title ?? piece}</strong> only</span>
        <button onClick={() => setPiece(null)} className="shrink-0 rounded-md border border-violet-300/25 px-2 py-0.5 text-violet-100 hover:bg-white/8">Show all</button>
      </div>}
      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-4 py-6 sm:px-7">
        <div className="mx-auto max-w-4xl space-y-5">
        {thread.instruction && <section className="rounded-2xl border border-violet-300/15 bg-violet-300/8 p-5">
          <div className="mb-2 text-[11px] font-semibold uppercase tracking-[.16em] text-violet-200">Your task</div>
          <div className="whitespace-pre-wrap text-sm leading-6 text-slate-100">{thread.instruction}</div>
        </section>}
        {thread.state === "planning" && <section className="rounded-2xl border border-violet-300/15 bg-violet-300/7 p-5" role="status" aria-label="Planning in progress">
          <div className="mb-3 text-sm font-medium text-violet-100">Planning your task… <span className="font-normal text-slate-400">Reading the repository and drafting steps can take a few minutes.</span></div>
          <div className="h-1.5 overflow-hidden rounded bg-(--surface-track)" role="progressbar" aria-label="Planning in progress">
            <div className="planning-progress h-full w-1/3 rounded bg-violet-400" />
          </div>
        </section>}
        {thread.beads?.length > 0 && <details aria-label="Bead plan" className="group rounded-2xl border border-white/10 bg-(--surface-card) p-5" open={thread.beads.length <= 8}>
          <summary className="flex cursor-pointer list-none items-center justify-between gap-3 text-sm font-semibold text-slate-100">
            <span>Plan{thread.planner ? ` · planned by ${thread.planner === "local" ? "Local/fallback" : thread.planner === "claude" ? "Claude" : thread.planner === "codex" ? "Codex" : thread.planner}` : ""}</span>
            <span className="flex items-center gap-2 text-xs font-normal text-slate-400">{Math.min(thread.bead_seq, thread.beads.length)}/{thread.beads.length} steps <ChevronDown size={16} className="transition group-open:rotate-180" /></span>
          </summary>
          <ol className="mt-4 space-y-2 border-t border-white/8 pt-4">{thread.beads.map((bead) => {
            const current = bead.seq === thread.bead_seq;
            const live = ["starting", "running", "publishing"].includes(thread.state);
            const stopped = ["stalled", "failed", "stopped"].includes(thread.state);
            const icon = current && live ? "▶" : current && stopped ? "✗"
              : bead.state === "done" ? "✓" : bead.state === "running" ? "▶" : bead.state === "failed" ? "✗"
              : bead.state === "needs-owner" ? "?" : "•";
            return <li key={bead.seq} className="flex items-start gap-3 text-sm leading-5">
            <span className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-xs ${bead.state === "done" ? "bg-emerald-400/15 text-emerald-300" : current ? "bg-violet-400/20 text-violet-200" : "bg-white/5 text-slate-500"}`} aria-hidden="true" data-testid={`bead-status-${bead.seq}`}>{icon}</span>
            <span className="text-slate-200">{bead.title}{bead.note && <span className="ml-2 text-xs text-slate-400">{bead.note}</span>}</span>
          </li>})}</ol>
        </details>}
        {thread.goal && <GoalProgress thread={thread} goal={thread.goal} />}
        {/* A run that wrote no text (a read-only reviewer mostly runs tools) is not an empty chat:
            say so and open its last activity, so the work shows without a click (vap-86bm). */}
        {silentRun && <p data-testid="activity-only" className="text-xs text-slate-400">
          This agent wrote no messages in this run; its work is the activity below.</p>}
        {grouped.map((entry, position) => {
          const hasSection = entry.kind !== "message" && entry.sectionStart &&
            (thread.bead_plans?.some((plan) => plan.series === entry.series)
              || (thread.state === "planning" && entry.series === thread.followups && entry.bead_seq === 0));
          return <div key={entry.kind === "message" ? `m-${entry.key}` : entry.kind === "event" ? String(entry.event.id) : `${entry.kind}-${position}`}>
            {hasSection && <div className="flex items-center gap-3 py-2 text-xs font-medium text-slate-500"><span className="h-px flex-1 bg-white/10" />
              <span>{sectionLabel(thread, entry.series, entry.bead_seq)}</span>{sectionTime(entry.series, entry.bead_seq)}<span className="h-px flex-1 bg-white/10" /></div>}
            {entry.kind === "message" ? <div data-testid="owner-message" className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-tr-sm bg-violet-400/16 px-4 py-3 text-sm leading-6 text-slate-100 ring-1 ring-violet-300/15">
              <div className="whitespace-pre-wrap">{entry.message.text}</div>
              <div className="mt-1 text-right text-[11px] text-slate-400"><Stamp at={entry.at} />
                {!entry.message.delivered && <span className="ml-2 rounded bg-amber-400/15 px-1.5 py-0.5 text-amber-200">queued</span>}</div>
            </div> : entry.kind === "event" && entry.event.type === PROMPT ? <KickoffPrompt text={contentText(entry.event.text)} at={entry.at} />
            : entry.kind === "event" && entry.event.type === AGENT_MESSAGE ? <AgentMessageRow event={entry.event} at={entry.at} seq={entry.seq} label={label} />
            : entry.kind === "activity" ? <ActivityBlock events={entry.events} all={all} visibleLength={visible.length} subagents={subagents} actor={entry.actor}
              defaultOpen={silentRun && position === lastActivity} /> : entry.kind === "event" && isUserMessage(entry.event) && entry.origin === "controller" ?
              <details data-testid="controller-prompt" className="group rounded-xl border border-white/8 bg-white/[.025] text-xs text-slate-400">
                <summary className="flex cursor-pointer list-none items-center gap-2 px-4 py-2.5"><ChevronDown size={15} className="transition group-open:rotate-180" />Instructions sent to agent</summary>
                <div className="border-t border-white/8 px-4 py-3 text-sm text-slate-300"><EventMessage event={entry.event as never} messages={all as never} isLastMessage={entry.index === visible.length - 1} isInLast10Actions={entry.index >= visible.length - 10} /></div>
              </details> : entry.kind === "event" && isUserMessage(entry.event) ?
              <div data-testid="owner-event" className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-tr-sm bg-violet-400/16 px-4 py-3 text-sm leading-6 text-slate-100 ring-1 ring-violet-300/15">
                <div className="mb-1 text-xs font-semibold text-violet-200">You</div>
                <EventMessage event={entry.event as never} messages={all as never} isLastMessage={entry.index === visible.length - 1} isInLast10Actions={entry.index >= visible.length - 10} />
              </div> : <div className="flex items-start gap-3"><AgentAvatar contact={entry.actor ? contactOf(entry.actor.agent) : agent} size={32} />
              <div className={`min-w-0 max-w-[88%] rounded-2xl rounded-tl-sm border px-4 py-3 text-sm leading-6 text-slate-100 ${entry.kind === "event" && (entry.event.kind === "AgentErrorEvent" || entry.event.type === "error") ? "border-rose-300/25 bg-rose-300/10" : "border-white/8 bg-(--surface-bubble)"}`}>
                <div className="mb-1 flex items-baseline gap-2 text-xs"><span className="font-semibold text-violet-200">{entry.actor ? agentIdentity(contactOf(entry.actor.agent)).name : identity.name}</span>
                  {entry.actor && <span data-testid="event-role" className="rounded-md bg-white/8 px-1.5 py-0.5 text-[11px] text-slate-300">{entry.actor.label}</span>}
                  <Stamp at={entry.kind === "tokens" ? entry.events[0].at : entry.at} className="text-[11px] text-slate-500" /></div>
                {entry.kind === "tokens" ? <div data-testid="opencode-token" className="chat-markdown"><ReactMarkdown remarkPlugins={[remarkGfm]}>{entry.events.map((item) => contentText(item.event.content)).join("\n\n")}</ReactMarkdown></div> :
                  screenshotId(entry.event) !== null ? <div data-testid="thread-screenshot"><div className="mb-2 text-xs text-slate-400">Screenshot of the running app</div><ImagePreview src={`/api/threads/${encodeURIComponent(threadId)}/screenshots/${screenshotId(entry.event)}`} size="large" /></div> :
                  agentText(entry.event) ? <div className="chat-markdown"><ReactMarkdown remarkPlugins={[remarkGfm]}>{agentText(entry.event)}</ReactMarkdown></div> :
                  <EventMessage event={entry.event as never} messages={all as never} isLastMessage={entry.index === visible.length - 1} isInLast10Actions={entry.index >= visible.length - 10} />}
              </div></div>}
          </div>;
        })}
        {thread.activity && ACTIVE_STATES.includes(thread.state) && <WorkingIndicator activity={thread.activity} fallback={when(thread.updated_at)} />}
        {thread.state === "publishing" && <PublishingStatus thread={thread} />}
        {thread.state === "merged" && thread.repo_created && thread.repo && <CreatedRepo thread={thread} />}
        </div>
      </div>
      {thread.kind === "team" && ["stopping", "stopped"].includes(thread.state) ? null : thread.owner_question ? (
        <OwnerAnswer threadId={threadId} question={thread.owner_question} onAuthLost={onAuthLost}
          onAnswered={() => api.thread(threadId).then((t) => setThread((prev) => ({ ...prev, ...t }))).catch(() => undefined)} />
      ) : thread.readonly ? (
        <div className="border-t border-white/8 bg-(--surface-panel) px-6 py-4 text-center text-sm text-slate-500">Ticket thread · discuss on the Gitea issue</div>
      ) : thread.state === "done" ? (
        <div className="border-t border-white/8 bg-(--surface-panel) px-6 py-4 text-center text-sm text-slate-400">
          Finished · pull request awaiting owner merge
        </div>
      ) : thread.released_branch ? (
        // Released is terminal for the bot: the owner continues the work from the branch.
        <div data-testid="released-note" className="border-t border-white/8 bg-(--surface-panel) px-6 py-4 text-center text-sm text-slate-400">
          Released · continue from branch <span className="select-all font-mono text-slate-200">{thread.released_branch}</span>; this chat takes no more messages</div>
      ) : (
        <form onSubmit={send} className="border-t border-white/8 bg-(--surface-panel) px-4 py-4 sm:px-7">
          <div className="mx-auto max-w-4xl">
            {notice && <p className="mb-2 text-sm text-amber-200" role="status">{notice}</p>}
            {recipient === null && <p data-testid="recipient-gone" className="mb-2 text-sm text-amber-200" role="alert">
              {label(to)} can no longer get messages. Choose who this draft is for.</p>}
            {choices.length > 0 && <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-xs text-slate-400">
              <label className="flex min-w-0 items-center gap-2">To
                <select aria-label="To" value={recipient ?? to} onChange={(e) => { setTo(e.target.value); setNotice(""); }}
                  className="min-w-0 max-w-72 truncate rounded-lg border border-white/10 bg-(--surface-input) px-2 py-1 text-xs text-slate-200 outline-none focus-visible:border-violet-300/50">
                  {choices.map((r) => <option key={r.address} value={r.address} disabled={r.address === to && recipient === null}>{r.text}</option>)}
                </select></label>
              {recipient !== "lead" && recipient !== null && <label className="flex items-center gap-1.5">
                <input type="checkbox" checked={urgent} onChange={(e) => setUrgent(e.target.checked)} className="accent-rose-400" />
                Urgent</label>}
            </div>}
            <div className="flex items-center gap-2 rounded-2xl border border-white/10 bg-(--surface-composer) p-1.5 focus-within:border-violet-300/50">
              <input ref={composer} aria-label="Message" value={text} maxLength={8000}
                onChange={(e) => { if (gone && !text.trim()) setTo("lead"); setText(e.target.value); }}
                className="h-10 min-w-0 flex-1 bg-transparent px-3 text-sm text-white outline-none placeholder:text-slate-400"
                placeholder={recipient === "lead" || recipient === null ? "Steer or follow up…" : `Message ${label(recipient)}…`} />
              <button disabled={sending || !text.trim() || recipient === null} aria-label="Send message" className="flex h-10 w-10 items-center justify-center rounded-xl bg-violet-400 text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-40"><ArrowUp size={18} /></button>
            </div>
          </div>
        </form>
      )}
      </>}
    </main>
  );
}

/** Who is on a team job, how many pieces run at once, its repositories and the pieces' pull requests. */
function TeamChips({ thread, team, name }: { thread: Thread; team: NonNullable<Thread["team"]>; name: (id: string) => string }) {
  const chip = "rounded-md bg-white/8 px-1.5 py-0.5";
  const prs = (thread.pieces ?? []).filter((p) => p.pr_url);
  const attempts = thread.team_attempts ?? [];
  const leadRun = attempts.find((a) => a.role === "lead");
  const finalRun = attempts.find((a) => a.role === "final-review");
  const sharedModel = attempts.find((a) => a.role === "piece-review" &&
    attempts.some((b) => b.role === "builder" && b.piece_id === a.piece_id && b.model === a.model))?.model;
  const finalSharedModel = finalRun && attempts.some((a) => a.role === "builder" && a.model === finalRun.model)
    ? finalRun.model : null;
  return <div data-testid="team-chips" className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-300">
    <span className={chip}>Lead {name(team.lead)}{leadRun && ` · ${leadRun.provider}/${leadRun.model}`}</span>
    <span className={chip} title={team.builders.map(name).join(", ")}>Builders {team.builders.length}</span>
    <span className={chip} title="Piece reviewer / final reviewer">Reviewers {name(team.piece_reviewer)}/{name(team.final_reviewer)}</span>
    {finalRun && <span className={chip}>Final review · {finalRun.provider}/{finalRun.model}</span>}
    {sharedModel && <span className="rounded-md bg-amber-400/15 px-1.5 py-0.5 text-amber-200">Piece review used builder model {sharedModel}</span>}
    {finalSharedModel && <span className="rounded-md bg-amber-400/15 px-1.5 py-0.5 text-amber-200">Final review used builder model {finalSharedModel}</span>}
    <span className={chip}>{team.max_parallel} at a time</span>
    {(thread.repos ?? []).map((repo) => <span key={repo} className={`${chip} font-mono text-slate-400`}>{repo}</span>)}
    {prs.map((p) => <a key={p.id} href={p.pr_url} target="_blank" rel="noreferrer"
      className="inline-flex items-center gap-1 text-violet-200 hover:text-white">{p.title} · PR #{p.pr_number}<ExternalLink size={11} aria-hidden="true" /></a>)}
  </div>;
}

/** A goal job's stop condition, caps, outcome and one row per iteration. */
function GoalProgress({ thread, goal }: { thread: Thread; goal: Goal }) {
  const iterations = thread.goal_iterations ?? [];
  const condition = goal.mode === "check" ? `${goal.command} exits 0`
    : `${goal.command} prints ${goal.direction === "min" ? "≤" : "≥"} ${goal.target}`;
  const outcome = thread.goal_outcome || "";
  return <section aria-label="Goal" className="rounded-2xl border border-white/10 bg-(--surface-card) p-5">
    <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm font-semibold text-slate-100">
      <span>Goal{outcome ? ` · ${outcome === "met" ? "met" : outcome}` : ""}</span>
      <span className="text-xs font-normal text-slate-400" data-testid="goal-caps">
        {iterations.filter((it) => it.seq >= 1 && it.outcome !== "running").length}/{goal.max_iterations} iterations · {goal.max_minutes} min · {(thread.goal_tokens ?? 0).toLocaleString()}{goal.token_budget != null ? `/${goal.token_budget.toLocaleString()}` : ""} tokens
      </span>
    </div>
    <p className="mt-1 break-words font-mono text-xs text-slate-400">Stops when {condition}</p>
    {goal.mode === "metric" && goal.keep === "best" && <p className="mt-1 text-xs text-slate-400">Iterations that make the metric worse are discarded.</p>}
    {iterations.length > 0 && <ol className="mt-4 space-y-2 border-t border-white/8 pt-4">{iterations.map((it) => {
      const icon = it.outcome === "running" ? "▶" : it.outcome === "failed" ? "✗" : it.outcome === "discarded" ? "↺" : it.check_result === "passed" ? "✓" : "•";
      return <li key={it.seq} data-testid={`goal-iteration-${it.seq}`} className="flex items-start gap-3 text-sm leading-5">
        <span aria-hidden="true" className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-xs ${it.check_result === "passed" ? "bg-emerald-400/15 text-emerald-300" : it.outcome === "failed" ? "bg-rose-400/15 text-rose-300" : "bg-violet-400/20 text-violet-200"}`}>{icon}</span>
        <span className="min-w-0 text-slate-200">{it.seq === 0 ? "Baseline" : `Iteration ${it.seq}`}
          {it.outcome === "running" ? <span className="ml-2 text-xs text-slate-400">{it.seq === 0 ? "checking" : "running"}</span>
            : it.outcome === "committed" || it.outcome === "baseline" ? <span className="ml-2 text-xs text-slate-400">
              <code>{it.commit_sha.slice(0, 10)}</code> · check {it.check_result}{it.metric !== null ? ` · metric ${it.metric}` : ""}</span>
            : it.outcome === "discarded" ? <span className="ml-2 text-xs text-slate-400">
              discarded: {it.metric !== null ? `metric ${it.metric}` : "no metric"}, worse than the best</span>
            : <span className="ml-2 break-words text-xs text-slate-400">not committed: {it.detail || "failed"}</span>}
        </span>
      </li>;
    })}</ol>}
  </section>;
}

/** The bead whose work publishing is checking, when the thread is planned into beads. */
function checkedBead(thread: Thread): number | null {
  const n = thread.bead_seq;
  return n >= 1 && n <= (thread.beads?.length ?? 0) ? n : null;
}

/** What the controller is doing with the finished work; the agent's last message is not the end. */
function PublishingStatus({ thread }: { thread: Thread }) {
  const stage = thread.stage ?? "";
  const bead = checkedBead(thread);
  let text: ReactNode;
  if (stage === "launched") {
    const what = bead ? `Checking bead ${bead}'s work` : "Checking the work";
    text = thread.verify_command
      ? <>{what}: running <code className="rounded bg-white/8 px-1.5 py-0.5 font-mono text-xs text-violet-100">{thread.verify_command}</code>…</>
      : <>{what}…</>;
  } else if (stage === "committed") text = "Pushing…";
  // A repository the fleet created gets a pull request into its main like any other job.
  else if (stage === "pushed" || stage === "pr") text = "Opening the pull request…";
  else text = "Publishing the work…";
  return <div data-testid="publishing-status" role="status" aria-live="polite"
    className="flex items-center gap-2.5 rounded-xl border border-violet-300/15 bg-violet-300/7 px-4 py-2.5 text-sm text-violet-100">
    <LoaderCircle size={16} aria-hidden="true" className="shrink-0 animate-spin text-violet-300 motion-reduce:animate-none" />
    <span className="min-w-0 break-words">{text}</span>
  </div>;
}

/** Where a repository the fleet created ended up, once its pull request merged: it may have been renamed after the last message. */
function CreatedRepo({ thread }: { thread: Thread }) {
  const name = <span className="font-mono text-xs">{thread.repo}</span>;
  return <div data-testid="created-repo" className="flex items-center gap-2.5 rounded-xl border border-emerald-300/15 bg-emerald-300/7 px-4 py-2.5 text-sm text-emerald-100">
    <CheckCircle2 size={16} aria-hidden="true" className="shrink-0 text-emerald-300" />
    <span className="min-w-0 break-words">Merged into main in {thread.repo_url
      ? <a className="inline-flex items-center gap-1 text-emerald-200 underline decoration-emerald-300/40 underline-offset-2 hover:text-white" href={thread.repo_url} target="_blank" rel="noreferrer">{name}<ExternalLink size={12} aria-hidden="true" /></a>
      : name}</span>
  </div>;
}

/** Hand a paused, stalled or stopped chat to another agent; it continues from the saved work. */
function HandOff({ thread, contacts, disabled, onDone, onAuthLost }: { thread: Thread; contacts: Contact[];
  disabled: boolean; onDone: (t: Thread) => void; onAuthLost: () => void }) {
  const [open, setOpen] = useState(false);
  const [chosen, setChosen] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const dialogRef = useRef<HTMLDialogElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const selectId = useId();
  // Any other non-archived agent that can take work (frontier or local).
  const choices = contacts.filter((c) => !c.archived && c.id !== thread.contact);
  useEffect(() => {
    if (open && dialogRef.current && !dialogRef.current.open) dialogRef.current.showModal();
  }, [open]);
  const start = () => {
    setChosen(choices[0]?.id ?? "");
    setError("");
    setOpen(true);
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const target = choices.find((c) => c.id === chosen);
    if (!target) return;
    if (!window.confirm(`Hand this chat to ${target.name}? It continues from the saved work as a new attempt, `
      + `on ${target.name}'s own usage limits.`)) return;
    setSaving(true);
    setError("");
    api.handoff(thread.id, target.id).then((t) => { onDone(t); dialogRef.current?.close(); })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err.message); })
      .finally(() => setSaving(false));
  };
  return <>
    <button ref={buttonRef} onClick={start} disabled={disabled || choices.length === 0} aria-label="Hand off chat"
      title={choices.length ? "Continue this chat on another agent" : "No other agent takes direct tasks"}
      className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50 max-sm:px-2.5">
      <UserRoundCog size={14} /><span className="max-sm:hidden">Hand off</span></button>
    {open && <dialog ref={dialogRef} onClose={() => { setOpen(false); requestAnimationFrame(() => buttonRef.current?.focus()); }} aria-label="Hand off chat"
      className="m-auto max-h-[calc(100dvh-2rem)] w-[min(28rem,calc(100vw-2rem))] overflow-y-auto rounded-3xl border border-white/10 bg-(--surface-dialog) p-6 text-slate-100 shadow-2xl shadow-black/50 backdrop:bg-(--scrim)/80 backdrop:backdrop-blur-sm">
      <div className="mb-5 flex items-center justify-between"><div><div className="text-xs uppercase tracking-[.15em] text-violet-300">This chat only</div><h2 className="mt-1 text-xl font-semibold">Hand off</h2></div>
        <button onClick={() => dialogRef.current?.close()} aria-label="Close hand off" className="rounded-lg p-2 text-slate-400 hover:bg-white/5 hover:text-white"><X size={18} /></button></div>
      <form onSubmit={submit} className="space-y-4">
        <div>
          <label htmlFor={selectId} className="block text-xs font-medium text-slate-300">Continue on</label>
          <select id={selectId} value={chosen} onChange={(e) => setChosen(e.target.value)}
            className="mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50">
            {choices.map((c) => <option key={c.id} value={c.id}>{c.name} ({tierOf(c)})</option>)}
          </select>
          <p className="mt-2 text-xs text-slate-400">The agent picks up the saved work. If its usage is over the gate, the chat waits for it.</p>
        </div>
        {error && <p className="text-sm text-rose-300" role="alert">{error}</p>}
        <button disabled={saving || !chosen} className="flex h-11 w-full items-center justify-center rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
          {saving ? "Handing off…" : "Hand off"}</button>
      </form>
    </dialog>}
  </>;
}
