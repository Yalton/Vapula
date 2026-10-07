import { KeyboardEvent, useEffect, useId, useState } from "react";
import { ExternalLink } from "lucide-react";
import { flowEnds, layoutPieces } from "./graph";
import type { Contact, Piece, Review, Team } from "./api";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";
import { stateLabel } from "./TeamJobs";
import { shortDuration, when } from "./time";

/** Piece box, lead and final review widths, the box height, and the gaps between columns and rows. */
const W = 184, END_W = 148, H = 60, GX = 36, GY = 8;
/** The strip's visible height inside its padding (max-h-56 less py-2): the lead and final review stay in it. */
const VIEW_H = 208;
/** How often "reviewing · 4m" moves on between thread updates. */
const TICK_MS = 30_000;

type Agent = (id: string) => Contact | string;
export type FinalState = "waiting" | "running" | "approved" | "gaps";

/** The final review's state: running while the job is in it, else what the last one said. */
export function finalState(jobState: string, reviews: Review[]): FinalState {
  if (jobState === "final-review") return "running";
  const last = reviews.filter((r) => r.kind === "final").at(-1);
  return last?.verdict === "approve" ? "approved" : last?.verdict === "gaps" ? "gaps" : "waiting";
}

/** Who is working on a piece now: its builder while building, its reviewer while reviewing, else no one. */
function worker(p: Piece, team: Team, reviews: Review[]): string {
  if (p.state === "building") return p.builder;
  // The reviewer recorded on the piece's review outlives a later team change (as eventActor in timeline.ts).
  if (p.state === "reviewing") return reviews.filter((r) => r.kind === "piece" && r.piece_id === p.id).at(-1)?.agent || team.piece_reviewer;
  return "";
}

const FINAL_CLASS: Record<FinalState, string> = { waiting: "", running: "piece-reviewing", approved: "piece-merged", gaps: "piece-awaiting-ci" };

/** The job left to right: the lead, its pieces by dependency, the final review. Choosing a piece filters
 * the timeline to it; choosing the lead shows the whole job again. */
export function PieceGraph({ pieces, reviews, team, jobState, agent, selected, onSelect }:
  { pieces: Piece[]; reviews: Review[]; team: Team; jobState: string; agent: Agent;
    selected: string | null; onSelect(id: string | null): void }) {
  // One marker per graph: two graphs on a page must not share (and lose) an id.
  const arrow = `piece-arrow-${useId().replace(/[^A-Za-z0-9_-]/g, "")}`;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    setNow(Date.now());  // fresh on every refresh of the pieces
    const t = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(t);
  }, [pieces]);

  const layout = layoutPieces(pieces);
  const ends = flowEnds(pieces);
  const at = new Map(layout.nodes.map((n) => [n.id, n]));
  const rows = Math.max(1, layout.rows);
  const height = rows * (H + GY) - GY;
  const pieceX = (c: number) => END_W + GX + c * (W + GX), rowY = (r: number) => r * (H + GY);
  const finalX = pieceX(layout.columns), endY = Math.min(height, VIEW_H) / 2 - H / 2;
  const width = finalX + END_W;
  const name = (id: string) => agentIdentity(agent(id)).name;

  // Every edge leaves a node's right middle and enters the next one's left middle.
  type End = { x: number; y: number };
  const lead: End = { x: END_W, y: endY + H / 2 }, final: End = { x: finalX, y: endY + H / 2 };
  const out = (id: string): End => { const n = at.get(id)!; return { x: pieceX(n.column) + W, y: rowY(n.row) + H / 2 }; };
  const into = (id: string): End => { const n = at.get(id)!; return { x: pieceX(n.column), y: rowY(n.row) + H / 2 }; };
  const edges: [string, End, End][] = pieces.length === 0 ? [["lead-final", lead, final]] : [
    ...ends.roots.map((id): [string, End, End] => [`lead-${id}`, lead, into(id)]),
    ...layout.edges.map((e): [string, End, End] => [`${e.from}-${e.to}`, out(e.from), into(e.to)]),
    ...ends.leaves.map((id): [string, End, End] => [`${id}-final`, out(id), final]),
  ];

  const press = (e: KeyboardEvent, then: () => void) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();  // Space would scroll the page
    then();
  };
  const fin = finalState(jobState, reviews);
  const finalReviewer = fin === "approved" || fin === "gaps"
    ? reviews.filter((r) => r.kind === "final").at(-1)?.agent || team.final_reviewer : team.final_reviewer;
  const box = "piece-box absolute rounded-lg border-[1.5px]";

  return (
    <div className="max-h-56 shrink-0 overflow-auto border-b border-white/8 px-4 py-2" role="group" aria-label="Pieces">
      <div className="relative" style={{ width, height }}>
        <svg width={width} height={height} className="absolute inset-0" aria-hidden="true">
          <defs><marker id={arrow} viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto">
            <path d="M0,0 L8,4 L0,8 z" className="fill-slate-500" /></marker></defs>
          {edges.map(([key, a, b]) => {
            const bend = Math.max(GX / 2, (b.x - a.x) / 2);
            return <path key={key} data-testid="piece-edge" className="fill-none stroke-slate-500" strokeWidth={1.5}
                         d={`M${a.x},${a.y} C${a.x + bend},${a.y} ${b.x - bend},${b.y} ${b.x},${b.y}`}
                         markerEnd={`url(#${arrow})`} />;
          })}
        </svg>

        <div role="button" tabIndex={0} aria-pressed={selected === null} aria-label={`Lead, ${name(team.lead)}`}
             title="The whole job" onClick={() => onSelect(null)} onKeyDown={(e) => press(e, () => onSelect(null))}
             className={`${box} piece-lead flex cursor-pointer items-center gap-2 px-2.5 ${selected === null ? "piece-on" : ""}`}
             style={{ left: 0, top: endY, width: END_W, height: H }}>
          <AgentAvatar contact={agent(team.lead)} size={30} />
          <div className="min-w-0">
            <div className="piece-meta text-[10px] font-semibold uppercase tracking-wider">Lead</div>
            <div className="piece-title truncate text-sm font-medium">{name(team.lead)}</div>
          </div>
        </div>

        {pieces.map((p) => {
          const n = at.get(p.id)!;
          const on = selected === p.id;
          const who = worker(p, team, reviews);
          const since = shortDuration(now - when(p.state_changed_at));
          return (
            <div key={p.id} className={`${box} piece-${p.state} ${on ? "piece-on" : ""}`}
                 style={{ left: pieceX(n.column), top: rowY(n.row), width: W, height: H }}>
              <div role="button" tabIndex={0} aria-pressed={on} aria-label={`${p.title}, ${p.state}`}
                   title={p.note || p.description} className="absolute inset-0 cursor-pointer rounded-lg px-2.5 py-1.5"
                   onClick={() => onSelect(on ? null : p.id)} onKeyDown={(e) => press(e, () => onSelect(on ? null : p.id))}>
                <div className="piece-title truncate text-[13px] font-medium leading-5">{p.title}</div>
                <div className="piece-meta truncate text-[11px] leading-4" data-testid="piece-status">
                  {stateLabel(p.state)}{since ? ` · ${since}` : ""}</div>
                <div className="piece-meta truncate pr-12 text-[11px] leading-4">{who ? name(who) : " "}</div>
              </div>
              {p.pr_number != null && p.pr_url && <a href={p.pr_url} target="_blank" rel="noreferrer"
                className="piece-pr absolute bottom-1 right-2 inline-flex items-center gap-0.5 text-[11px]">
                PR #{p.pr_number}<ExternalLink size={10} aria-hidden="true" /></a>}
            </div>
          );
        })}

        <div data-testid="final-review-node" className={`${box} ${FINAL_CLASS[fin]} px-2.5 py-1.5`}
             style={{ left: finalX, top: endY, width: END_W, height: H }}>
          <div className="piece-meta text-[10px] font-semibold uppercase tracking-wider">Final review</div>
          <div className="piece-title truncate text-[13px] font-medium leading-5">{name(finalReviewer)}</div>
          <div className="piece-meta text-[11px] leading-4">{fin}</div>
        </div>
      </div>
    </div>
  );
}
