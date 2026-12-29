import { useEffect, useState } from "react";
import { X } from "lucide-react";
import { api, Approvals as ApprovalsData, inboxCount, InboxItem, isAnswered, isAuthLost, Thread } from "./api";
import { relativeTime, when } from "./time";

const KIND = { direct: "Chat", team: "Team job", ticket: "Bead" } as const;

/** Every thread waiting on the owner, newest first (vap-7al4). A row opens its thread,
 * where the owner answers: a chat or team job takes it as its next turn, a bead's
 * thread keeps it on the bead for its agent's next run. */
export function Inbox({ selected, onSelect, selectedRepo, onSelectRepo, onCount, onAuthLost, onApprovals, refreshKey = 0 }:
  { selected: Thread | null; onSelect: (t: Thread | null) => void; onCount?: (n: number) => void; onAuthLost: () => void;
    selectedRepo: string | null; onSelectRepo: (repo: string) => void;
    /** Questions agent sessions queued for the owner; the app shows them beside this list. */
    onApprovals?: (approvals: ApprovalsData) => void; refreshKey?: number }) {
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [approvals, setApprovals] = useState<ApprovalsData>({ open: [], answered: [] });
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const load = () => api.inbox().then((r) => {
      if (!active) return;
      const queued = r.approvals ?? { open: [], answered: [] };
      setItems(r.items); setError(""); onCount?.(inboxCount(r)); setApprovals(queued); onApprovals?.(queued);
    }).catch((err) => {
      if (!active) return;
      if (isAuthLost(err)) onAuthLost(); else setError(`Could not load the inbox: ${err.message}`);
    });
    load();
    const timer = window.setInterval(load, 10000);
    return () => { active = false; window.clearInterval(timer); };
  }, [refreshKey]);
  const projects = new Map<string, { count: number; newest: number }>();
  for (const batch of approvals.open) {
    const count = batch.items.filter((item) => !isAnswered(item)).length;
    if (!count) continue;
    const project = projects.get(batch.repo);
    projects.set(batch.repo, { count: (project?.count ?? 0) + count,
      newest: Math.max(project?.newest ?? batch.created_at, batch.created_at) });
  }
  return <section aria-label="Inbox" className="flex h-full min-h-0 flex-col border-r border-white/8 bg-(--surface-panel)">
    <header className="border-b border-white/8 px-5 py-5">
      <h2 className="text-lg font-semibold text-white">Inbox</h2>
      <p className="text-xs text-slate-400">Every agent waiting on you, newest first</p>
    </header>
    <div className="min-h-0 flex-1 overflow-y-auto p-2">
      {error && <p role="alert" className="px-3 py-2 text-sm text-amber-200">{error}</p>}
      {items === null && !error && <p role="status" className="px-3 py-2 text-sm text-slate-400">Loading…</p>}
      {items?.length === 0 && projects.size === 0 && <p className="px-3 py-6 text-center text-sm text-slate-400">Nothing is waiting on you.</p>}
      {[...projects].sort((a, b) => b[1].newest - a[1].newest).map(([repo, { count }]) => {
        const active = selectedRepo === repo;
        return <button key={repo} data-testid={`inbox-approvals-${repo || "none"}`} onClick={() => onSelectRepo(repo)}
          aria-current={active ? "page" : undefined}
          className={`mb-1 block w-full rounded-2xl px-3 py-3 text-left transition ${active ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <span className="block truncate text-sm font-semibold text-slate-100">{repo || "No project"}</span>
          <span className="block truncate text-xs text-amber-200/90">{count} {count === 1 ? "question" : "questions"}</span>
        </button>;
      })}
      {items?.map((item) => {
        const t = item.thread;
        const active = selected?.id === t.id;
        const canDismiss = t.kind !== "ticket";
        const dismiss = (e: React.MouseEvent) => {
          e.stopPropagation();
          api.dismissThread(t.id).then(() => {
            setItems((prev) => {
              const next = (prev ?? []).filter((entry) => entry.thread.id !== t.id);
              onCount?.(inboxCount({ items: next, approvals }));
              return next;
            });
            if (selected?.id === t.id) onSelect(null);
          }).catch((err) => {
            if (isAuthLost(err)) onAuthLost(); else setError(`Could not dismiss: ${err.message}`);
          });
        };
        return <div key={t.id} data-testid="inbox-item"
          className={`group relative mb-1 rounded-2xl transition ${active ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <button onClick={() => onSelect(t)} aria-current={active ? "page" : undefined}
            className={`block w-full rounded-2xl px-3 py-3 text-left ${canDismiss ? "pr-9" : ""}`}>
            <span className="flex items-baseline justify-between gap-2">
              <span className="truncate text-sm font-semibold text-slate-100">{t.title || t.instruction || t.id}</span>
              <span className="shrink-0 text-[11px] text-slate-500">{relativeTime(when(item.updated_at))}</span>
            </span>
            <span className="block truncate text-xs text-slate-400">{KIND[t.kind]}{t.repo ? ` · ${t.repo}` : ""}{t.kind !== "ticket" ? ` · ${t.state}` : ""}</span>
            {(item.summary || item.why) && <span data-testid="inbox-summary" className="mt-1 block text-xs text-amber-200/90">{item.summary && item.cue && <strong className="font-semibold text-amber-100">{item.cue}: </strong>}{item.summary || item.why}</span>}
          </button>
          {canDismiss && <button type="button" onClick={dismiss} aria-label={`Dismiss ${t.title || t.instruction || t.id}`}
            title="Dismiss from inbox" data-testid="inbox-dismiss"
            className="absolute right-2 top-2.5 rounded-lg p-1 text-slate-500 opacity-70 transition hover:bg-white/10 hover:text-slate-100 group-hover:opacity-100">
            <X className="h-3.5 w-3.5" />
          </button>}
        </div>;
      })}
    </div>
  </section>;
}
