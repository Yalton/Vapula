import { FormEvent, useEffect, useRef, useState } from "react";
import { FolderKanban, Plus, RefreshCw } from "lucide-react";
import { api, ApiError, Contact, isAuthLost, Project, ProjectBead, ProjectEpic, ProjectEpicPin, ProjectPin, ProjectRepo,
  ProjectRunState, ProjectStartReply, ProjectUsageGate } from "./api";
import { agentIdentity } from "./AgentIdentity";
import { BeadGraph, beadStatus } from "./BeadGraph";
import { clockTime, fullTime, when } from "./time";

const RECENT_KEY = "vapula.projects.recent";
const RECENT_LIMIT = 8;
const REFRESH_MS = 15_000;
const WRITING_MS = 2_000;  // while label writes run in the background, the project list is read this often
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
  "not-started": "Not started: no agent pinned", "needs-owner": "Waiting on you", held: "Handed back to you", finished: "Finished", empty: "No open epics",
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
  const [list, setList] = useState<Project[]>([]);
  const [shown, setShown] = useState<string | null>(null);  // a project whose epics alone are drawn
  const [starting, setStarting] = useState(false);
  const [started, setStarted] = useState<ProjectStartReply | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  // One request per repository at a time: while the beads server stalls, polls are skipped rather than piled up.
  const inFlight = useRef(new Set<string>());

  const load = (repo: string) => {
    if (!repo || inFlight.current.has(repo)) return;
    inFlight.current.add(repo);
    setLoading(true);
    // The project list is a convenience beside the beads view: its failure never hides the beads.
    Promise.all([api.projectRepo(repo), api.projects(repo).catch((err) => { if (isAuthLost(err)) throw err; return null; })])
      .then(([reply, projects]) => {
      if (selectedRef.current === repo) { setData(reply); if (projects) setList(projects.projects); setError(""); }
    }).catch((err) => {
      if (selectedRef.current !== repo) return;
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not load the project.");
    }).finally(() => { inFlight.current.delete(repo); if (selectedRef.current === repo) setLoading(false); });
  };
  useEffect(() => {
    setData(null); setList([]); setShown(null); setStarting(false); setStarted(null); setError("");
    if (!selected) return;
    load(selected);
    const timer = window.setInterval(() => load(selected), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [selected]);
  const writing = list.some((p) => p.writing);
  useEffect(() => {
    if (!selected || !writing) return;
    const repo = selected;
    const timer = window.setInterval(() => {
      api.projects(repo).then((reply) => { if (selectedRef.current === repo) setList(reply.projects); })
        .catch((err) => { if (isAuthLost(err)) onAuthLost(); });
    }, WRITING_MS);
    return () => window.clearInterval(timer);
  }, [selected, writing]);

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
  const fail = (err: unknown) => {
    if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "The request failed.");
  };
  const replace = (project: Project) => setList((rows) => rows.map((row) => row.id === project.id ? { ...row, ...project } : row));
  const project = list.find((row) => row.id === shown) ?? null;
  const epics = data?.view ? data.view.epics.filter((epic) => !project || project.epics.includes(epic.id)) : [];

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
        <ProjectList projects={list} shown={shown} onShow={setShown} agentName={agentName}
          onRetry={(row) => api.retryProjectLabels(row.id).then((reply) => replace(reply.project)).catch(fail)}
          onGate={(row, value) => {
            if (value === "on" && !window.confirm(`Let ${agentName(row.agent)} keep working this project past the usage gate? `
              + "It still stops at the vendor's limit.")) return;
            api.setProjectUsageGate(row.id, value).then((reply) => replace(reply.project)).catch(fail);
          }}
          agents={contacts.filter((c) => !c.archived)}
          onRelease={(row) => {
            if (!window.confirm(`Release this project? The fleet stops ${agentName(row.agent)}'s work on ${row.epics.join(", ")}: `
              + "each bead it holds is labelled fleet:held, its work is pushed to a vapula/released/ branch (an open pull "
              + "request is left open, never merged), and it is handed back to you. Vapula then takes off the labels it "
              + "wrote and the epics are free. Remove fleet:held from a bead to let the fleet take it again.")) return;
            api.releaseProject(row.id).then((reply) => replace(reply.project)).catch(fail);
          }}
          onHandOff={(row, agent) => {
            if (!window.confirm(`Hand this project from ${agentName(row.agent)} to ${agentName(agent)}? Queued and paused `
              + `beads move to ${agentName(agent)}; a bead already running finishes on ${agentName(row.agent)}.`)) return;
            api.handOffProject(row.id, agent).then((reply) => replace(reply.project)).catch(fail);
          }} />
        {data.view.beads.some((b) => b.state === "held") && <BeadList title="Handed back to you" testId="held"
          beads={data.view.beads.filter((b) => b.state === "held"
            && (!project || project.epics.includes(b.epic)))} onOpen={openRun} />}
        {started && <StartedNote reply={started} agentName={agentName} onClose={() => setStarted(null)} />}
        {!starting && <button type="button" onClick={() => setStarting(true)}
          className="mb-6 inline-flex items-center gap-1.5 rounded-xl bg-violet-400/15 px-3 py-2 text-sm font-medium text-violet-100 hover:bg-violet-400/25">
          <Plus size={16} aria-hidden="true" />New project</button>}
        {starting && <StartProject repo={selected} epics={data.view.epics} projects={list}
          contacts={contacts.filter((c) => !c.archived)} onCancel={() => setStarting(false)} onAuthLost={onAuthLost}
          onStarted={(reply) => { setStarting(false); setStarted(reply); setList((rows) => [reply.project, ...rows]); load(selected); }} />}
        {data.view.epics.length === 0 && <p className="text-sm text-slate-400">No open epics in this repository.</p>}
        {epics.map((epic) => <EpicLane key={epic.id} epic={epic} agentName={agentName} onOpen={openRun}
          beads={data.view!.beads.filter((b) => b.epic === epic.id && b.id !== epic.id)} />)}
      </>}
    </main>
  </div>;
}

const GATE_LABEL: Record<ProjectUsageGate, string> = {
  inherit: "Agent's own setting", on: "Allow past the usage gate", off: "Hold at the usage gate",
};

function ProjectList({ projects, shown, onShow, agentName, agents, onRetry, onGate, onRelease, onHandOff }: {
  projects: Project[]; shown: string | null; onShow: (id: string | null) => void; agentName: (id: string | null) => string;
  agents: Contact[]; onRetry: (p: Project) => void; onGate: (p: Project, value: ProjectUsageGate) => void;
  onRelease: (p: Project) => void; onHandOff: (p: Project, agent: string) => void;
}) {
  if (projects.length === 0) return null;
  return <section className="mb-6 space-y-2" aria-label="Projects in this repository">
    {projects.map((p) => { const cancelled = p.state !== "active"; return <div key={p.id} data-testid="project"
      className={`rounded-2xl border px-4 py-3 text-sm ${shown === p.id ? "border-violet-300/30 bg-violet-300/8" : "border-white/8 bg-white/3"} ${cancelled ? "opacity-70" : ""}`}>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-semibold text-white">{agentName(p.agent)}</span>
        <span className="font-mono text-xs text-violet-300">{p.epics.join(", ")}</span>
        <span className="text-xs text-slate-400" data-testid="project-run">{cancelled ? (p.state === "releasing" ? "Releasing: holding its beads, then taking its labels off" : "Released")
          : p.run ? runState(p.run.state, p.run.usage_wait_until) : "Beads not readable now"}
          {!cancelled && p.run && p.run.needs_owner > 0 && ` · ${p.run.needs_owner} waiting on you`}</span>
        <span className="flex-1" />
        <button type="button" onClick={() => onShow(shown === p.id ? null : p.id)} className="text-xs text-violet-200 hover:underline">
          {shown === p.id ? "Show all epics" : "Show only this project"}</button>
      </div>
      {!cancelled && <div className="mt-2 flex flex-wrap items-center gap-3">
        <label className="flex items-center gap-2 text-xs text-slate-400">Usage gate
          <select aria-label={`Usage gate for ${p.id}`} value={p.past_gate} onChange={(e) => onGate(p, e.target.value as ProjectUsageGate)}
            className="rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100">
            {(Object.keys(GATE_LABEL) as ProjectUsageGate[]).map((v) => <option key={v} value={v}>{GATE_LABEL[v]}</option>)}
          </select></label>
        <span className="flex-1" />
        <label className="flex items-center gap-2 text-xs text-slate-400">Hand off to
          <select aria-label={`Hand off ${p.id}`} value="" onChange={(e) => e.target.value && onHandOff(p, e.target.value)}
            className="rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100">
            <option value="">Choose an agent</option>
            {agents.filter((c) => c.id !== p.agent).map((c) => <option key={c.id} value={c.id}>{agentIdentity(c).name}</option>)}
          </select></label>
        <button type="button" onClick={() => onRelease(p)} className="text-xs text-slate-300 hover:text-red-200 hover:underline">Release project</button>
      </div>}
      {p.writing ? <p role="status" data-testid="project-writing" className="mt-2 text-xs text-slate-400">
        {cancelled ? "Holding its beads and taking the labels off the epics…" : "Writing the agent and usage labels on the epics…"}</p>
      : p.labels !== "applied" && <div role="alert" data-testid="project-labels" className="mt-2 rounded-lg bg-amber-300/10 px-3 py-2 text-xs text-amber-100">
        {cancelled ? (p.labels === "pending" ? "Its beads are not held and the labels are not taken off the epics yet."
            : <>Not every bead was held or epic cleared; the labels stay on until all are:<FailedEpics project={p} /></>)
          : p.labels === "pending" ? "The agent and usage labels are not written on the epics yet; the fleet does not know about this project."
          : <>Not every epic got its labels, so the fleet does not run all of this project:<FailedEpics project={p} /></>}
        <button type="button" onClick={() => onRetry(p)} className="mt-1 font-semibold text-amber-50 underline">
          {cancelled ? "Try the release again" : "Write the labels again"}</button>
      </div>}
    </div>; })}
  </section>;
}

function FailedEpics({ project }: { project: Project }) {
  return <ul className="mt-1 list-disc pl-5">{project.labels_failed.map((f) => <li key={f.epic}><span className="font-mono">{f.epic}</span>: {f.error}</li>)}</ul>;
}

function StartedNote({ reply, agentName, onClose }: { reply: ProjectStartReply; agentName: (id: string | null) => string; onClose: () => void }) {
  if (reply.replaced.length === 0 && reply.other_pins.length === 0) return null;
  return <section data-testid="project-started" className="mb-6 rounded-2xl border border-white/8 bg-white/3 px-4 py-3 text-sm text-slate-300">
    {reply.replaced.map((r) => <p key={r.epic}><span className="font-mono text-violet-300">{r.epic}</span> was pinned to {agentName(r.agent)}; it goes to {agentName(reply.project.agent)}.</p>)}
    {reply.other_pins.length > 0 && <>
      <p className="mt-1">These beads keep their own pin and do not run on {agentName(reply.project.agent)}:</p>
      <ul className="list-disc pl-5">{reply.other_pins.map((pin) => <li key={pin.id}><span className="font-mono text-violet-300">{pin.id}</span>: {pin.team ? `team ${pin.team}` : agentName(pin.agent)}</li>)}</ul>
    </>}
    <button type="button" onClick={onClose} className="mt-2 text-xs text-violet-200 hover:underline">Dismiss</button>
  </section>;
}

function StartProject({ repo, epics, projects, contacts, onCancel, onStarted, onAuthLost }: {
  repo: string; epics: ProjectEpic[]; projects: Project[]; contacts: Contact[];
  onCancel: () => void; onStarted: (reply: ProjectStartReply) => void; onAuthLost: () => void;
}) {
  const taken = new Map(projects.filter((p) => p.state !== "released").flatMap((p) => p.epics.map((e) => [e, p] as const)));
  const choices = epics.filter((epic) => !epic.closed);
  const [chosen, setChosen] = useState<string[]>([]);
  const [agent, setAgent] = useState(contacts[0]?.id ?? "");
  const [gate, setGate] = useState<ProjectUsageGate>("inherit");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const toggle = (id: string) => setChosen((list) => list.includes(id) ? list.filter((e) => e !== id) : [...list, id]);
  const agentLabel = (id: string) => { const c = contacts.find((contact) => contact.id === id); return c ? agentIdentity(c).name : id; };
  const send = (replace: boolean): Promise<void> => {
    setBusy(true); setError("");
    return api.startProject({ repo, epics: chosen, agent, past_usage_gate: gate, ...(replace ? { replace } : {}) }).then(onStarted).catch((err) => {
      if (isAuthLost(err)) { onAuthLost(); return; }
      if (!replace && err instanceof ApiError && err.status === 409 && err.field === "replace") {
        const pins = (err.detail.pins ?? []) as ProjectEpicPin[];
        const kept = (err.detail.other_pins ?? []) as ProjectPin[];
        const question = `${pins.map((pin) => `${pin.epic} is pinned to ${agentLabel(pin.agent)}`).join("; ")}. `
          + `Take ${pins.length === 1 ? "it" : "them"} over for ${agentLabel(agent)}?`
          + (kept.length ? ` ${kept.length} bead${kept.length === 1 ? "" : "s"} under them keep their own pin.` : "");
        if (window.confirm(question)) return send(true);
        setError("Not started: choose other epics or agree to take them over.");
        return;
      }
      setError(err instanceof ApiError || err instanceof Error ? err.message : "Could not start the project.");
    }).finally(() => setBusy(false));
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (chosen.length === 0) { setError("Choose at least one epic."); return; }
    if (gate === "on" && !window.confirm(`Let ${agentLabel(agent)} keep working this project past the usage gate? `
      + "It still stops at the vendor's limit.")) return;
    send(false);
  };
  return <form onSubmit={submit} data-testid="start-project" aria-label="New project"
    className="mb-7 rounded-2xl border border-violet-300/20 bg-violet-300/5 px-5 py-4 text-sm text-slate-200">
    <h3 className="text-base font-semibold text-white">New project</h3>
    <fieldset className="mt-3"><legend className="text-xs font-semibold uppercase tracking-wider text-slate-400">Source</legend>
      <label className="mr-4"><input type="radio" checked readOnly className="mr-1.5" />Existing beads</label>
      <label className="text-slate-500" title="Comes with the planning chat"><input type="radio" disabled className="mr-1.5" />Spec or concept (coming)</label>
    </fieldset>
    <fieldset className="mt-3"><legend className="text-xs font-semibold uppercase tracking-wider text-slate-400">Epics</legend>
      {choices.length === 0 && <p className="text-slate-400">No open epics to start.</p>}
      {choices.map((epic) => {
        const owner = taken.get(epic.id);
        const why = epic.team ? `team ${epic.team} has it` : owner ? "in another project" : "";
        return <label key={epic.id} className={`flex items-baseline gap-2 py-0.5 ${why ? "text-slate-500" : ""}`}>
          <input type="checkbox" disabled={!!why} checked={chosen.includes(epic.id)} onChange={() => toggle(epic.id)}
            aria-label={`Epic ${epic.id}`} />
          <span className="font-mono text-xs text-violet-300">{epic.id}</span><span className="min-w-0 flex-1 truncate">{epic.title}</span>
          <span className="shrink-0 text-xs text-slate-400">{epic.counts.total} beads{epic.agent ? ` · now ${epic.agent}` : ""}{why ? ` · ${why}` : ""}</span>
        </label>;
      })}
    </fieldset>
    <label className="mt-3 block"><span className="text-xs font-semibold uppercase tracking-wider text-slate-400">Agent</span>
      <select aria-label="Agent" value={agent} onChange={(e) => setAgent(e.target.value)}
        className="mt-1 block rounded-lg border border-white/10 bg-black/20 px-2 py-1.5 text-slate-100">
        {contacts.map((c) => <option key={c.id} value={c.id}>{agentIdentity(c).name}</option>)}
      </select></label>
    <label className="mt-3 block"><span className="text-xs font-semibold uppercase tracking-wider text-slate-400">Usage gate</span>
      <select aria-label="Usage gate" value={gate} onChange={(e) => setGate(e.target.value as ProjectUsageGate)}
        className="mt-1 block rounded-lg border border-white/10 bg-black/20 px-2 py-1.5 text-slate-100">
        {(Object.keys(GATE_LABEL) as ProjectUsageGate[]).map((v) => <option key={v} value={v}>{GATE_LABEL[v]}</option>)}
      </select>
      <span className="mt-1 block text-xs text-slate-400">Allowing past the gate still stops at the vendor's limit.</span></label>
    <label className="mt-3 flex items-center gap-2 text-slate-500">
      <input type="checkbox" disabled aria-label="Wait for plan approval" />Wait for my approval of the plan
      <span className="text-xs">(for a planned breakdown; existing beads are already your plan)</span></label>
    {error && <p role="alert" className="mt-3 rounded-lg bg-red-400/10 px-3 py-2 text-red-200">{error}</p>}
    <div className="mt-4 flex gap-2">
      <button type="submit" disabled={busy || !agent} className="rounded-xl bg-violet-400/25 px-3 py-2 font-medium text-violet-50 hover:bg-violet-400/35 disabled:opacity-50">
        {busy ? "Starting…" : "Start"}</button>
      <button type="button" onClick={onCancel} className="rounded-xl px-3 py-2 text-slate-300 hover:bg-white/5">Cancel</button>
    </div>
  </form>;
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
      {b.released_branch && <span className="shrink-0 font-mono text-xs text-slate-300" data-testid="released-branch">{b.released_branch}</span>}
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
