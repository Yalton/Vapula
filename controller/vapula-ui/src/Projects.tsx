import { FormEvent, useEffect, useRef, useState } from "react";
import { FolderKanban, Plus, RefreshCw, Trash2, Users, X } from "lucide-react";
import { api, ApiError, Breakdown, Contact, isAuthLost, PendingBead, Project, ProjectBead, ProjectEpic, ProjectEpicPin, ProjectPin, ProjectRepo,
  ProjectRunState, ProjectStartReply, ProjectUsageGate, Thread } from "./api";
import { agentIdentity } from "./AgentIdentity";
import { BeadGraph, beadStatus } from "./BeadGraph";
import { TeamJobs } from "./TeamJobs";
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
  running: "Running", "between-runs": "Between runs: no agent working now, waiting for the fleet's next pass", "usage-wait": "Waiting for usage reset", queued: "Queued for the fleet",
  "not-started": "Not started: no agent pinned", "needs-owner": "Waiting on you", held: "Handed back to you", finished: "Finished", empty: "No open epics",
};

// The fleet's scan Vapula started after the owner's change, in place of "waiting for the next pass".
const SCAN_LABEL = { starting: "Starting now: the fleet is scanning for work", queued: "Starting soon: queued behind the scan already running" };

function runState(state: ProjectRunState, wait: string | null, scan?: string) {
  if ((state === "between-runs" || state === "queued") && (scan === "starting" || scan === "queued")) return SCAN_LABEL[scan];
  return state === "usage-wait" && wait ? `${RUN_STATE_LABEL[state]} until ${clockTime(when(wait))}` : RUN_STATE_LABEL[state];
}

/** The unified Projects pane (vap-2vv3): single-agent epic runs and multi-agent team jobs in one place. */
export function Projects({ contacts, onOpenThread, onAuthLost, mode = "epics", onModeChange, selectedTeam = null, onSelectTeam }:
  { contacts: Contact[]; onOpenThread: (contactId: string, threadId: string) => void; onAuthLost: () => void;
    mode?: "epics" | "team"; onModeChange?: (next: "epics" | "team") => void;
    selectedTeam?: Thread | null; onSelectTeam?: (t: Thread | null) => void }) {
  const [recent, setRecent] = useState<string[]>(loadRecent);
  const [selected, setSelected] = useState(recent[0] ?? "");
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [name, setName] = useState("");
  const [data, setData] = useState<ProjectRepo | null>(null);
  const [list, setList] = useState<Project[]>([]);
  const [shown, setShown] = useState<string | null>(null);  // a project whose epics alone are drawn
  const [starting, setStarting] = useState<{ ids: string[]; nonce: number } | null>(null);
  const startSeq = useRef(0);
  const startFormRef = useRef<HTMLDivElement>(null);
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
    setData(null); setList([]); setShown(null); setStarting(null); setStarted(null); setError("");
    if (!selected) return;
    load(selected);
    const timer = window.setInterval(() => load(selected), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [selected]);
  // While labels are written or a planning turn is queued or running, the project list is read more often.
  const writing = list.some((p) => p.writing || !!p.scan || (p.planning != null && PLANNING_BUSY.includes(p.planning.state)));
  useEffect(() => {
    if (!selected || !writing) return;
    const repo = selected;
    const timer = window.setInterval(() => {
      api.projects(repo).then((reply) => { if (selectedRef.current === repo) setList(reply.projects); })
        .catch((err) => { if (isAuthLost(err)) onAuthLost(); });
    }, WRITING_MS);
    return () => window.clearInterval(timer);
  }, [selected, writing]);
  useEffect(() => {
    if (starting !== null) {
      startFormRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
      startFormRef.current?.focus();
    }
  }, [starting]);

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
  const taken = new Set(list.filter((row) => row.state !== "released").flatMap((row) => row.epics));
  const available = data?.view?.epics.filter((epic) => !epic.closed && !epic.team && !taken.has(epic.id)) ?? [];
  const openEpics = data?.view?.epics.filter((epic) => !epic.closed) ?? [];
  const finished = data?.view?.finished?.filter((epic) => !project || project.epics.includes(epic.id)) ?? [];
  // A closed epic needs no labels: a failure to label it is no warning (vap-kik1).
  const closedEpics = new Set([...(data?.view?.finished ?? []), ...(data?.view?.epics ?? [])]
    .filter((epic) => epic.closed).map((epic) => epic.id));
  const assign = (ids: string[]) => { setShown(null); setStarting({ ids, nonce: ++startSeq.current }); };

  const modeToggle = onModeChange && <div className="mt-3 flex gap-1.5 rounded-xl bg-black/25 p-1" role="tablist" aria-label="Project type">
    <button type="button" role="tab" aria-selected={mode === "epics"} onClick={() => onModeChange("epics")}
      className={`flex flex-1 items-center justify-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${mode === "epics" ? "bg-violet-400/20 text-white" : "text-slate-400 hover:text-slate-200"}`}>
      <FolderKanban size={13} aria-hidden="true" />Single-agent
    </button>
    <button type="button" role="tab" aria-selected={mode === "team"} onClick={() => onModeChange("team")}
      className={`flex flex-1 items-center justify-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${mode === "team" ? "bg-violet-400/20 text-white" : "text-slate-400 hover:text-slate-200"}`}>
      <Users size={13} aria-hidden="true" />Team jobs
    </button>
  </div>;

  if (mode === "team" && onSelectTeam) {
    return <div className="col-span-2 flex min-h-0 min-w-0 bg-(--surface-main) max-sm:col-span-1 max-sm:flex-col">
      <div className="flex w-[22rem] shrink-0 flex-col border-r border-white/8 bg-(--surface-band) max-sm:w-full">
        <div className="border-b border-white/8 px-5 pb-4 pt-5">
          <div className="text-[11px] font-semibold uppercase tracking-[.16em] text-violet-300">Project runs</div>
          <h1 className="mt-1 text-xl font-semibold text-white">Projects</h1>
          {modeToggle}
        </div>
        <div className="min-h-0 flex-1">
          <TeamJobs contacts={contacts} selected={selectedTeam} onSelect={onSelectTeam} onAuthLost={onAuthLost} />
        </div>
      </div>
      <main className="flex min-w-0 flex-1 items-center justify-center bg-(--surface-main) max-sm:hidden">
        <div className="max-w-md px-8 text-center">
          <div className="mx-auto mb-5 flex h-16 w-16 items-center justify-center rounded-3xl bg-violet-400/10 text-violet-200 ring-1 ring-violet-300/15"><Users size={28} /></div>
          <h2 className="text-xl font-semibold tracking-tight text-white">Team projects</h2>
          <p className="mt-2 text-sm leading-6 text-slate-400">Choose a team job on the left or start a new one with a lead, builders, and reviewers.</p>
        </div>
      </main>
    </div>;
  }

  return <div className="col-span-2 flex min-h-0 min-w-0 bg-(--surface-main) max-sm:col-span-1 max-sm:flex-col">
    <section className="flex w-[22rem] shrink-0 flex-col border-r border-white/8 bg-(--surface-band) max-sm:h-60 max-sm:w-full max-sm:border-b" aria-label="Project repositories">
      <header className="border-b border-white/8 px-5 py-5">
        <div className="text-[11px] font-semibold uppercase tracking-[.16em] text-violet-300">Project runs</div>
        <h1 className="mt-1 text-xl font-semibold text-white">Projects</h1>
        {modeToggle}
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
        {recent.map((repo) => <div key={repo}
          className={`group relative mb-1 rounded-xl ${selected === repo ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <button type="button" onClick={() => setSelected(repo)} aria-current={selected === repo ? "page" : undefined}
            className="w-full truncate rounded-xl px-3 py-3 pr-9 text-left text-sm font-semibold text-slate-100">{repo}</button>
          <button type="button" aria-label={`Remove ${repo}`} title="Remove from list"
            onClick={(e) => {
              e.stopPropagation();
              const next = recent.filter((r) => r !== repo);
              setRecent(next); saveRecent(next);
              if (selected === repo) setSelected(next[0] ?? "");
            }}
            className="absolute right-2 top-2.5 rounded-lg p-1 text-slate-500 opacity-70 transition hover:bg-white/10 hover:text-slate-100 group-hover:opacity-100">
            <X size={14} aria-hidden="true" />
          </button>
        </div>)}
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
          {(() => {
            // Which bead the headline is about: the live one while running, else the first between runs.
            const focus = data.view.state === "running" ? data.view.beads.find((b) => b.state === "in-progress")
              : data.view.state === "between-runs" ? data.view.beads.find((b) => b.state === "between-runs") : undefined;
            if (!focus) return null;
            return <span data-testid="project-focus" className="text-slate-400"> · <span className="font-mono text-xs text-violet-300">{focus.id}</span>
              {" "}{beadStatus(focus)}
              {focus.ticket?.live?.contact && <button type="button" onClick={() => onOpenThread(focus.ticket!.live!.contact!, focus.ticket!.live!.thread_id)}
                className="ml-2 text-xs text-violet-200 hover:underline">Open the live run</button>}</span>;
          })()}
        </p>
        {data.view.needs_owner.length > 0 && <BeadList title={`Waiting on you (${data.view.needs_owner.length})`}
          testId="needs-owner" beads={data.view.needs_owner} onOpen={openRun} />}
        {(data.view.pending_approval ?? []).length > 0 && <PendingList repo={selected} beads={data.view.pending_approval!}
          onDone={() => load(selected)} onAuthLost={onAuthLost} />}
        {data.view.assumptions.length > 0 && <BeadList title={`Assumptions to review (${data.view.assumptions.length})`}
          testId="assumptions" beads={data.view.assumptions} onOpen={openRun} />}
        <ProjectList projects={list} shown={shown} onShow={setShown} agentName={agentName} closedEpics={closedEpics}
          onRetry={(row) => api.retryProjectLabels(row.id).then((reply) => replace(reply.project)).catch(fail)}
          onGate={(row, value) => {
            if (value === "on" && !window.confirm(`Let ${agentName(row.agent)} keep working this project past the usage gate? `
              + "It still stops at the vendor's limit.")) return;
            api.setProjectUsageGate(row.id, value).then((reply) => replace(reply.project)).catch(fail);
          }}
          onBudget={(row, body) => {
            api.setProjectUsageBudget(row.id, body).then((reply) => replace(reply.project)).catch(fail);
          }}
          agents={contacts.filter((c) => !c.archived)}
          onRelease={(row) => {
            const written = Object.keys(row.plan_beads ?? {}).length;
            if (row.state === "planning" && !mayHaveBeads(row)) {
              if (!window.confirm(`Stop planning this project? ${agentName(row.agent)}'s planning chat stops; nothing was written to beads.`)) return;
              api.releaseProject(row.id).then((reply) => replace(reply.project)).catch(fail);
              return;
            }
            if (unapprovedPlan(row)) {
              if (!window.confirm(`Release this project before its plan is approved? The ${written || "any"} beads written from the plan `
                + "are closed as dropped, except any someone has started or claimed: those are left open and listed.")) return;
              api.releaseProject(row.id).then((reply) => replace(reply.project)).catch(fail);
              return;
            }
            const pinned = Object.keys(row.bead_pins ?? {}).length;
            if (!window.confirm(`Release this project? The fleet stops ${agentName(row.agent)}'s work on ${row.epics.join(", ")}`
              + (pinned ? ` and the ${pinned} bead${pinned === 1 ? "" : "s"} you gave to another agent` : "") + ": "
              + "each bead it holds is labelled fleet:held, its work is pushed to a vapula/released/ branch (an open pull "
              + "request is left open, never merged), and it is handed back to you. Vapula then takes off the labels it "
              + "wrote and the epics are free. Remove fleet:held from a bead to let the fleet take it again.")) return;
            api.releaseProject(row.id).then((reply) => replace(reply.project)).catch(fail);
          }}
          onHandOff={(row, agent) => {
            const pinned = Object.keys(row.bead_pins ?? {}).length;
            if (!window.confirm(`Hand this project from ${agentName(row.agent)} to ${agentName(agent)}? Queued and paused `
              + `beads move to ${agentName(agent)}; a bead already running finishes on ${agentName(row.agent)}.`
              + (pinned ? ` The ${pinned} bead${pinned === 1 ? "" : "s"} you gave to an agent of your own choosing stay${pinned === 1 ? "s" : ""} there.` : ""))) return;
            api.handOffProject(row.id, agent).then((reply) => replace(reply.project)).catch(fail);
          }}
          onDelete={(row) => {
            if (!window.confirm(`Delete project ${row.epics.join(", ") || row.id}? This removes the project record from Vapula (beads and git branches stay intact).`)) return;
            api.deleteProject(row.id).then(() => {
              setList((rows) => rows.filter((r) => r.id !== row.id));
              if (shown === row.id) setShown(null);
            }).catch(fail);
          }} />
        {data.view.beads.some((b) => b.state === "held") && <BeadList title="Handed back to you" testId="held"
          beads={data.view.beads.filter((b) => b.state === "held"
            && (!project || project.epics.includes(b.epic)))} onOpen={openRun} />}
        {started && <StartedNote reply={started} agentName={agentName} onClose={() => setStarted(null)} />}
        <div className="mb-6 flex flex-wrap gap-2">
          {starting === null && <button type="button" onClick={() => assign([])}
            className="inline-flex items-center gap-1.5 rounded-xl bg-violet-400/15 px-3 py-2 text-sm font-medium text-violet-100 hover:bg-violet-400/25">
            <Plus size={16} aria-hidden="true" />New project</button>}
          {available.length > 0 && <button type="button" onClick={() => assign(available.map((epic) => epic.id))}
            className="rounded-xl bg-violet-400/15 px-3 py-2 text-sm font-medium text-violet-100 hover:bg-violet-400/25">
            {available.length === openEpics.length ? "Assign all open epics" : `Assign ${available.length} available epic${available.length === 1 ? "" : "s"}`}
          </button>}
        </div>
        {starting !== null && <div ref={startFormRef} tabIndex={-1}><StartProject key={starting.nonce} repo={selected} epics={data.view.epics}
          initialEpics={starting.ids} projects={list} contacts={contacts.filter((c) => !c.archived)}
          onCancel={() => setStarting(null)} onAuthLost={onAuthLost}
          onStarted={(reply) => { setStarting(null); setStarted(reply); setList((rows) => [reply.project, ...rows]); load(selected); }}
          onPlanned={(planned) => { setStarting(null); setList((rows) => [planned, ...rows]); setShown(planned.id); }} /></div>}
        {project && PLAN_STATES.includes(project.state) && <PlanningView project={project} agentName={agentName}
          onAuthLost={onAuthLost} onSent={replace} />}
        {data.view.complete ? <p data-testid="project-complete" className="mb-4 text-sm text-emerald-200">
          <span className="font-semibold">Project complete.</span>{data.view.totals && <span className="text-slate-400">
            {` ${data.view.totals.closed} bead${data.view.totals.closed === 1 ? "" : "s"} closed`}
            {data.view.totals.deferred > 0 && `, ${data.view.totals.deferred} deferred`}
            {data.view.totals.open > 0 && `, ${data.view.totals.open} still open`}.</span>}
          {data.view.integration_pull && <IntegrationPull pull={data.view.integration_pull} />}</p>
          : data.view.epics.length === 0 && <p className="text-sm text-slate-400">No open epics in this repository.</p>}
        {epics.map((epic) => <EpicLane key={epic.id} epic={epic} agentName={agentName} onOpen={openRun}
          integrationPull={data.view!.integration_pull ?? null}
          onAssign={!epic.closed && !epic.team && !taken.has(epic.id) ? () => assign([epic.id]) : null}
          project={list.find((row) => row.state === "active" && row.epics.includes(epic.id)) ?? null}
          agents={contacts.filter((c) => !c.archived)} onAuthLost={onAuthLost}
          onPinned={(row) => { replace(row); load(selected); }}
          beads={data.view!.beads.filter((b) => b.epic === epic.id && b.id !== epic.id)} />)}
        {finished.length > 0 && <details data-testid="finished-epics" open={data.view.complete || undefined} className="mt-2">
          <summary className="mb-4 cursor-pointer text-sm font-semibold text-slate-300">
            Finished ({finished.length} epic{finished.length === 1 ? "" : "s"})</summary>
          {finished.map((epic) => <EpicLane key={epic.id} epic={epic} finished agentName={agentName} onOpen={openRun}
            onAssign={null} project={null} agents={[]} onAuthLost={onAuthLost} onPinned={() => {}}
            beads={(data.view!.finished_beads ?? []).filter((b) => b.epic === epic.id && b.id !== epic.id)} />)}
        </details>}
      </>}
    </main>
  </div>;
}

const GATE_LABEL: Record<ProjectUsageGate, string> = {
  inherit: "Agent's own setting", on: "Allow past the usage gate", off: "Hold at the usage gate",
};

function ProjectList({ projects, shown, onShow, agentName, agents, onRetry, onGate, onBudget, onRelease, onHandOff, onDelete, closedEpics }: {
  projects: Project[]; shown: string | null; onShow: (id: string | null) => void; agentName: (id: string | null) => string;
  closedEpics: Set<string>;
  agents: Contact[]; onRetry: (p: Project) => void; onGate: (p: Project, value: ProjectUsageGate) => void;
  onBudget: (p: Project, body: { weekly_budget_pct?: number | null; daily_pace_pct?: number | null }) => void;
  onRelease: (p: Project) => void; onHandOff: (p: Project, agent: string) => void; onDelete: (p: Project) => void;
}) {
  if (projects.length === 0) return null;
  return <section className="mb-6 space-y-2" aria-label="Projects in this repository">
    {projects.map((p0) => {
      // An active project's failures on epics closed since are dropped; with none left, no warning.
      const failed = p0.state === "active" ? p0.labels_failed.filter((f) => !closedEpics.has(f.epic)) : p0.labels_failed;
      const p = failed.length === p0.labels_failed.length ? p0
        : { ...p0, labels_failed: failed, labels: failed.length ? p0.labels : "applied" as const };
      const planning = PLAN_STATES.includes(p.state); const cancelled = p.state !== "active" && !planning; return <div key={p.id} data-testid="project"
      className={`rounded-2xl border px-4 py-3 text-sm ${shown === p.id ? "border-violet-300/30 bg-violet-300/8" : "border-white/8 bg-white/3"} ${cancelled ? "opacity-70" : ""}`}>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-semibold text-white">{agentName(p.agent)}</span>
        <span className="font-mono text-xs text-violet-300">{planning ? `planned from a ${p.source}` : p.epics.join(", ")}</span>
        <span className="text-xs text-slate-400" data-testid="project-run">{planning ? planningState(p) : cancelled ? (p.state === "releasing" ? (unapprovedPlan(p)
            ? "Releasing: closing the plan's beads" : "Releasing: holding its beads, then taking its labels off") : "Released")
          : p.run ? runState(p.run.state, p.run.usage_wait_until, p.scan) : "Beads not readable now"}
          {!cancelled && !planning && p.run && p.run.needs_owner > 0 && ` · ${p.run.needs_owner} waiting on you`}</span>
        <span className="flex-1" />
        <button type="button" onClick={() => onShow(shown === p.id ? null : p.id)} className="text-xs text-violet-200 hover:underline">
          {shown === p.id ? (planning ? "Hide the plan" : "Show all epics") : (planning ? "Open the plan" : "Show only this project")}</button>
        <button type="button" onClick={() => onDelete(p)} aria-label={`Delete project ${p.id}`} title="Delete project"
          className="inline-flex items-center gap-1 text-xs text-slate-400 hover:text-rose-200 hover:underline">
          <Trash2 size={12} aria-hidden="true" />Delete</button>
      </div>
      {!cancelled && <div className="mt-2 flex flex-wrap items-center gap-3">
        <label className="flex items-center gap-2 text-xs text-slate-400">Usage gate
          <select aria-label={`Usage gate for ${p.id}`} value={p.past_gate} onChange={(e) => onGate(p, e.target.value as ProjectUsageGate)}
            className="rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100">
            {(Object.keys(GATE_LABEL) as ProjectUsageGate[]).map((v) => <option key={v} value={v}>{GATE_LABEL[v]}</option>)}
          </select></label>
        <label className="flex items-center gap-1.5 text-xs text-slate-400">Weekly cap (%)
          <input type="number" min={1} max={100} step={1} placeholder="∞" aria-label={`Weekly usage cap for ${p.id}`}
            defaultValue={p.weekly_budget_pct ?? ""} key={`${p.id}-wk-${p.weekly_budget_pct ?? ""}`}
            onBlur={(e) => {
              const raw = e.target.value.trim();
              const next = raw === "" ? null : Number(raw);
              if (next !== (p.weekly_budget_pct ?? null)) onBudget(p, { weekly_budget_pct: next });
            }}
            className="w-16 rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100" /></label>
        <label className="flex items-center gap-1.5 text-xs text-slate-400">Daily pace (%)
          <input type="number" min={0.5} max={100} step={0.5} placeholder="∞" aria-label={`Daily usage pace for ${p.id}`}
            defaultValue={p.daily_pace_pct ?? ""} key={`${p.id}-day-${p.daily_pace_pct ?? ""}`}
            onBlur={(e) => {
              const raw = e.target.value.trim();
              const next = raw === "" ? null : Number(raw);
              if (next !== (p.daily_pace_pct ?? null)) onBudget(p, { daily_pace_pct: next });
            }}
            className="w-16 rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100" /></label>
        {p.usage_budget && (p.usage_budget.weekly_budget_pct !== null || p.usage_budget.daily_pace_pct !== null) &&
          <span data-testid="project-budget-status"
            className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${p.usage_budget.paused ? "bg-amber-400/20 text-amber-200" : "bg-white/8 text-slate-300"}`}
            title={p.usage_budget.reason || undefined}>
            {p.usage_budget.paused ? "Budget paused: " : ""}
            {p.usage_budget.weekly_budget_pct !== null ? `${p.usage_budget.weekly_used_pct.toFixed(1)}% / ${p.usage_budget.weekly_budget_pct}% wk` : ""}
            {p.usage_budget.weekly_budget_pct !== null && p.usage_budget.daily_pace_pct !== null ? " · " : ""}
            {p.usage_budget.daily_pace_pct !== null ? `${p.usage_budget.daily_used_pct.toFixed(1)}% / ${p.usage_budget.daily_pace_pct}% day` : ""}
          </span>}
        <span className="flex-1" />
        {!planning && <label className="flex items-center gap-2 text-xs text-slate-400">Hand off to
          <select aria-label={`Hand off ${p.id}`} value="" onChange={(e) => e.target.value && onHandOff(p, e.target.value)}
            className="rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-xs text-slate-100">
            <option value="">Choose an agent</option>
            {agents.filter((c) => c.id !== p.agent).map((c) => <option key={c.id} value={c.id}>{agentIdentity(c).name}</option>)}
          </select></label>}
        <button type="button" onClick={() => onRelease(p)} className="text-xs text-slate-300 hover:text-red-200 hover:underline">
          {p.state === "planning" && !mayHaveBeads(p) ? "Stop planning" : "Release project"}</button>
      </div>}
      {p.writing ? <p role="status" data-testid="project-writing" className="mt-2 text-xs text-slate-400">
        {cancelled ? "Holding its beads and taking the labels off the epics…"
          : p.state === "creating" ? "Writing the plan's beads…" : "Writing the agent and usage labels on the epics…"}</p>
      : p.state === "creating" ? <div role="alert" data-testid="project-labels" className="mt-2 rounded-lg bg-amber-300/10 px-3 py-2 text-xs text-amber-100">
        {p.labels === "partial" ? <>Not every bead of the plan was written; nothing runs until all are:<FailedEpics project={p} /></>
          : "The plan's beads are not written yet."}
        <button type="button" onClick={() => onRetry(p)} className="mt-1 block font-semibold text-amber-50 underline">Write the rest</button>
      </div>
      : !planning && p.labels !== "applied" && <div role="alert" data-testid="project-labels" className="mt-2 rounded-lg bg-amber-300/10 px-3 py-2 text-xs text-amber-100">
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

function StartProject({ repo, epics, initialEpics, projects, contacts, onCancel, onStarted, onPlanned, onAuthLost }: {
  repo: string; epics: ProjectEpic[]; initialEpics: string[]; projects: Project[]; contacts: Contact[];
  onCancel: () => void; onStarted: (reply: ProjectStartReply) => void; onPlanned: (project: Project) => void; onAuthLost: () => void;
}) {
  const [source, setSource] = useState<"beads" | "plan">("beads");
  const [kind, setKind] = useState<"spec" | "concept">("concept");
  const [text, setText] = useState("");
  const [approval, setApproval] = useState(true);
  const taken = new Map(projects.filter((p) => p.state !== "released").flatMap((p) => p.epics.map((e) => [e, p] as const)));
  const choices = epics.filter((epic) => !epic.closed);
  const [chosen, setChosen] = useState<string[]>(initialEpics);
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
    if (source === "plan") {
      if (!text.trim()) { setError(`Write the ${kind} first.`); return; }
      if (gate === "on" && !window.confirm(`Let ${agentLabel(agent)} plan past the usage gate? It still stops at the vendor's limit.`)) return;
      setBusy(true); setError("");
      api.planProject({ repo, agent, kind, text, past_usage_gate: gate, approval }).then((reply) => onPlanned(reply.project))
        .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not start planning."); })
        .finally(() => setBusy(false));
      return;
    }
    if (chosen.length === 0) { setError("Choose at least one epic."); return; }
    if (gate === "on" && !window.confirm(`Let ${agentLabel(agent)} keep working this project past the usage gate? `
      + "It still stops at the vendor's limit.")) return;
    send(false);
  };
  return <form onSubmit={submit} data-testid="start-project" aria-label="New project"
    className="mb-7 rounded-2xl border border-violet-300/20 bg-violet-300/5 px-5 py-4 text-sm text-slate-200">
    <h3 className="text-base font-semibold text-white">New project</h3>
    <fieldset className="mt-3"><legend className="text-xs font-semibold uppercase tracking-wider text-slate-400">Source</legend>
      <label className="mr-4"><input type="radio" name="project-source" checked={source === "beads"} onChange={() => setSource("beads")}
        className="mr-1.5" />Existing beads</label>
      <label><input type="radio" name="project-source" checked={source === "plan"} onChange={() => setSource("plan")}
        className="mr-1.5" />Spec or concept</label>
    </fieldset>
    {source === "plan" && <div className="mt-3">
      <label className="block"><span className="text-xs font-semibold uppercase tracking-wider text-slate-400">What you are giving</span>
        <select aria-label="What you are giving" value={kind} onChange={(e) => setKind(e.target.value as "spec" | "concept")}
          className="mt-1 block rounded-lg border border-white/10 bg-black/20 px-2 py-1.5 text-slate-100">
          <option value="concept">A concept: the agent writes the spec, then the plan</option>
          <option value="spec">A spec: the agent plans from it</option>
        </select></label>
      <textarea aria-label={kind === "spec" ? "Your spec" : "Your concept"} value={text} onChange={(e) => setText(e.target.value)} rows={8}
        maxLength={20000} placeholder={kind === "spec" ? "Paste the spec" : "Describe what you want built"}
        className="mt-2 block w-full rounded-lg border border-white/10 bg-black/20 px-3 py-2 text-slate-100 placeholder:text-slate-500" />
      <p className="mt-1 text-xs text-slate-400">The agent reads the repository and proposes epics and beads. It may ask you
        questions; you answer in the project's chat. Nothing is written to beads yet.</p>
    </div>}
    {source === "beads" && <fieldset className="mt-3"><legend className="text-xs font-semibold uppercase tracking-wider text-slate-400">Epics</legend>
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
    </fieldset>}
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
    <label className={`mt-3 flex items-center gap-2 ${source === "plan" ? "" : "text-slate-500"}`}>
      <input type="checkbox" disabled={source !== "plan"} checked={source === "plan" && approval} onChange={(e) => setApproval(e.target.checked)}
        aria-label="Wait for plan approval" />Wait for my approval of the plan
      {source !== "plan" && <span className="text-xs">(for a planned breakdown; existing beads are already your plan)</span>}</label>
    {error && <p role="alert" className="mt-3 rounded-lg bg-red-400/10 px-3 py-2 text-red-200">{error}</p>}
    <div className="mt-4 flex gap-2">
      <button type="submit" disabled={busy || !agent} className="rounded-xl bg-violet-400/25 px-3 py-2 font-medium text-violet-50 hover:bg-violet-400/35 disabled:opacity-50">
        {busy ? "Starting…" : source === "plan" ? "Start planning" : "Start"}</button>
      <button type="button" onClick={onCancel} className="rounded-xl px-3 py-2 text-slate-300 hover:bg-white/5">Cancel</button>
    </div>
  </form>;
}

/** The agent a bead's own agent:<id> label names, not the one it inherits from its epic. */
const ownPin = (b: ProjectBead) => b.labels.find((l) => l.startsWith("agent:") && l.length > 6)?.slice(6) ?? null;
/** A bead the owner can give to an agent: open work no one has claimed, not held and not a team's. */
const pickable = (b: ProjectBead) => b.issue_type !== "epic" && b.status !== "closed" && b.status !== "in_progress"
  && !b.assignee && !b.team && b.state !== "held";

/** The integration -> default-branch pull request: where the epics' merged beads go next. */
function IntegrationPull({ pull }: { pull: { number: number; url: string } }) {
  return <a href={pull.url} target="_blank" rel="noreferrer" data-testid="integration-pull"
    className="ml-2 text-xs font-normal text-violet-200 underline underline-offset-2 hover:text-white">
    Review pull request #{pull.number}</a>;
}

function EpicLane({ epic, beads, agentName, onOpen, onAssign, project, agents, onPinned, onAuthLost, finished = false,
  integrationPull = null }:
  { epic: ProjectEpic; beads: ProjectBead[]; agentName: (id: string | null) => string; finished?: boolean;
    integrationPull?: { number: number; url: string } | null;
    onOpen: (b: ProjectBead) => void; onAssign: (() => void) | null; project: Project | null; agents: Contact[];
    onPinned: (p: Project) => void; onAuthLost: () => void }) {
  const who = epic.team ? `team ${epic.team}` : agentName(epic.agent);
  const [picking, setPicking] = useState<string | null>(null);
  const picked = beads.find((b) => b.id === picking && pickable(b)) ?? null;
  return <section className="mb-7" aria-label={`Epic ${epic.id}`} data-testid="epic-lane">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="text-sm font-semibold text-white"><span className="mr-2 font-mono text-xs text-violet-300">{epic.id}</span>{epic.title}
        {finished ? <span data-testid="epic-finished" className="ml-2 text-xs font-normal text-emerald-200">
            finished{epic.closed_at && ` ${epic.closed_at.slice(0, 10)}`}{epic.close_reason && ` · ${epic.close_reason}`}</span>
          : epic.closed && <span data-testid="epic-closed" className="ml-2 text-xs font-normal text-amber-200">closed epic with open beads left under it</span>}
        {integrationPull && <IntegrationPull pull={integrationPull} />}</h3>
      {onAssign && <button type="button" onClick={onAssign} aria-label={`Assign ${epic.id} to an agent`}
        className="rounded-lg bg-violet-400/15 px-2 py-1 text-xs font-medium text-violet-100 hover:bg-violet-400/25">
        Assign agent</button>}
    </div>
    <p className="mb-3 mt-1 text-xs text-slate-400" data-testid="epic-state">
      {runState(epic.state, epic.usage_wait_until)} · {who} · {epic.counts.done}/{epic.counts.total} done
      {epic.counts.needs_owner > 0 && ` · ${epic.counts.needs_owner} waiting on you`}</p>
    {epic.walk && <p className="-mt-2 mb-3 text-xs text-slate-400" data-testid="epic-walk">
      {[epic.walk.state === "running" ? "Walking its user journeys now"
        : epic.walk.state === "owner" ? "Journey walks handed to you" : null, epic.walk.summary]
        .filter(Boolean).join(" · ")}</p>}
    <BeadGraph beads={beads} onOpen={onOpen} picked={picked?.id ?? null}
      onPick={project ? (b) => setPicking(picking === b.id ? null : b.id) : undefined} canPick={pickable}
      pinnedTo={(b) => { const own = ownPin(b); return own && own !== epic.agent ? agentName(own) : null; }} />
    {project && picked && <BeadAgent key={picked.id} project={project} bead={picked} epicAgent={epic.agent} agents={agents}
      agentName={agentName} onAuthLost={onAuthLost} onClose={() => setPicking(null)}
      onDone={(row) => { setPicking(null); onPinned(row); }} />}
  </section>;
}

/** Give one bead of a running project to an agent; the rest of its epic stays on the epic's agent. */
function BeadAgent({ project, bead, epicAgent, agents, agentName, onDone, onClose, onAuthLost }: {
  project: Project; bead: ProjectBead; epicAgent: string | null; agents: Contact[]; agentName: (id: string | null) => string;
  onDone: (p: Project) => void; onClose: () => void; onAuthLost: () => void;
}) {
  const own = ownPin(bead);
  const failed = bead.state === "failed";  // the fleet gave up on it: a choice here tries it again
  const [agent, setAgent] = useState(own ?? agents.find((c) => c.id !== bead.agent)?.id ?? agents[0]?.id ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const send = (to: string | null) => {
    setBusy(true); setError("");
    api.pinProjectBead(project.id, bead.id, to).then((reply) => onDone(reply.project))
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Not changed."); })
      .finally(() => setBusy(false));
  };
  return <div role="group" aria-label={`Agent for ${bead.id}`} data-testid="bead-agent"
    className="mt-2 rounded-xl border border-violet-300/20 bg-violet-300/5 px-4 py-3 text-sm text-slate-200">
    <p><span className="mr-1.5 font-mono text-xs text-violet-300">{bead.id}</span>{bead.title}</p>
    <p className="mt-0.5 text-xs text-slate-400">Now {own ? `pinned to ${agentName(own)}` : `on the epic's agent, ${agentName(epicAgent)}`}.
      {" "}Only this bead changes; the rest of the epic stays on {agentName(epicAgent)}. A hand-off of the project leaves this choice; a release stops it with the rest.</p>
    {failed && <p data-testid="bead-retry" className="mt-1 text-xs text-amber-200">
      The fleet gave up on this bead. Choosing an agent tries it again there, from a fresh start.</p>}
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <select aria-label={`Agent for ${bead.id}`} value={agent} onChange={(e) => setAgent(e.target.value)}
        className="rounded-lg border border-white/10 bg-black/20 px-2 py-1.5 text-slate-100">
        {agents.map((c) => <option key={c.id} value={c.id}>{agentIdentity(c).name}</option>)}
      </select>
      <button type="button" disabled={busy || !agent || (agent === own && !failed)} onClick={() => send(agent)}
        className="rounded-xl bg-violet-400/25 px-3 py-1.5 font-medium text-violet-50 hover:bg-violet-400/35 disabled:opacity-50">
        {busy ? "Saving…" : failed ? "Try it again on this agent" : "Give it to this agent"}</button>
      {own && <button type="button" disabled={busy} onClick={() => send(null)}
        className="rounded-xl bg-white/8 px-3 py-1.5 text-slate-100 hover:bg-white/12 disabled:opacity-50">Back to {agentName(epicAgent)}</button>}
      <button type="button" onClick={onClose} className="rounded-xl px-3 py-1.5 text-slate-300 hover:bg-white/5">Cancel</button>
    </div>
    {error && <p role="alert" className="mt-2 rounded-lg bg-red-400/10 px-3 py-2 text-xs text-red-200">{error}</p>}
  </div>;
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

/** Beads labelled plan:pending that no planning chat owns, such as review themes: nothing takes them until the owner approves. */
function PendingList({ repo, beads, onDone, onAuthLost }:
  { repo: string; beads: PendingBead[]; onDone: () => void; onAuthLost: () => void }) {
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const act = (action: "approve" | "dismiss", b: PendingBead) => {
    if (action === "dismiss" && !window.confirm(`Dismiss ${b.id}? This closes ${b.id} as "dismissed by owner"; no agent works it.`)) return;
    setBusy(b.id); setError("");
    api.pendingBead(action, repo, b.id).then(onDone)
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "The request failed."); })
      .finally(() => setBusy(""));
  };
  return <section className="mb-6 rounded-2xl border border-white/8 bg-white/3 px-4 py-3" data-testid="pending-approval">
    <h3 className="text-sm font-semibold text-white">Waiting for approval ({beads.length})</h3>
    <p className="mb-2 mt-0.5 text-xs text-slate-400">Labelled plan:pending outside any plan: no agent takes them until you approve.</p>
    {error && <p role="alert" className="mb-2 rounded-lg bg-red-400/10 px-3 py-2 text-xs text-red-200">{error}</p>}
    <ul className="space-y-1.5">{beads.map((b) => <li key={b.id} className="flex items-baseline gap-2 text-sm">
      <span className="font-mono text-xs text-violet-300">{b.id}</span>
      <span className="min-w-0 flex-1 truncate text-slate-200">{b.title}</span>
      <span className="shrink-0 text-xs text-slate-400">{b.labels.filter((l) => l !== "plan:pending").join(", ")}</span>
      <button type="button" disabled={!!busy} onClick={() => act("approve", b)} aria-label={`Approve ${b.id}`}
        className="shrink-0 text-xs font-medium text-emerald-200 hover:underline disabled:opacity-50">Approve</button>
      <button type="button" disabled={!!busy} onClick={() => act("dismiss", b)} aria-label={`Dismiss ${b.id}`}
        className="shrink-0 text-xs text-slate-300 hover:text-red-200 hover:underline disabled:opacity-50">Dismiss</button>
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

const PLANNING_BUSY = ["queued", "starting", "planning"];
/** A project from a spec or concept before it runs: its chat, its beads being written, or its plan awaiting approval. */
const PLAN_STATES = ["planning", "creating", "awaiting-approval"];
/** Its breakdown's beads may exist: a write began (plan_pending) or recorded some. */
const mayHaveBeads = (p: Project) => !!p.plan_pending || Object.keys(p.plan_beads ?? {}).length > 0;
/** Planned from a spec or concept and never approved, or approved but its pins not on yet: a release
 * closes its beads as dropped instead of holding them. */
const unapprovedPlan = (p: Project) => (p.source === "spec" || p.source === "concept") && (!p.approved || !!p.plan_pending);

function planningState(p: Project): string {
  if (p.state === "creating") return "Creating its beads";
  if (p.state === "awaiting-approval") return "Beads created: waiting for your approval";
  const chat = p.planning;
  if (!chat) return "Planning";
  if (chat.state === "planned") return chat.reason.startsWith("the planner has questions") ? "Planning: waiting on you" : "Planning: breakdown ready";
  if (chat.state === "usage-wait") return chat.resume_at ? `Planning: waiting for usage reset until ${clockTime(when(chat.resume_at))}` : "Planning: waiting for usage reset";
  if (PLANNING_BUSY.includes(chat.state)) return "Planning: the agent is working";
  return `Planning: ${chat.state}${chat.reason ? ` (${chat.reason})` : ""}`;
}

/** A breakdown's child beads as graph boxes: each epic's lane, its arrows the depends_on inside it. */
function previewBeads(breakdown: Breakdown, epic: string): ProjectBead[] {
  const lane = breakdown.epics.find((e) => e.key === epic);
  return (lane?.children ?? []).map((c) => ({
    id: c.key, title: c.title, status: "open", issue_type: "task", priority: c.priority, assignee: null, labels: [],
    parent: epic, epic, depends_on: c.depends_on, agent: null, team: null, state: "planned", assumed: false,
    usage_wait_until: null, usage_wait_provider: null, released_branch: null, ticket: null,
  }));
}

/** A planning project: its chat with the agent, and the breakdown it proposes, drawn as the beads it would become. */
function PlanningView({ project, agentName, onSent, onAuthLost }:
  { project: Project; agentName: (id: string | null) => string; onSent: (p: Project) => void; onAuthLost: () => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const chat = project.planning;
  const send = (event: FormEvent) => {
    event.preventDefault();
    if (!text.trim()) return;
    setBusy(true); setError("");
    api.sendProjectMessage(project.id, text).then((reply) => { setText(""); onSent(reply.project); })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Not sent."); })
      .finally(() => setBusy(false));
  };
  const act = (call: () => Promise<{ project: Project }>, after?: () => void) => {
    setBusy(true); setError("");
    call().then((reply) => { after?.(); onSent(reply.project); })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "The request failed."); })
      .finally(() => setBusy(false));
  };
  const breakdown = project.breakdown;
  const planning = project.state === "planning";
  const idle = !chat || !PLANNING_BUSY.includes(chat.state) && chat.state !== "usage-wait";
  const count = breakdown ? breakdown.epics.reduce((n, e) => n + 1 + e.children.length, 0) : 0;
  return <section className="mb-7 grid gap-5 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]" data-testid="planning" aria-label="Planning">
    <div className="rounded-2xl border border-white/8 bg-white/3 px-4 py-3 text-sm">
      <h3 className="text-sm font-semibold text-white">Planning with {agentName(project.agent)}</h3>
      <details className="mt-1 text-xs text-slate-400"><summary className="cursor-pointer">Your {project.source}</summary>
        <p className="mt-1 whitespace-pre-wrap text-slate-300">{project.brief}</p></details>
      {project.spec && <details className="mt-1 text-xs text-slate-400" data-testid="planning-spec"><summary className="cursor-pointer">The spec it wrote</summary>
        <pre className="mt-1 whitespace-pre-wrap font-sans text-slate-300">{project.spec}</pre></details>}
      <ol className="mt-3 space-y-2" data-testid="planning-messages">
        {(chat?.messages ?? []).map((m, i) => m.role === "owner"
          ? <li key={i} data-role="owner" className="ml-6 rounded-xl bg-violet-400/12 px-3 py-2 text-slate-100 whitespace-pre-wrap">{m.text}</li>
          : <li key={i} data-role="planner" className="mr-6 rounded-xl bg-black/20 px-3 py-2 text-slate-200">
            {m.summary && <p>{m.summary}</p>}
            {m.questions.length > 0 && <ul className="mt-1 list-disc pl-5" data-testid="planning-questions">{m.questions.map((q, j) => <li key={j}>{q}</li>)}</ul>}
            {m.note && <p className="mt-1 text-xs text-amber-200">{m.note}</p>}
          </li>)}
      </ol>
      <p role="status" data-testid="planning-state" className="mt-3 text-xs text-slate-400">{planningState(project)}</p>
      {project.state === "awaiting-approval" && <div className="mt-3 rounded-lg bg-violet-300/10 px-3 py-2 text-xs text-slate-200" data-testid="plan-approval">
        <p>{count} beads are written, labelled plan:pending: no agent takes them until you approve. Approving pins the epics to {agentName(project.agent)} and lets the fleet start.</p>
        <p className="mt-1 text-slate-400">To revise, write what to change below and choose Revise: the plan goes back to the chat, and creating it again updates the beads.</p>
        <div className="mt-2 flex gap-2">
          <button type="button" disabled={busy} onClick={() => act(() => api.approveProject(project.id))}
            className="rounded-xl bg-emerald-400/20 px-3 py-1.5 text-sm font-medium text-emerald-50 hover:bg-emerald-400/30 disabled:opacity-50">Approve the plan</button>
          <button type="button" disabled={busy} onClick={() => act(() => api.reviseProject(project.id, text), () => setText(""))}
            className="rounded-xl bg-white/8 px-3 py-1.5 text-sm font-medium text-slate-100 hover:bg-white/12 disabled:opacity-50">Revise</button>
        </div>
      </div>}
      {(project.plan_kept ?? []).length > 0 && <div className="mt-3 rounded-lg bg-amber-300/10 px-3 py-2 text-xs text-amber-100" data-testid="plan-kept">
        Dropped from the plan but left open, since the fleet already touched them:
        <ul className="mt-1 list-disc pl-5">{project.plan_kept!.map((k) => <li key={k.id}><span className="font-mono">{k.id}</span> ({k.key}): {k.why}</li>)}</ul>
      </div>}
      {planning && breakdown && breakdown.epics.length > 0 && <button type="button" disabled={busy || !idle}
        onClick={() => {
          if (!window.confirm(`Write this plan as ${count} beads in ${project.database}?`
            + (project.needs_approval ? " They wait for your approval before any agent takes them." : ` ${agentName(project.agent)} starts on them at once.`))) return;
          act(() => api.createProjectBeads(project.id));
        }}
        title={idle ? undefined : "Wait for the planner's reply"}
        className="mt-3 rounded-xl bg-emerald-400/20 px-3 py-1.5 text-sm font-medium text-emerald-50 hover:bg-emerald-400/30 disabled:opacity-50">
        {Object.keys(project.plan_beads ?? {}).length > 0 ? "Update the beads" : "Create beads"}</button>}
      <form onSubmit={send} className="mt-2">
        <textarea aria-label="Reply to the planner" value={text} onChange={(e) => setText(e.target.value)} rows={3} maxLength={8000}
          disabled={project.state === "creating"}
          placeholder="Answer its questions or ask for changes"
          className="block w-full rounded-lg border border-white/10 bg-black/20 px-3 py-2 text-slate-100 placeholder:text-slate-500" />
        {error && <p role="alert" className="mt-2 text-xs text-red-200">{error}</p>}
        {project.state === "planning" && <button type="submit" disabled={busy || !text.trim()}
          className="mt-2 rounded-xl bg-violet-400/25 px-3 py-1.5 text-sm font-medium text-violet-50 hover:bg-violet-400/35 disabled:opacity-50">
          {busy ? "Sending…" : "Send"}</button>}
      </form>
    </div>
    <div className="min-w-0" data-testid="breakdown">
      {!breakdown || breakdown.epics.length === 0
        ? <p className="text-sm text-slate-400">No breakdown yet. The plan shows here once the agent proposes one.</p>
        : breakdown.epics.map((epic) => <section key={epic.key} className="mb-6" aria-label={`Planned epic ${epic.key}`} data-testid="breakdown-epic">
          <h3 className="text-sm font-semibold text-white"><span className="mr-2 font-mono text-xs text-violet-300">{epic.key}</span>{epic.title}</h3>
          <p className="mb-3 mt-1 text-xs text-slate-400">{epic.description}</p>
          <BeadGraph beads={previewBeads(breakdown, epic.key)} />
        </section>)}
    </div>
  </section>;
}
