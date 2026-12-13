// Parts of the job page about who ran a job: a ticket's runs and a team job's chips.
import { ExternalLink } from "lucide-react";
import { Thread, ThreadRun } from "./api";
import { clockTime, when } from "./time";

/** How a run ended, in words and colour; "queued" means it was run again after it. */
const RUN_OUTCOME: Record<string, [string, string]> = {
  running: ["running", "text-violet-100 bg-violet-400/25 border-violet-300/40"],
  done: ["finished", "text-emerald-100 bg-emerald-400/25 border-emerald-300/40"],
  merged: ["merged", "text-emerald-100 bg-emerald-400/25 border-emerald-300/40"],
  failed: ["failed", "text-rose-100 bg-rose-500/25 border-rose-300/40"],
  needs_owner: ["needs you", "text-amber-100 bg-amber-400/25 border-amber-300/40"],
  queued: ["failed, ran again", "text-rose-100 bg-rose-500/25 border-rose-300/40"],
  held: ["held", "text-slate-100 bg-white/10 border-white/20"], stopped: ["stopped", "text-slate-100 bg-white/10 border-white/20"],
};
const outcome = (status: string): [string, string] => RUN_OUTCOME[status] ?? [status.replace(/_/g, " "), "text-slate-100 bg-white/10 border-white/20"];

/** The runs in one line: how the last ended, and how many failed before it. */
function runsSummary(runs: ThreadRun[], name: (agent: string) => string): string {
  const last = runs[runs.length - 1];
  const failed = runs.slice(0, -1).filter((r) => r.status === "failed" || r.status === "queued").length;
  const end = `${outcome(last.status)[0]} by ${name(last.agent)}`;
  return failed ? `${end} after ${failed} failed ${failed === 1 ? "run" : "runs"}` : end;
}

/** A ticket run more than once: each run's agent, how it ended, its model and why, oldest first (vap-ukce). */
export function TicketRuns({ runs, name }: { runs: ThreadRun[]; name: (agent: string) => string }) {
  return <details data-testid="ticket-runs" className="rounded-2xl border border-white/10 bg-(--surface-card) px-4 py-3 text-xs text-slate-400">
    <summary className="cursor-pointer select-none text-sm font-semibold text-white hover:text-violet-100">
      {runs.length} runs<span className="font-normal text-slate-400"> · {runsSummary(runs, name)}</span></summary>
    <ol aria-label="Runs" className="mt-3 space-y-3 border-l border-white/10 pl-2.5">
      {runs.map((r, i) => { const [word, tone] = outcome(r.status); return <li key={i}>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="text-sm font-medium text-slate-100">Run {i + 1} · {name(r.agent)}</span>
          <span className={`rounded-full border px-2 py-0.5 text-xs font-semibold ${tone}`}>{word}</span>
          {!Number.isNaN(when(r.started_at)) && <time dateTime={r.started_at} className="text-xs text-slate-400">started {clockTime(when(r.started_at))}</time>}
        </div>
        {r.model && <div className="mt-0.5 text-[13px] text-slate-200"><span className="text-slate-500">Model </span>{r.model}</div>}
        {r.detail && <div className="mt-0.5 break-words text-[13px] text-slate-200"><span className="text-slate-500">Why </span>{r.detail}</div>}
      </li>; })}
    </ol>
  </details>;
}

/** Who is on a team job, how many pieces run at once, its repositories and the pieces' pull requests. */
export function TeamChips({ thread, team, name }: { thread: Thread; team: NonNullable<Thread["team"]>; name: (id: string) => string }) {
  const chip = "rounded-md bg-white/8 px-1.5 py-0.5";
  const prs = (thread.pieces ?? []).filter((p) => p.pr_url);
  const attempts = thread.team_attempts ?? [];
  const leadRun = attempts.find((a) => a.role === "lead");
  const finalRun = attempts.find((a) => a.role === "final-review");
  const sharedModel = attempts.find((a) => a.role === "piece-review" &&
    attempts.some((b) => b.role === "builder" && b.piece_id === a.piece_id && b.model === a.model))?.model;
  const finalSharedModel = finalRun && attempts.some((a) => a.role === "builder" && a.model === finalRun.model)
    ? finalRun.model : null;
  return <div data-testid="team-chips" className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-300">
    <span className={chip}>Lead {name(team.lead)}{leadRun && ` · ${leadRun.provider}/${leadRun.model}`}</span>
    <span className={chip} title={team.builders.map(name).join(", ")}>Builders {team.builders.length}</span>
    <span className={chip} title="Piece reviewer / final reviewer">Reviewers {name(team.piece_reviewer)}/{name(team.final_reviewer)}</span>
    {finalRun && <span className={chip}>Final review · {finalRun.provider}/{finalRun.model}</span>}
    {sharedModel && <span className="rounded-md bg-amber-400/15 px-1.5 py-0.5 text-amber-200">Piece review used builder model {sharedModel}</span>}
    {finalSharedModel && <span className="rounded-md bg-amber-400/15 px-1.5 py-0.5 text-amber-200">Final review used builder model {finalSharedModel}</span>}
    <span className={chip}>{team.max_parallel} at a time</span>
    {(thread.repos ?? []).map((repo) => <span key={repo} className={`${chip} font-mono text-slate-400`}>{repo}</span>)}
    {prs.map((p) => <a key={p.id} href={p.pr_url} target="_blank" rel="noreferrer"
      className="inline-flex items-center gap-1 text-violet-200 hover:text-white">{p.title} · PR #{p.pr_number}<ExternalLink size={11} aria-hidden="true" /></a>)}
  </div>;
}
