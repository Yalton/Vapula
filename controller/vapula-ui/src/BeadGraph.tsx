import { useId } from "react";
import { layoutPieces } from "./graph";
import type { ProjectBead, ProjectBeadState } from "./api";
import { clockTime, fullTime, when } from "./time";

const W = 216, H = 72, GX = 48, GY = 14;

/** A bead box's colour, borrowed from the team graph so both read the same way. */
const STATE_CLASS: Record<ProjectBeadState, string> = {
  epic: "piece-lead", done: "piece-merged", "in-progress": "piece-building", "usage-wait": "piece-awaiting-ci",
  "needs-owner": "piece-stuck", failed: "piece-stuck", blocked: "piece-cancelled", deferred: "piece-cancelled", ready: "",
  held: "piece-cancelled", planned: "",
};

export const BEAD_STATE_LABEL: Record<ProjectBeadState, string> = {
  epic: "epic", done: "done", "in-progress": "in progress", "usage-wait": "waiting for usage reset",
  "needs-owner": "waiting on you", failed: "failed, waiting on you", blocked: "blocked", deferred: "deferred", ready: "ready",
  held: "handed back to you", planned: "planned",
};

/** What a box says under its title: the state, with the reset time while it waits for usage. */
export function beadStatus(b: ProjectBead): string {
  if (b.state === "usage-wait" && b.usage_wait_until) return `usage reset ${clockTime(when(b.usage_wait_until))}`;
  return BEAD_STATE_LABEL[b.state];
}

/** One epic's beads left to right by blocking dependency; a box with a scanner run opens it. */
export function BeadGraph({ beads, onOpen }: { beads: ProjectBead[]; onOpen?: (b: ProjectBead) => void }) {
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
        return <div key={b.id} data-testid="bead-node" data-bead-id={b.id} data-state={b.state}
          className={`piece-box absolute rounded-lg border-[1.5px] px-2.5 py-1.5 ${STATE_CLASS[b.state]}`}
          style={{ left: p.x, top: p.y, width: W, height: H }} title={wait ? `${b.title}\nResumes ${wait}` : b.title}>
          <div className="piece-title line-clamp-2 text-[13px] font-medium leading-[17px]">
            <span className="piece-id mr-1.5 rounded px-1 py-px align-[1px] font-mono text-[10px] font-semibold">{b.id}</span>{b.title}</div>
          <div className="piece-meta mt-0.5 flex items-center justify-between gap-2 text-[11px] leading-4">
            <span className="truncate">{beadStatus(b)}{b.assumed ? " · assumed" : ""}</span>
            {open && <button type="button" onClick={open} className="shrink-0 underline-offset-2 hover:underline">Open run</button>}
          </div>
        </div>;
      })}
    </div>
  </div>;
}
