import { useEffect, useState } from "react";
import { api, InboxItem, isAuthLost, Thread } from "./api";
import { relativeTime, when } from "./time";

const KIND = { direct: "Chat", team: "Team job", ticket: "Bead" } as const;

/** Every thread waiting on the owner, newest first (vap-7al4). A row opens its thread,
 * where the owner answers: a chat or team job takes it as its next turn, a bead's
 * thread keeps it on the bead for its agent's next run. */
export function Inbox({ selected, onSelect, onCount, onAuthLost }:
  { selected: Thread | null; onSelect: (t: Thread) => void; onCount?: (n: number) => void; onAuthLost: () => void }) {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const load = () => api.inbox().then((r) => {
      if (!active) return;
      setItems(r.items); setError(""); onCount?.(r.items.length);
    }).catch((err) => {
      if (!active) return;
      if (isAuthLost(err)) onAuthLost(); else setError(`Could not load the inbox: ${err.message}`);
    });
    load();
    const timer = window.setInterval(load, 10000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  return <section aria-label="Inbox" className="flex h-full min-h-0 flex-col border-r border-white/8 bg-(--surface-panel)">
    <header className="border-b border-white/8 px-5 py-5">
      <h2 className="text-lg font-semibold text-white">Inbox</h2>
      <p className="text-xs text-slate-400">Every agent waiting on you, newest first</p>
    </header>
    <div className="min-h-0 flex-1 overflow-y-auto p-2">
      {error && <p role="alert" className="px-3 py-2 text-sm text-amber-200">{error}</p>}
      {items === null && !error && <p role="status" className="px-3 py-2 text-sm text-slate-400">Loading…</p>}
      {items?.length === 0 && <p className="px-3 py-6 text-center text-sm text-slate-400">Nothing is waiting on you.</p>}
      {items?.map((item) => {
        const t = item.thread;
        const active = selected?.id === t.id;
        return <button key={t.id} data-testid="inbox-item" onClick={() => onSelect(t)} aria-current={active ? "page" : undefined}
          className={`mb-1 block w-full rounded-2xl px-3 py-3 text-left transition ${active ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <span className="flex items-baseline justify-between gap-2">
            <span className="truncate text-sm font-semibold text-slate-100">{t.title || t.instruction || t.id}</span>
            <span className="shrink-0 text-[11px] text-slate-500">{relativeTime(when(item.updated_at))}</span>
          </span>
          <span className="block truncate text-xs text-slate-400">{KIND[t.kind]}{t.repo ? ` · ${t.repo}` : ""}{t.kind !== "ticket" ? ` · ${t.state}` : ""}</span>
          {item.why && <span className="mt-1 line-clamp-2 block text-xs text-amber-200/90">{item.why}</span>}
        </button>;
      })}
    </div>
  </section>;
}
