import { FormEvent, useEffect, useMemo, useState } from "react";
import { EventMessage, shouldRenderEvent } from "#/components/conversation-events/chat";
import { api, CachedEvent, isAuthLost, OwnerMessage, stream, Thread } from "./api";

/** Milliseconds for an ISO time; a time without a zone is UTC (the agent server's). */
function when(iso: unknown): number {
  if (typeof iso !== "string") return NaN;
  return Date.parse(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
}

type Entry =
  | { kind: "event"; at: number; event: CachedEvent["event"]; series: number; bead_seq: number; index: number; sectionStart?: boolean }
  | { kind: "message"; at: number; message: OwnerMessage; key: number };

const benignFallback = /^Warning: Falling back from WebSockets to HTTPS transport\. unexpected status 403 Forbidden: protocol upgrade not allowed, url: wss?:\/\/[^\s]+\/v1\/responses\s*/;

const openCodeTypes = new Set(["token", "tool_call", "step_start", "step_finish", "error", "compaction", "execution_complete"]);

function openCodeEvent(event: CachedEvent["event"]) {
  const type = String(event.type ?? "");
  const detail = type === "token" ? String(event.content ?? "")
    : type === "tool_call" ? `${String(event.tool ?? "tool")} · ${String(event.status ?? "")}${event.output ? `\n${String(event.output).slice(0, 2000)}` : ""}`
    : type === "error" ? String(event.error ?? "OpenCode error")
    : type === "execution_complete" ? event.cancelled ? "Turn stopped" : event.success ? "Turn complete" : String(event.error ?? "Turn failed")
    : type === "compaction" ? "Context compacted" : type.replaceAll("_", " ");
  return <div data-testid={`opencode-${type}`} className="max-w-[90%] rounded border border-neutral-700 bg-neutral-900 p-2 text-sm">
    <div className="mb-1 text-xs text-violet-300">{type.replaceAll("_", " ")}</div>
    <div className="whitespace-pre-wrap break-words">{detail}</div>
  </div>;
}

/** Keep the stored event intact; omit a known broker transport notice from the UI. */
function displayEvent(event: CachedEvent["event"]): CachedEvent["event"] {
  const action = event.action;
  if (event.kind !== "ActionEvent" || !action || typeof action !== "object") return event;
  const details = action as Record<string, unknown>;
  if (details.kind !== "FinishAction" || typeof details.message !== "string") return event;
  const message = details.message.replace(benignFallback, "");
  return message === details.message ? event : { ...event, action: { ...details, message } };
}

/** Agent events and the owner's messages in one timeline, ordered by time. */
function timeline(visible: CachedEvent[], messages: OwnerMessage[]): Entry[] {
  const entries: Entry[] = visible.map(({ event, series, bead_seq }, index) => ({ kind: "event", at: when(event.timestamp), event, series, bead_seq, index }));
  messages.forEach((message, key) => entries.push({ kind: "message", at: when(message.created_at), message, key }));
  // Stable: anything without a usable time keeps its place relative to its own kind.
  let previousSection: string | undefined;
  return entries
    .map((entry, order) => ({ entry, order }))
    .sort((a, b) => (Number.isNaN(a.entry.at) || Number.isNaN(b.entry.at) ? a.order - b.order : a.entry.at - b.entry.at || a.order - b.order))
    .map(({ entry }) => {
      if (entry.kind !== "event") return entry;
      const section = `${entry.series}:${entry.bead_seq}`;
      const sectionStart = section !== previousSection;
      previousSection = section;
      return { ...entry, sectionStart };
    });
}

export function ThreadView({ threadId, onAuthLost }: { threadId: string; onAuthLost: () => void }) {
  const [thread, setThread] = useState<Thread | null>(null);
  const [events, setEvents] = useState<CachedEvent[]>([]);
  const [text, setText] = useState("");
  const [notice, setNotice] = useState("");
  const [loadError, setLoadError] = useState("");
  const [sending, setSending] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState("");
  const [disconnected, setDisconnected] = useState(false);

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

  const displayEvents = useMemo(() => events.map((e) => ({ ...e, event: displayEvent(e.event) })), [events]);
  const all = useMemo(() => displayEvents.map((e) => e.event), [displayEvents]);
  const visible = useMemo(() => {
    const latestToken = new Map<string, number>();
    displayEvents.forEach(({ event }, index) => {
      if (event.type === "token") latestToken.set(`${String(event.messageId)}:${String(event.partId)}`, index);
    });
    return displayEvents.filter(({ event }, index) => {
      if (event.type === "token" && latestToken.get(`${String(event.messageId)}:${String(event.partId)}`) !== index) return false;
      return openCodeTypes.has(String(event.type ?? "")) || shouldRenderEvent(event as never);
    });
  }, [displayEvents]);
  const entries = useMemo(() => timeline(visible, thread?.messages ?? []), [visible, thread?.messages]);

  const send = (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    setSending(true);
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

  if (!thread) return loadError ? <div className="p-6 text-red-400" role="alert">{loadError}</div>
    : <div className="p-6 text-sm text-neutral-400" role="status">Loading task…</div>;
  return (
    <main className="flex h-screen flex-col">
      <header className="flex items-center gap-3 border-b border-neutral-800 px-4 py-2">
        <span className="font-medium">{thread.repo || "new repository"}</span>
        {thread.repo_created && thread.repo && <span className="rounded bg-violet-900 px-1 text-xs">new</span>}
        <span className="rounded bg-neutral-800 px-2 text-xs" data-testid="state">{thread.state}</span>
        {thread.pr_url && <a className="text-violet-400" href={thread.pr_url} target="_blank" rel="noreferrer">PR #{thread.pr_number}</a>}
        {thread.state === "stalled" && <button onClick={retry} disabled={retrying} className="ml-auto rounded bg-neutral-800 px-2 disabled:opacity-50">{retrying ? "Retrying…" : "Retry"}</button>}
        {retryError && <span className="text-sm text-red-400" role="alert">{retryError}</span>}
      </header>
      {loadError && <div className="px-4 py-1 text-sm text-red-400" role="alert">{loadError}</div>}
      {disconnected && <div className="px-4 py-1 text-sm text-amber-300">disconnected — reconnecting</div>}
      {thread.reason && <div className="bg-amber-950 px-4 py-1 text-sm text-amber-200">{thread.reason}</div>}
      <div className="flex-1 space-y-2 overflow-y-auto p-4">
        {thread.instruction && <div className="rounded bg-violet-950 p-2">{thread.instruction}</div>}
        {thread.state === "planning" && <section className="rounded border border-violet-800 bg-violet-950/30 p-3" role="status" aria-label="Planning in progress">
          <div className="mb-2 text-sm">Planning your task… <span className="text-neutral-400">Reading the repository and drafting steps can take a few minutes.</span></div>
          <div className="h-1.5 overflow-hidden rounded bg-neutral-800" role="progressbar" aria-label="Planning in progress">
            <div className="planning-progress h-full w-1/3 rounded bg-violet-500" />
          </div>
        </section>}
        {thread.beads?.length > 0 && <section aria-label="Bead plan" className="rounded border border-neutral-700 p-3">
          <h2 className="mb-2 text-sm font-medium">Plan{thread.planner ? ` · planned by ${thread.planner === "local" ? "Local/fallback" : thread.planner === "claude" ? "Claude" : thread.planner === "codex" ? "Codex" : thread.planner}` : ""}</h2>
          <ol className="space-y-1">{thread.beads.map((bead) => {
            const current = bead.seq === thread.bead_seq;
            const live = ["starting", "running", "publishing"].includes(thread.state);
            const stopped = ["stalled", "failed"].includes(thread.state);
            const icon = current && live ? "▶" : current && stopped ? "✗"
              : bead.state === "done" ? "✓" : bead.state === "running" ? "▶" : bead.state === "failed" ? "✗" : "•";
            return <li key={bead.seq}>
            <span className="mr-2" aria-hidden="true" data-testid={`bead-status-${bead.seq}`}>{icon}</span>
            <span>{bead.title}</span>{bead.note && <span className="ml-2 text-sm text-neutral-400">{bead.note}</span>}
          </li>})}</ol>
        </section>}
        {entries.map((entry) => entry.kind === "event" ? (
          <div key={String(entry.event.id)}>
            {entry.sectionStart && (thread.bead_plans?.some((plan) => plan.series === entry.series)
              || (thread.state === "planning" && entry.series === thread.followups && entry.bead_seq === 0)) &&
              <div className="my-3 border-t border-neutral-700 pt-2 text-xs text-neutral-400">
                {(() => {
                  const plan = thread.bead_plans?.find((p) => p.series === entry.series);
                  const title = plan?.beads.find((b) => b.seq === entry.bead_seq)?.title ?? "";
                  return entry.bead_seq === 0 ? `Planning · series ${entry.series + 1}` :
                    `Bead ${entry.bead_seq}/${plan?.beads.length ?? 0}: ${title} · series ${entry.series + 1}`;
                })()}
              </div>}
            {openCodeTypes.has(String(entry.event.type ?? "")) ? openCodeEvent(entry.event) :
              <EventMessage event={entry.event as never} messages={all as never}
                isLastMessage={entry.index === visible.length - 1} isInLast10Actions={entry.index >= visible.length - 10} />}
          </div>
        ) : (
          <div key={`m-${entry.key}`} data-testid="owner-message" className="ml-auto max-w-[80%] rounded bg-violet-900 p-2">
            <div className="whitespace-pre-wrap">{entry.message.text}</div>
            <div className="mt-1 text-right text-xs text-neutral-400">
              {new Date(when(entry.message.created_at)).toLocaleString()}
              {!entry.message.delivered && <span className="ml-2 rounded bg-amber-900 px-1 text-amber-200">queued</span>}
            </div>
          </div>
        ))}
      </div>
      {thread.readonly ? (
        <div className="border-t border-neutral-800 p-3 text-sm text-neutral-500">Ticket thread · discuss on the Gitea issue</div>
      ) : (
        <form onSubmit={send} className="flex flex-wrap gap-2 border-t border-neutral-800 p-3">
          {notice && <p className="w-full text-sm text-amber-300">{notice}</p>}
          <input aria-label="Message" value={text} onChange={(e) => setText(e.target.value)} maxLength={8000}
            className="flex-1 rounded bg-neutral-800 px-3 py-2" placeholder="Steer or follow up (optional)" />
          <button disabled={sending} className="rounded bg-violet-700 px-3 disabled:opacity-50">Send</button>
        </form>
      )}
    </main>
  );
}
