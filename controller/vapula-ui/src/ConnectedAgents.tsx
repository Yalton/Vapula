import { useEffect, useState } from "react";
import { api, ConnectedAgent, RepoBead, RepoBeads } from "./api";

function BeadRow({ bead }: { bead: RepoBead }) {
  return <li className="flex gap-2 truncate">
    <span className="text-slate-500">{bead.priority === null ? "" : `P${bead.priority}`}</span>
    <span className="text-slate-300">{bead.beadId}</span>
    <span className="truncate">{bead.title}</span>
    {bead.assignee && <span className="text-slate-500">· {bead.assignee}</span>}
  </li>;
}

function RemainingBeads({ beads }: { beads: RepoBeads | undefined }) {
  if (!beads) return null;
  if (beads.state === "not-enrolled") return <p className="mt-3 text-xs text-slate-500">No shared Beads database for this repository.</p>;
  if (beads.state === "conflict") return <p className="mt-3 text-xs text-amber-200">Sessions report different Beads databases: {(beads.databases ?? []).join(", ")}.</p>;
  if (beads.state !== "ok") return <p className="mt-3 text-xs text-amber-200">Could not read this repository's Beads.</p>;
  return <div className="mt-3 grid gap-3 text-xs text-slate-400 md:grid-cols-2" aria-label={`${beads.repository} beads`}>
    <div>
      <div className="font-semibold text-slate-300">In progress ({beads.inProgress.length})</div>
      <ul className="mt-1 space-y-1">{beads.inProgress.map((bead) => <BeadRow key={bead.beadId} bead={bead} />)}</ul>
    </div>
    <div>
      <div className="font-semibold text-slate-300">Ready ({beads.ready.length})</div>
      <ul className="mt-1 space-y-1">{beads.ready.map((bead) => <BeadRow key={bead.beadId} bead={bead} />)}</ul>
    </div>
  </div>;
}

export function ConnectedAgents({ agents, error }: { agents: ConnectedAgent[]; error: string }) {
  // Each refresh runs bd against every connected repository, so it polls slower than the roster.
  const [beads, setBeads] = useState<Map<string, RepoBeads>>(new Map());
  useEffect(() => {
    let active = true;
    const refresh = () => api.connectedBeads().then((body) => {
      if (active) setBeads(new Map(body.repositories.map((repo) => [repo.repository, repo])));
    }).catch(() => undefined);
    refresh();
    const timer = window.setInterval(refresh, 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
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
          <div className="mt-3 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {sessions.map((agent) => <article key={agent.sessionId} className="rounded-2xl border border-white/10 bg-white/5 p-4">
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0 truncate text-sm font-semibold text-white">{agent.agentId}</div>
                <span className="rounded-full bg-violet-400/15 px-2 py-1 text-xs text-violet-200">{agent.status.replaceAll("_", " ")}</span>
              </div>
              <p className="mt-2 truncate text-xs text-slate-400">{agent.runtime}{typeof agent.capabilities.runtimeVersion === "string" ? ` ${agent.capabilities.runtimeVersion}` : ""}{agent.model.provider ? ` · ${agent.model.provider}` : ""}{agent.model.id ? ` · ${agent.model.id}` : ""}</p>
              {agent.beadId && <p className="mt-3 text-xs text-slate-300">Working on: {agent.beadId} <span className="text-slate-500">(reported)</span></p>}
              {Object.keys(agent.capabilities).length > 0 && <div className="mt-3 text-xs text-slate-400">
                <div>Capabilities <span className="text-slate-500">(adapter reported)</span></div>
                <div className="mt-1 flex flex-wrap gap-1">
                  {Object.entries(agent.capabilities).filter(([key]) => key !== "runtimeVersion").map(([key, value]) =>
                    <span key={key} className="rounded bg-white/5 px-2 py-1">
                      {key.replace(/^supports/, "").replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase()}: {value === true ? "yes" : value === false ? "no" : "unknown"}
                    </span>)}
                </div>
              </div>}
              <p className="mt-3 text-[11px] text-slate-500">Session {agent.sessionId}</p>
            </article>)}
          </div>
          <RemainingBeads beads={beads.get(repo)} />
        </section>)}
    </div>
  </main>;
}
