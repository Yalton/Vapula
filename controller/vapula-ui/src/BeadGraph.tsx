import { useId } from "react";
import { layoutPieces } from "./graph";
import type { ProjectBead, ProjectBeadState } from "./api";
import { clockTime, fullTime, when } from "./time";

const W = 216, H = 72, GX = 48, GY = 14;

/** A bead box's colour, borrowed from the team graph so both read the same way. */
const STATE_CLASS: Record<ProjectBeadState, string> = {
  epic: "piece-lead", done: "piece-merged", "in-progress": "piece-building", "between-runs": "piece-awaiting-ci", "usage-wait": "piece-awaiting-ci",
  "needs-owner": "piece-stuck", failed: "piece-stuck", blocked: "piece-cancelled", deferred: "piece-cancelled", ready: "",
  held: "piece-cancelled", planned: "",
};

export const BEAD_STATE_LABEL: Record<ProjectBeadState, string> = {
  epic: "epic", done: "done", "in-progress": "agent working", "between-runs": "between runs: waiting for the fleet", "usage-wait": "waiting for usage reset",
  "needs-owner": "waiting on you", failed: "failed, waiting on you", blocked: "blocked", deferred: "deferred", ready: "ready",
  held: "handed back to you", planned: "planned",
};

const PULL_STATE: Record<string, string> = { open: "open", ci: "CI running", merged: "merged", closed: "closed" };

/** "#7 merged 3:05 PM", "#7 CI running", or "#7" when the state is not known. */
export function pullLabel(pull: NonNullable<ProjectBead["pull"]>): string {
  const state = pull.state ? PULL_STATE[pull.state] : "";
  const at = pull.state === "merged" && pull.merged_at ? ` ${clockTime(when(pull.merged_at))}` : "";
  return `#${pull.number}${state ? ` ${state}` : ""}${at}`;
}

/** The fleet scanner's phase of a claimed bead, in the owner's words (agent-fleet-scan.py PHASE_*). */
const PHASE_LABEL: Record<string, string> = {
  preparing: "starting an agent", running: "agent working", "interrupted-launch": "launch interrupted, retrying",
  verifying: "waiting for the fleet to verify", "retry-pending": "waiting to try again",
  "publication-review:pending": "waiting for review", "publication-review:review-preparing": "starting review",
  "publication-review:review-running": "in review", "publication-review:verdict": "reviewed, waiting for the fleet",
  "publication-review:repair-pending": "review asked for changes", "publication-review:repair-preparing": "starting repair",
  "publication-review:repair-running": "repairing after review", "publication-review:approved": "approved, waiting to publish",
  "publication-review": "in review", "awaiting-ci": "pull request open, waiting for checks",
  "ci-preparing": "fixing failed checks", "ci-running": "fixing failed checks", "ci-resume": "fixing failed checks",
  "ci-failed": "checks failed", "owner-review": "pull request waiting for your review",
  "awaiting-live-proof": "waiting for a live check", queued: "queued", held: "handed back to you",
  merged: "merged",
};

export function phaseLabel(phase: string | null | undefined): string | null {
  if (!phase) return null;
  return PHASE_LABEL[phase] ?? (phase.startsWith("publication-review:") ? "in review" : phase.replace(/[-:]/g, " "));
}

/** What a box says under its title: the state, with the reset time while it waits for usage, and the
 * fleet's phase while it is claimed. Only a live worker reads as working. */
export function beadStatus(b: ProjectBead): string {
  if (b.state === "usage-wait" && b.usage_wait_until) return `usage reset ${clockTime(when(b.usage_wait_until))}`;
  const label = phaseLabel(b.phase);
  const phase = label && b.wait ? `${label}: ${b.wait}` : label;
  if (b.state === "between-runs") return phase && phase !== "agent working" ? phase : "waiting for the fleet's next pass";
  if (b.state === "in-progress" && phase && phase !== "queued") return phase;
  if (b.state === "blocked" && b.blocked_by?.length) {
    const on = b.blocked_by.join(", ");
    return b.blocked_via ? `blocked: ${b.blocked_via} waits on ${on}` : `blocked by ${on}`;
  }
  return BEAD_STATE_LABEL[b.state];
}

/** One epic's beads left to right by blocking dependency; a box with a scanner run opens it. With *onPick*, a
 * box *canPick* allows is clicked to choose that bead's agent; *pinnedTo* names the agent of a bead's own pin. */
export function BeadGraph({ beads, onOpen, onPick, canPick, picked, pinnedTo }: {
  beads: ProjectBead[]; onOpen?: (b: ProjectBead) => void; onPick?: (b: ProjectBead) => void;
  canPick?: (b: ProjectBead) => boolean; picked?: string | null; pinnedTo?: (b: ProjectBead) => string | null;
}) {
  const arrow = `bead-arrow-${useId().replace(/[^A-Za-z0-9_-]/g, "")}`;
  if (beads.length === 0) return <p className="px-1 py-3 text-sm text-slate-400">No beads under this epic yet.</p>;
  const layout = layoutPieces(beads);
  const at = new Map(layout.nodes.map((n) => [n.id, { x: n.column * (W + GX), y: n.row * (H + GY) }]));
  const byId = new Map(beads.map((b) => [b.id, b]));
  const width = layout.columns * (W + GX) - GX, height = layout.rows * (H + GY) - GY;
  return <div className="overflow-x-auto pb-2">
    <div className="relative" style={{ width, height }} data-testid="bead-graph">
      <svg width={width} height={height} className="absolute inset-0" aria-hidden="true">
        <defs><marker id={arrow} viewBox="0 0 8 8" refX="8" refY="4" markerWidth="8" markerHeight="8" orient="auto">
          <path d="M0,0 L8,4 L0,8 z" className="piece-arrow" /></marker></defs>
        {layout.edges.map((e) => {
          const a = at.get(e.from)!, b = at.get(e.to)!;
          const [x1, y1, x2, y2] = [a.x + W, a.y + H / 2, b.x, b.y + H / 2];
          const bend = Math.max(16, (x2 - x1) / 2);
          return <path key={`${e.from}>${e.to}`} data-testid="bead-edge" data-from={e.from} data-to={e.to}
            className="piece-edge" markerEnd={`url(#${arrow})`}
            d={`M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`} />;
        })}
      </svg>
      {layout.nodes.map((n) => {
        const b = byId.get(n.id)!, p = at.get(n.id)!;
        const open = onOpen && b.ticket?.contact ? () => onOpen(b) : undefined;
        const wait = b.state === "usage-wait" && b.usage_wait_until ? fullTime(when(b.usage_wait_until)) : "";
        const pick = onPick && canPick?.(b) ? () => onPick(b) : undefined;
        const pin = pinnedTo?.(b);
        return <div key={b.id} data-testid="bead-node" data-bead-id={b.id} data-state={b.state}
          onClick={pick} data-picked={picked === b.id ? "" : undefined}
          className={`piece-box absolute rounded-lg border-[1.5px] px-2.5 py-1.5 ${STATE_CLASS[b.state]} ${pick ? "cursor-pointer" : ""} ${picked === b.id ? "ring-2 ring-violet-300" : ""}`}
          style={{ left: p.x, top: p.y, width: W, height: H }} title={wait ? `${b.title}\nResumes ${wait}` : b.title}>
          <div className="piece-title line-clamp-2 text-[13px] font-medium leading-[17px]">
            <span className="piece-id mr-1.5 rounded px-1 py-px align-[1px] font-mono text-[10px] font-semibold">{b.id}</span>{b.title}</div>
          <div className="piece-meta mt-0.5 flex items-center justify-between gap-2 text-[11px] leading-4">
            <span className="truncate">{beadStatus(b)}{b.assumed ? " · assumed" : ""}{pin ? ` · ${pin}` : ""}</span>
            <span className="flex shrink-0 gap-2">
              {pick && <button type="button" onClick={(e) => { e.stopPropagation(); pick(); }} aria-label={`Choose the agent for ${b.id}`}
                className="underline-offset-2 hover:underline">Agent</button>}
              {b.pull && <a href={b.pull.url} target="_blank" rel="noreferrer" data-testid="bead-pull"
                data-pull-state={b.pull.state ?? undefined} onClick={(e) => e.stopPropagation()}
                title={b.pull.merged_at ? `Merged ${fullTime(when(b.pull.merged_at))}` : `Pull request #${b.pull.number}`}
                className="underline underline-offset-2 hover:text-white">{pullLabel(b.pull)}</a>}
              {open && <button type="button" onClick={(e) => { e.stopPropagation(); open(); }} className="underline-offset-2 hover:underline">Open run</button>}
            </span>
          </div>
        </div>;
      })}
    </div>
  </div>;
}
