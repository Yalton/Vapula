import { useEffect, useState } from "react";
import { ChevronRight } from "lucide-react";
import { api, ConnectedAgent, RepoBead, RepoBeads } from "./api";

const EXPANDED_KEY = "vapula.connectedAgents.expanded";

function readExpanded(): Set<string> {
  try {
    const stored = JSON.parse(localStorage.getItem(EXPANDED_KEY) ?? "[]");
    return new Set(Array.isArray(stored) ? stored.filter((repo) => typeof repo === "string") : []);
  } catch { return new Set(); }
}

function BeadRow({ bead }: { bead: RepoBead }) {
  return <li className="flex gap-2 truncate">
    <span className="text-slate-500">{bead.priority === null ? "" : `P${bead.priority}`}</span>
    <span className="text-slate-300">{bead.beadId}</span>
    <span className="truncate">{bead.title}</span>
    {bead.assignee && <span className="text-slate-500">· {bead.assignee}</span>}
  </li>;
}

const priorityKey = (bead: RepoBead) => bead.priority === null ? "none" : `P${bead.priority}`;

/** The repository's whole ready list, fetched when opened, with search over id and title and a priority filter. */
function AllReady({ repo, claimed }: { repo: string; claimed: Set<string> }) {
  const [ready, setReady] = useState<RepoBead[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [search, setSearch] = useState("");
  const [priority, setPriority] = useState("");
  useEffect(() => {
    let active = true;
    api.repoBeads(repo).then((body) => {
      const view = body.repositories[0];
      if (!active) return;
      if (view?.state === "ok") setReady(view.ready); else setFailed(true);
    }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [repo]);
  if (failed) return <p className="mt-2 text-amber-200">Could not read the full ready list.</p>;
  if (!ready) return <p className="mt-2 text-slate-500">Loading…</p>;
  const remaining = ready.filter((bead) => !claimed.has(bead.beadId));
  const priorities = [...new Set(remaining.map(priorityKey))].sort((a, b) => a === "none" ? 1 : b === "none" ? -1 : a.localeCompare(b));
  const needle = search.trim().toLowerCase();
  const shown = remaining.filter((bead) => (!priority || priorityKey(bead) === priority)
    && (!needle || bead.beadId.toLowerCase().includes(needle) || bead.title.toLowerCase().includes(needle)));
  return <div className="mt-2 rounded-xl border border-white/10 p-2">
    <div className="flex gap-2">
      <input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search id or title"
        aria-label={`Search ${repo} ready beads`} className="min-w-0 flex-1 rounded bg-white/5 px-2 py-1 text-slate-200 outline-none" />
      <select value={priority} onChange={(e) => setPriority(e.target.value)} aria-label={`Filter ${repo} ready beads by priority`}
        className="rounded bg-white/5 px-2 py-1 text-slate-200">
        <option value="">All priorities</option>
        {priorities.map((key) => <option key={key} value={key}>{key === "none" ? "No priority" : key}</option>)}
      </select>
    </div>
    <ul className="mt-2 max-h-72 space-y-1 overflow-y-auto" aria-label={`${repo} all ready beads`}>
      {shown.map((bead) => <BeadRow key={bead.beadId} bead={bead} />)}
    </ul>
    {shown.length === 0 && <p className="text-slate-500">No ready beads match.</p>}
  </div>;
}

function RepoBeadsPanel({ beads, claimed, expanded, onToggle }: {
  beads: RepoBeads | undefined; claimed: Set<string>; expanded: boolean; onToggle: () => void;
}) {
  const [showAll, setShowAll] = useState(false);
  if (!beads) return null;
  if (beads.state === "not-enrolled") return <p className="mt-3 text-xs text-slate-500">No shared Beads database for this repository.</p>;
  if (beads.state === "conflict") return <p className="mt-3 text-xs text-amber-200">Sessions report different Beads databases: {(beads.databases ?? []).join(", ")}.</p>;
  if (beads.state !== "ok") return <p className="mt-3 text-xs text-amber-200">Could not read this repository's Beads.</p>;
  // The roster polls faster than the Beads, so a bead a session has just claimed leaves Ready here first.
  const taken = beads.ready.filter((bead) => claimed.has(bead.beadId));
  const ready = beads.ready.filter((bead) => !claimed.has(bead.beadId));
  const byPriority = { ...beads.counts.readyByPriority };
  for (const bead of taken) byPriority[priorityKey(bead)] = Math.max(0, (byPriority[priorityKey(bead)] ?? 0) - 1);
  const readyCount = Math.max(0, beads.counts.ready - taken.length);
  const priorities = Object.entries(byPriority).filter(([, n]) => n > 0)
    .sort(([a], [b]) => a === "none" ? 1 : b === "none" ? -1 : a.localeCompare(b));
  return <div className="mt-3 text-xs text-slate-400" aria-label={`${beads.repository} beads`}>
    <button type="button" onClick={onToggle} aria-expanded={expanded}
      className="flex w-full items-center gap-2 rounded-lg px-1 py-1 text-left hover:bg-white/5">
      <ChevronRight size={14} className={`shrink-0 transition-transform ${expanded ? "rotate-90" : ""}`} />
      <span className="text-slate-300">In progress {beads.counts.inProgress} · Ready {readyCount}</span>
      {priorities.length > 0 && <span className="truncate text-slate-500">
        ({priorities.map(([key, n]) => `${key === "none" ? "no priority" : key} ${n}`).join(" · ")})</span>}
    </button>
    {expanded && <div className="mt-2 grid gap-3 pl-6 md:grid-cols-2">
      <div>
        <div className="font-semibold text-slate-300">In progress ({beads.counts.inProgress})</div>
        <ul className="mt-1 space-y-1">{beads.inProgress.map((bead) => <BeadRow key={bead.beadId} bead={bead} />)}</ul>
      </div>
      <div>
        <div className="font-semibold text-slate-300">Ready ({readyCount})</div>
        {!showAll && <ul className="mt-1 space-y-1">{ready.slice(0, 5).map((bead) => <BeadRow key={bead.beadId} bead={bead} />)}</ul>}
        {readyCount > 5 && <button type="button" onClick={() => setShowAll(!showAll)} className="mt-1 text-violet-300 hover:underline">
          {showAll ? "Show top 5" : `Show all (${readyCount})`}</button>}
        {showAll && <AllReady repo={beads.repository} claimed={claimed} />}
      </div>
    </div>}
  </div>;
}

/** One line per session; the summary opens the adapter-reported capabilities and the session id. */
function SessionCard({ agent }: { agent: ConnectedAgent }) {
  const status = agent.status.replaceAll("_", " ");
  const idleClaim = agent.beadId && agent.status === "idle";
  const capabilities = Object.entries(agent.capabilities).filter(([key]) => key !== "runtimeVersion");
  return <article className="rounded-xl border border-white/10 bg-white/5 text-xs">
    <details>
      <summary className="flex min-w-0 cursor-pointer list-none flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 sm:flex-nowrap [&::-webkit-details-marker]:hidden">
        <span className="shrink-0 text-sm font-semibold text-white">{agent.agentId}</span>
        <span className="min-w-0 truncate text-slate-400">{agent.runtime}{typeof agent.capabilities.runtimeVersion === "string" ? ` ${agent.capabilities.runtimeVersion}` : ""}{agent.model.provider ? ` · ${agent.model.provider}` : ""}{agent.model.id ? ` · ${agent.model.id}` : ""}</span>
        <span className="shrink-0 rounded-full bg-violet-400/15 px-2 py-0.5 text-violet-200">{idleClaim ? `${status} · claimed ${agent.beadId}` : status}</span>
        {agent.beadId && !idleClaim && <span className="min-w-0 truncate text-slate-300">Working on: {agent.beadId} <span className="text-slate-500">(reported)</span></span>}
      </summary>
      <div className="border-t border-white/10 px-3 py-2 text-slate-400">
        {capabilities.length > 0 && <>
          <div>Capabilities <span className="text-slate-500">(adapter reported)</span></div>
          <div className="mt-1 flex flex-wrap gap-1">
            {capabilities.map(([key, value]) => <span key={key} className="rounded bg-white/5 px-2 py-1">
              {key.replace(/^supports/, "").replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase()}: {value === true ? "yes" : value === false ? "no" : "unknown"}
            </span>)}
          </div>
        </>}
        <p className={`${capabilities.length > 0 ? "mt-2 " : ""}text-[11px] text-slate-500`}>Session {agent.sessionId}</p>
      </div>
    </details>
  </article>;
}

export function ConnectedAgents({ agents, error }: { agents: ConnectedAgent[]; error: string }) {
  // Each refresh runs bd against every connected repository, so it polls slower than the roster.
  const [beads, setBeads] = useState<Map<string, RepoBeads>>(new Map());
  const [expanded, setExpanded] = useState(readExpanded);
  useEffect(() => {
    let active = true;
    const refresh = () => api.connectedBeads().then((body) => {
      if (active) setBeads(new Map(body.repositories.map((repo) => [repo.repository, repo])));
    }).catch(() => undefined);
    refresh();
    const timer = window.setInterval(refresh, 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  const toggle = (repo: string) => setExpanded((current) => {
    const next = new Set(current);
    if (!next.delete(repo)) next.add(repo);
    try { localStorage.setItem(EXPANDED_KEY, JSON.stringify([...next])); } catch { /* storage blocked: this visit only */ }
    return next;
  });
  const byRepo = new Map<string, ConnectedAgent[]>();
  for (const agent of agents) {
    const repo = agent.repository ?? "No repository";
    byRepo.set(repo, [...(byRepo.get(repo) ?? []), agent]);
  }
  return <main className="col-span-2 min-h-0 min-w-0 overflow-y-auto bg-(--surface-main) px-8 py-8 max-sm:col-span-1 max-sm:px-5">
    <div className="mx-auto max-w-5xl">
      <div className="text-[11px] font-semibold uppercase tracking-[.16em] text-violet-300">Coordination</div>
      <h1 className="mt-1 text-2xl font-semibold text-white">Connected agents</h1>
      <p className="mt-2 text-sm text-slate-400">Live runtime sessions. Current work and capabilities are reported by each adapter.</p>
      {error && <p role="alert" className="mt-6 text-sm text-amber-200">{error}</p>}
      {!error && agents.length === 0 && <p className="mt-8 text-sm text-slate-400">No agents connected right now.</p>}
      {[...byRepo.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([repo, sessions]) =>
        <section key={repo} className="mt-8" aria-label={repo}>
          <h2 className="text-sm font-semibold text-slate-200">{repo} <span className="text-slate-500">({sessions.length})</span></h2>
          <div className="mt-3 space-y-2">{sessions.map((agent) => <SessionCard key={agent.sessionId} agent={agent} />)}</div>
          <RepoBeadsPanel beads={beads.get(repo)} expanded={expanded.has(repo)} onToggle={() => toggle(repo)}
            claimed={new Set(sessions.flatMap((agent) => agent.beadId ? [agent.beadId] : []))} />
        </section>)}
    </div>
  </main>;
}
