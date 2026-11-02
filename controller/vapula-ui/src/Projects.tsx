import { FormEvent, useEffect, useRef, useState } from "react";
import { FolderKanban, RefreshCw } from "lucide-react";
import { api, Contact, isAuthLost, ProjectBead, ProjectEpic, ProjectRepo, ProjectRunState } from "./api";
import { agentIdentity } from "./AgentIdentity";
import { BeadGraph, beadStatus } from "./BeadGraph";
import { clockTime, fullTime, when } from "./time";

const RECENT_KEY = "vapula.projects.recent";
const RECENT_LIMIT = 8;
const REFRESH_MS = 15_000;
const REPO = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

function loadRecent(): string[] {
  try {
    const value = JSON.parse(window.localStorage.getItem(RECENT_KEY) || "[]");
    return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string" && REPO.test(v)).slice(0, RECENT_LIMIT) : [];
  } catch { return []; }
}

function saveRecent(list: string[]) {
  try { window.localStorage.setItem(RECENT_KEY, JSON.stringify(list)); } catch { /* private window: the list is a convenience */ }
}

export const RUN_STATE_LABEL: Record<ProjectRunState, string> = {
  running: "Running", "usage-wait": "Waiting for usage reset", queued: "Queued for the fleet",
  "not-started": "Not started: no agent pinned", "needs-owner": "Waiting on you", finished: "Finished", empty: "No open epics",
};

function runState(state: ProjectRunState, wait: string | null) {
  return state === "usage-wait" && wait ? `${RUN_STATE_LABEL[state]} until ${clockTime(when(wait))}` : RUN_STATE_LABEL[state];
}

/** The Projects pane: open a repository and see its epics as project runs on the shared beads server. */
export function Projects({ contacts, onOpenThread, onAuthLost }:
  { contacts: Contact[]; onOpenThread: (contactId: string, threadId: string) => void; onAuthLost: () => void }) {
  const [recent, setRecent] = useState<string[]>(loadRecent);
  const [selected, setSelected] = useState(recent[0] ?? "");
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [name, setName] = useState("");
  const [data, setData] = useState<ProjectRepo | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  // One request per repository at a time: while the beads server stalls, polls are skipped rather than piled up.
  const inFlight = useRef(new Set<string>());

  const load = (repo: string) => {
    if (!repo || inFlight.current.has(repo)) return;
    inFlight.current.add(repo);
    setLoading(true);
    api.projectRepo(repo).then((reply) => {
      if (selectedRef.current === repo) { setData(reply); setError(""); }
    }).catch((err) => {
      if (selectedRef.current !== repo) return;
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not load the project.");
    }).finally(() => { inFlight.current.delete(repo); if (selectedRef.current === repo) setLoading(false); });
  };
  useEffect(() => {
    setData(null); setError("");
    if (!selected) return;
    load(selected);
    const timer = window.setInterval(() => load(selected), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [selected]);

  const open = (event: FormEvent) => {
    event.preventDefault();
    const repo = name.trim();
    if (!REPO.test(repo)) { setError("Enter a repository as owner/name."); return; }
    const next = [repo, ...recent.filter((r) => r !== repo)].slice(0, RECENT_LIMIT);
    setRecent(next); saveRecent(next); setSelected(repo); setName("");
  };
  const agentName = (id: string | null) => {
    if (!id) return "no agent";
    const c = contacts.find((contact) => contact.id === id);
    return c ? agentIdentity(c).name : id;
  };
  const openRun = (b: ProjectBead) => { if (b.ticket?.contact) onOpenThread(b.ticket.contact, b.ticket.thread_id); };

  return <div className="col-span-2 flex min-h-0 min-w-0 bg-(--surface-main) max-sm:col-span-1 max-sm:flex-col">
    <section className="flex w-[22rem] shrink-0 flex-col border-r border-white/8 bg-(--surface-band) max-sm:h-60 max-sm:w-full max-sm:border-b" aria-label="Project repositories">
      <header className="border-b border-white/8 px-5 py-5">
        <div className="text-[11px] font-semibold uppercase tracking-[.16em] text-violet-300">Project runs</div>
        <h1 className="mt-1 text-xl font-semibold text-white">Projects</h1>
        <form onSubmit={open} className="mt-4 flex gap-2">
          <input aria-label="Repository" placeholder="owner/name" value={name} onChange={(e) => setName(e.target.value)}
            className="min-w-0 flex-1 rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-500" />
          <button type="submit" className="rounded-xl bg-violet-400/15 px-3 py-2 text-sm font-medium text-violet-100 hover:bg-violet-400/25">Open</button>
        </form>
      </header>
      <div className="flex-1 overflow-y-auto px-3 py-3">
        {recent.length === 0 && <div className="px-3 py-7 text-sm leading-6 text-slate-400">
          <FolderKanban className="mb-4 text-violet-300" size={28} aria-hidden="true" />
          Open a repository to see its epics, the agent working them, and the beads waiting on you.
        </div>}
        {recent.map((repo) => <button key={repo} type="button" onClick={() => setSelected(repo)}
          aria-current={selected === repo ? "page" : undefined}
          className={`mb-1 w-full truncate rounded-xl px-3 py-3 text-left text-sm font-semibold text-slate-100 ${selected === repo ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>{repo}</button>)}
      </div>
    </section>
    <main className="min-h-0 min-w-0 flex-1 overflow-y-auto px-6 py-6" aria-label="Project">
      {error && <p role="alert" className="mb-4 rounded-xl bg-red-400/10 px-4 py-3 text-sm text-red-200">{error}</p>}
      {!selected && !error && <p className="text-sm text-slate-400">No repository open.</p>}
      {selected && <div className="mb-5 flex items-center justify-between gap-3">
        <div className="min-w-0"><h2 className="truncate text-lg font-semibold text-white">{selected}</h2>
          {data?.database && <div className="text-xs text-slate-400">Beads database {data.database}</div>}</div>
        <button type="button" onClick={() => load(selected)} aria-label="Refresh" title="Refresh"
          className="rounded-xl p-2 text-slate-300 hover:bg-white/5"><RefreshCw size={18} className={loading ? "animate-spin" : ""} /></button>
      </div>}
      {selected && !data && loading && <p className="text-sm text-slate-400" role="status">Loading beads…</p>}
      {data && data.state !== "ok" && <Enroll data={data} />}
      {data?.view && <>
        <p data-testid="project-state" className="mb-5 text-sm text-slate-200"
          title={data.view.usage_wait_until ? fullTime(when(data.view.usage_wait_until)) : undefined}>
          {runState(data.view.state, data.view.usage_wait_until)}
          {data.view.agents.length > 0 && <span className="text-slate-400"> · {data.view.agents.map(agentName).join(", ")}</span>}
        </p>
        {data.view.needs_owner.length > 0 && <BeadList title={`Waiting on you (${data.view.needs_owner.length})`}
          testId="needs-owner" beads={data.view.needs_owner} onOpen={openRun} />}
        {data.view.assumptions.length > 0 && <BeadList title={`Assumptions to review (${data.view.assumptions.length})`}
          testId="assumptions" beads={data.view.assumptions} onOpen={openRun} />}
        {data.view.epics.length === 0 && <p className="text-sm text-slate-400">No open epics in this repository.</p>}
        {data.view.epics.map((epic) => <EpicLane key={epic.id} epic={epic} agentName={agentName} onOpen={openRun}
          beads={data.view!.beads.filter((b) => b.epic === epic.id && b.id !== epic.id)} />)}
      </>}
    </main>
  </div>;
}

function EpicLane({ epic, beads, agentName, onOpen }:
  { epic: ProjectEpic; beads: ProjectBead[]; agentName: (id: string | null) => string; onOpen: (b: ProjectBead) => void }) {
  const who = epic.team ? `team ${epic.team}` : agentName(epic.agent);
  return <section className="mb-7" aria-label={`Epic ${epic.id}`} data-testid="epic-lane">
    <h3 className="text-sm font-semibold text-white"><span className="mr-2 font-mono text-xs text-violet-300">{epic.id}</span>{epic.title}
      {epic.closed && <span data-testid="epic-closed" className="ml-2 text-xs font-normal text-amber-200">closed epic with open beads left under it</span>}</h3>
    <p className="mb-3 mt-1 text-xs text-slate-400" data-testid="epic-state">
      {runState(epic.state, epic.usage_wait_until)} · {who} · {epic.counts.done}/{epic.counts.total} done
      {epic.counts.needs_owner > 0 && ` · ${epic.counts.needs_owner} waiting on you`}</p>
    <BeadGraph beads={beads} onOpen={onOpen} />
  </section>;
}

function BeadList({ title, testId, beads, onOpen }:
  { title: string; testId: string; beads: ProjectBead[]; onOpen: (b: ProjectBead) => void }) {
  return <section className="mb-6 rounded-2xl border border-white/8 bg-white/3 px-4 py-3" data-testid={testId}>
    <h3 className="mb-2 text-sm font-semibold text-white">{title}</h3>
    <ul className="space-y-1.5">{beads.map((b) => <li key={b.id} className="flex items-baseline gap-2 text-sm">
      <span className="font-mono text-xs text-violet-300">{b.id}</span>
      <span className="min-w-0 flex-1 truncate text-slate-200">{b.title}</span>
      <span className="shrink-0 text-xs text-slate-400">{beadStatus(b)}</span>
      {b.ticket?.contact && <button type="button" onClick={() => onOpen(b)} className="shrink-0 text-xs text-violet-200 hover:underline">Open run</button>}
    </li>)}</ul>
  </section>;
}

function Enroll({ data }: { data: ProjectRepo }) {
  const { enroll } = data;
  const why = data.state === "unavailable" ? "The shared beads server could not be read. Showing nothing rather than an empty project; it is retried every 15 seconds."
    : data.state === "not-enrolled" ? `The beads database ${data.database} is not on the shared beads server yet.`
    : "This repository's .fleet.json names no beads database, so the fleet does not read its beads.";
  return <section data-testid="enroll" className="rounded-2xl border border-white/8 bg-white/3 px-5 py-4 text-sm leading-6 text-slate-300">
    <p>{why}</p>
    {data.state !== "unavailable" && <>
      {data.state === "not-enrolled" || !data.database ? <>
        <p className="mt-3">In a clone of {data.repo}, run:</p>
        <pre className="mt-1 overflow-x-auto rounded-lg bg-black/30 px-3 py-2 font-mono text-xs text-slate-100">{enroll.command ?? "beads-enroll <PREFIX>"}</pre>
        <p className="mt-1 text-xs text-slate-400">PREFIX is the repository's issue prefix (the part before the dash in its bead ids){enroll.command ? "; this one is guessed from the repository name" : ""}.</p>
      </> : null}
      {data.state === "no-config" && <>
        <p className="mt-3">Then add this to the repository's .fleet.json on its default branch:</p>
        <pre className="mt-1 overflow-x-auto rounded-lg bg-black/30 px-3 py-2 font-mono text-xs text-slate-100">{JSON.stringify(enroll.fleet_json ?? { beads: { database: "<DATABASE>" } }, null, 2)}</pre>
      </>}
    </>}
  </section>;
}
