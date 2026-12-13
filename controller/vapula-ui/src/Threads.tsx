import { useEffect, useRef, useState } from "react";
import { Plus, Search, X } from "lucide-react";
import { api, Contact, isAuthLost, Thread } from "./api";
import { agentIdentity } from "./AgentIdentity";
import { NewTask } from "./NewTask";
import { stateLabel } from "./TeamJobs";
import { fullTime, relativeTime, when } from "./time";

export function Threads({ contact, selected, onSelect, onAuthLost, refreshKey }:
  { contact: Contact; selected: Thread | null; onSelect: (t: Thread) => void; onAuthLost: () => void; refreshKey: number }) {
  const [threads, setThreads] = useState<Thread[]>([]);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [composing, setComposing] = useState(false);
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
      {filtered.map((t) => <li key={t.id}><ThreadRow t={t} selected={selected} onSelect={onSelect} /></li>)}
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
        <span className="mt-2 flex items-center gap-2 text-xs text-slate-400"><span className="truncate">{t.repo || "New repository"}{t.readonly ? " · ticket" : ""}</span>
          {t.api_client && <span className="shrink-0 rounded-full border border-sky-300/20 bg-sky-400/10 px-2 py-0.5 text-[11px] text-sky-200" title={`Submitted by API client ${t.api_client}`}>via {t.api_client}</span>}
          <time data-testid="thread-updated" dateTime={t.updated_at} title={`Updated ${fullTime(when(t.updated_at))}`} className="ml-auto shrink-0 text-[11px] text-slate-500">{relativeTime(when(t.updated_at))}</time></span>
        {t.beads?.length > 0 && <span className="mt-2 block text-[11px] text-slate-500">{Math.min(t.bead_seq, t.beads.length)}/{t.beads.length} steps</span>}
      </button>;
}
