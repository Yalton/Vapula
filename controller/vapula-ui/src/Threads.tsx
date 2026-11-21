import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Plus, Search, X } from "lucide-react";
import { api, Contact, isAuthLost, Thread } from "./api";
import { agentIdentity } from "./AgentIdentity";
import { NewTask } from "./NewTask";
import { stateLabel } from "./TeamJobs";
import { fullTime, relativeTime, when } from "./time";

const STAGES: Record<string, string> = {
  normal: "Build", repair: "Repair", review: "Review", "review-repair": "Review repair", ci: "CI fix",
  "merge-conflict": "Merge conflict", "journey-walk": "Journey walk",
};
/** A ticket run's stage in words; runs recorded before stages were kept say only "Run". */
const stageName = (attempt?: string) => (attempt && (STAGES[attempt] ?? attempt.replace(/[-_]/g, " "))) || "Run";
const tokens = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });

/** One list entry: a chat, a lone run, or every run of one fleet bead, newest first. */
type Entry = { kind: "one"; thread: Thread } | { kind: "ticket"; key: string; runs: Thread[] };

/** Group ticket runs by bead (vap-z0az), keeping each entry where its newest run sorts. */
function groupTickets(threads: Thread[]): Entry[] {
  const entries: Entry[] = [];
  const byKey = new Map<string, Thread[]>();
  for (const t of threads) {
    const key = t.kind === "ticket" && t.ticket_bead ? `${t.repo}|${t.ticket_bead}` : "";
    if (!key) { entries.push({ kind: "one", thread: t }); continue; }
    const runs = byKey.get(key);
    if (runs) { runs.push(t); continue; }
    const fresh = [t];
    byKey.set(key, fresh);
    entries.push({ kind: "ticket", key, runs: fresh });
  }
  return entries.map((e) => e.kind === "ticket" && e.runs.length === 1 ? { kind: "one", thread: e.runs[0] } : e);
}

export function Threads({ contact, selected, onSelect, onAuthLost, refreshKey }:
  { contact: Contact; selected: Thread | null; onSelect: (t: Thread) => void; onAuthLost: () => void; refreshKey: number }) {
  const [threads, setThreads] = useState<Thread[]>([]);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [composing, setComposing] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const current = useRef(contact.id);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const newTaskButtonRef = useRef<HTMLButtonElement>(null);
  const load = () => {
    const wanted = contact.id;
    return api.threads(wanted)
      .then((list) => { if (current.current === wanted) { setThreads(list); setError(""); } })
      .catch((err) => {
        if (current.current !== wanted) return;
        if (isAuthLost(err)) onAuthLost();
        else setError(`Could not load threads: ${err.message}`);
      });
  };
  useEffect(() => {
    current.current = contact.id;
    setThreads([]);
    setQuery("");
    setComposing(false);
    setExpanded(new Set());
    setError("");
    load();
    const t = setInterval(load, 5000);
    return () => { clearInterval(t); current.current = ""; };
  }, [contact.id, refreshKey]);
  useEffect(() => {
    if (composing && dialogRef.current && !dialogRef.current.open) {
      dialogRef.current.showModal();
      dialogRef.current.querySelector("textarea")?.focus();
    }
  }, [composing]);
  const identity = agentIdentity(contact);
  const filtered = threads.filter((t) => `${t.instruction ?? ""} ${t.title ?? ""} ${t.repo}`.toLowerCase().includes(query.toLowerCase()));
  return <section className="flex h-full min-h-0 flex-col border-r border-white/8 bg-(--surface-sidebar)">
    <header className="border-b border-white/8 px-5 pb-5 pt-6">
      <div className="flex items-start justify-between gap-3">
        <div><div className="text-xs font-medium uppercase tracking-[.15em] text-violet-300">Conversations</div>
          <h1 className="mt-1 text-2xl font-semibold tracking-tight text-white">{identity.name}</h1>
          <p className="mt-1 text-xs text-slate-400">{identity.handle} · {contact.engine || contact.provider || contact.tier}</p></div>
        {contact.modes.includes("direct") && !contact.archived && <button ref={newTaskButtonRef} onClick={() => setComposing(true)} aria-label="New task" title="New task"
          className="flex h-9 w-9 items-center justify-center rounded-xl bg-violet-400 text-slate-950 transition hover:bg-violet-300"><Plus size={20} /></button>}
      </div>
      <label className="mt-5 flex h-10 items-center gap-2 rounded-xl border border-white/8 bg-(--surface-input) px-3 text-slate-500 focus-within:border-violet-300/50">
        <Search size={16} aria-hidden="true" />
        <input aria-label="Search conversations" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search conversations"
          className="min-w-0 flex-1 bg-transparent text-sm text-slate-100 outline-none placeholder:text-slate-500" />
      </label>
    </header>
    {error && <p className="px-5 py-3 text-sm text-rose-300" role="alert">{error}</p>}
    <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto px-2 py-3">
      {groupTickets(filtered).map((entry) => entry.kind === "one"
        ? <li key={entry.thread.id}><ThreadRow t={entry.thread} selected={selected} onSelect={onSelect} /></li>
        : <li key={entry.key}><TicketGroup runs={entry.runs} selected={selected} onSelect={onSelect}
            open={expanded.has(entry.key) || entry.runs.some((r) => r.id === selected?.id)}
            onToggle={() => setExpanded((now) => { const next = new Set(now); if (!next.delete(entry.key)) next.add(entry.key); return next; })} /></li>)}
      {filtered.length === 0 && <li className="px-5 py-10 text-center text-sm text-slate-500">{query ? "No conversations match your search." : "No conversations yet. Start a task to begin."}</li>}
    </ul>
    {composing && <dialog ref={dialogRef} onClose={() => { setComposing(false); requestAnimationFrame(() => newTaskButtonRef.current?.focus()); }} aria-label="New task"
      className="m-auto max-h-[calc(100dvh-2rem)] w-[min(32rem,calc(100vw-2rem))] overflow-y-auto rounded-3xl border border-white/10 bg-(--surface-dialog) p-6 text-slate-100 shadow-2xl shadow-black/50 backdrop:bg-(--scrim)/80 backdrop:backdrop-blur-sm">
        <div className="mb-5 flex items-center justify-between"><div><div className="text-xs uppercase tracking-[.15em] text-violet-300">Start a conversation</div><h2 className="mt-1 text-xl font-semibold">New task for {identity.name}</h2></div>
          <button onClick={() => dialogRef.current?.close()} aria-label="Close new task" className="rounded-lg p-2 text-slate-400 hover:bg-white/5 hover:text-white"><X size={18} /></button></div>
        <NewTask contact={contact} onCreated={(t) => { setComposing(false); load(); onSelect(t); }} />
    </dialog>}
  </section>;
}

function ThreadRow({ t, selected, onSelect }: { t: Thread; selected: Thread | null; onSelect: (t: Thread) => void }) {
  return <button onClick={() => onSelect(t)}
        aria-current={selected?.id === t.id ? "page" : undefined}
        className={`w-full rounded-2xl px-3 py-3 text-left transition ${selected?.id === t.id ? "bg-(--surface-selected) ring-1 ring-violet-300/20" : "hover:bg-white/5"}`}>
        <span className="flex items-start justify-between gap-2">
          <span className="line-clamp-2 text-sm font-medium leading-5 text-slate-100">{t.kind === "ticket" ? `${t.issue != null ? `#${t.issue} ` : ""}${t.title ?? ""}` : t.instruction}</span>
          <span className={`state-pill state-${t.state} shrink-0`}>{stateLabel(t.state)}</span>
        </span>
        <span className="mt-2 flex items-center gap-2 text-xs text-slate-400"><span className="truncate">{t.repo || "New repository"}{t.readonly ? " · ticket" : ""}{t.kind === "ticket" && t.ticket_attempt ? ` · ${stageName(t.ticket_attempt)}` : ""}</span>
          {t.api_client && <span className="shrink-0 rounded-full border border-sky-300/20 bg-sky-400/10 px-2 py-0.5 text-[11px] text-sky-200" title={`Submitted by API client ${t.api_client}`}>via {t.api_client}</span>}
          <time data-testid="thread-updated" dateTime={t.updated_at} title={`Updated ${fullTime(when(t.updated_at))}`} className="ml-auto shrink-0 text-[11px] text-slate-500">{relativeTime(when(t.updated_at))}</time></span>
        {t.beads?.length > 0 && <span className="mt-2 block text-[11px] text-slate-500">{Math.min(t.bead_seq, t.beads.length)}/{t.beads.length} steps</span>}
      </button>;
}

/** Every run of one fleet bead as one ticket: the newest run's state, and its stages on demand. */
function TicketGroup({ runs, selected, onSelect, open, onToggle }:
  { runs: Thread[]; selected: Thread | null; onSelect: (t: Thread) => void; open: boolean; onToggle: () => void }) {
  const newest = runs[0];
  // A repo bead's review run is titled "<bead> Review: ..."; name the ticket after its work instead.
  const named = runs.find((r) => r.ticket_attempt !== "review") ?? newest;
  const state = runs.some((r) => r.state === "running") ? "running" : newest.state;
  const spent = runs.reduce((n, r) => n + (r.ticket_tokens ?? 0), 0);
  const inGroup = runs.some((r) => r.id === selected?.id);
  const listId = `stages-${newest.id}`;
  return <div className={`rounded-2xl ${inGroup ? "bg-(--surface-selected) ring-1 ring-violet-300/20" : ""}`}>
    <button onClick={() => onSelect(newest)} data-testid="ticket-group"
      className={`w-full rounded-2xl px-3 pb-2 pt-3 text-left transition ${inGroup ? "" : "hover:bg-white/5"}`}>
      <span className="flex items-start justify-between gap-2">
        <span className="line-clamp-2 text-sm font-medium leading-5 text-slate-100">{named.issue != null ? `#${named.issue} ` : ""}{named.title ?? ""}</span>
        <span className={`state-pill state-${state} shrink-0`}>{stateLabel(state)}</span>
      </span>
      <span className="mt-2 flex items-center gap-2 text-xs text-slate-400"><span className="truncate">{newest.repo} · ticket · {runs.length} runs{spent > 0 ? ` · ${tokens.format(spent)} tokens` : ""}</span>
        <time dateTime={newest.updated_at} title={`Updated ${fullTime(when(newest.updated_at))}`} className="ml-auto shrink-0 text-[11px] text-slate-500">{relativeTime(when(newest.updated_at))}</time></span>
    </button>
    <button onClick={onToggle} aria-expanded={open} aria-controls={listId}
      className="mx-3 mb-2 flex items-center gap-1 rounded-lg px-1 text-[11px] text-slate-400 hover:text-slate-200">
      {open ? <ChevronDown size={12} aria-hidden="true" /> : <ChevronRight size={12} aria-hidden="true" />}
      {open ? "Hide stages" : `Show ${runs.length} stages`}
    </button>
    {open && <ol id={listId} aria-label="Stages" className="mx-2 mb-2 space-y-0.5 border-l border-white/10 pl-2">
      {[...runs].reverse().map((r) => <li key={r.id}><button onClick={() => onSelect(r)} aria-current={selected?.id === r.id ? "page" : undefined}
        className={`flex w-full items-baseline gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition ${selected?.id === r.id ? "bg-white/8 text-white" : "text-slate-300 hover:bg-white/5"}`}>
        <span className="shrink-0 font-medium">{stageName(r.ticket_attempt)}</span>
        <span className="min-w-0 truncate text-slate-500">{[r.contact, r.state === "running" ? "running" : r.ticket_outcome].filter(Boolean).join(" · ")}</span>
        {r.ticket_tokens != null && <span className="ml-auto shrink-0 tabular-nums text-slate-500" title={`${r.ticket_tokens.toLocaleString()} broker tokens`}>{tokens.format(r.ticket_tokens)}</span>}
      </button></li>)}
    </ol>}
  </div>;
}
