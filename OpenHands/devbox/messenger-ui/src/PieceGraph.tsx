import { KeyboardEvent, useEffect, useId, useState } from "react";
import { Ellipsis, ExternalLink } from "lucide-react";
import { flowEnds, layoutPieces } from "./graph";
import type { Contact, Piece, Review, Team } from "./api";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";
import { stateLabel } from "./TeamJobs";
import { pieceBuilder, pieceOpen, pieceReviewer, REVIEWER_NOT_STARTED } from "./timeline";
import { shortDuration, when } from "./time";

/** Roomy cards and lanes for the graph's dedicated view. */
const W = 260, END_W = 176, H = 128, END_H = 72, GX = 64, GY = 28;
/** How often "reviewing · 4m" moves on between thread updates. */
const TICK_MS = 30_000;
/** Corner radius of an arrow that turns to go around boxes. */
const BEND = 8;
/** The lead's and the final review's node ids in the graph: piece ids never start with "@". */
const LEAD = "@lead", FINAL = "@final";

type Agent = (id: string) => Contact | string;
export type FinalState = "waiting" | "running" | "approved" | "gaps";

/** The final review's state: running while the job is in it, else what the last one said. */
export function finalState(jobState: string, reviews: Review[]): FinalState {
  if (jobState === "final-review") return "running";
  const last = reviews.filter((r) => r.kind === "final").at(-1);
  return last?.verdict === "approve" ? "approved" : last?.verdict === "gaps" ? "gaps" : "waiting";
}

/** Who a piece's box names: its reviewer while in review, else its builder. */
function onPiece(p: Piece): { agent: string; role: "builder" | "reviewer" } {
  if (p.state === "reviewing") return { role: "reviewer", agent: pieceReviewer(p) };
  return { role: "builder", agent: pieceBuilder(p) };
}

type Point = [number, number];
/** A path through the points with rounded corners; repeated and in-line points are dropped. */
function rounded(raw: Point[]): string {
  const pts = raw.filter((p, i) => i === 0 || p[0] !== raw[i - 1][0] || p[1] !== raw[i - 1][1])
    .filter((p, i, all) => i === 0 || i === all.length - 1
      || !((all[i - 1][0] === p[0] && p[0] === all[i + 1][0]) || (all[i - 1][1] === p[1] && p[1] === all[i + 1][1])));
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length - 1; i++) {
    const [a, b, c] = [pts[i - 1], pts[i], pts[i + 1]];
    const toward = (q: Point, r: number): Point => {
      const len = Math.hypot(q[0] - b[0], q[1] - b[1]);
      return [b[0] + (q[0] - b[0]) * r / len, b[1] + (q[1] - b[1]) * r / len];
    };
    const r = Math.min(BEND, Math.hypot(a[0] - b[0], a[1] - b[1]) / 2, Math.hypot(c[0] - b[0], c[1] - b[1]) / 2);
    const [s, e] = [toward(a, r), toward(c, r)];
    d += ` L${s[0]},${s[1]} Q${b[0]},${b[1]} ${e[0]},${e[1]}`;
  }
  const last = pts[pts.length - 1];
  return `${d} L${last[0]},${last[1]}`;
}

const FINAL_CLASS: Record<FinalState, string> = { waiting: "", running: "piece-reviewing", approved: "piece-merged", gaps: "piece-awaiting-ci" };

/** The job left to right: the lead, its pieces by dependency, the final review. Choosing a piece filters
 * the timeline to it; choosing the lead shows the whole job again. Hovering or choosing a piece lights the
 * arrows into and out of it and dims what it does not touch. With *onMessage* (an open job), each
 * unfinished piece's menu offers "Message builder". */
export function PieceGraph({ pieces, reviews, team, jobState, agent, selected, onSelect, onMessage }:
  { pieces: Piece[]; reviews: Review[]; team: Team; jobState: string; agent: Agent;
    selected: string | null; onSelect(id: string | null): void; onMessage?: (pieceId: string) => void }) {
  // The piece whose menu is open.
  const [menu, setMenu] = useState<string | null>(null);
  useEffect(() => {
    if (menu === null) return;
    const close = (e: MouseEvent) => { if (!(e.target instanceof Element && e.target.closest("[data-piece-menu]"))) setMenu(null); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [menu]);
  // One marker pair per graph: two graphs on a page must not share (and lose) an id.
  const arrow = `piece-arrow-${useId().replace(/[^A-Za-z0-9_-]/g, "")}`;
  const [now, setNow] = useState(Date.now);
  // The pointer's piece and the keyboard's are kept apart: the pointer leaving must not drop the focus's light.
  const [hover, setHover] = useState<string | null>(null);
  const [focus, setFocus] = useState<string | null>(null);
  const uid = useId();
  useEffect(() => {
    setNow(Date.now());  // fresh on every refresh of the pieces
    const t = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(t);
  }, [pieces]);

  const layout = layoutPieces(pieces);
  const ends = flowEnds(pieces);
  const at = new Map(layout.nodes.map((n) => [n.id, n]));
  const byId = new Map(pieces.map((p) => [p.id, p]));
  const pairs: { from: string; to: string }[] = pieces.length === 0 ? [{ from: LEAD, to: FINAL }] : [
    ...ends.roots.map((id) => ({ from: LEAD, to: id })),
    ...layout.edges,
    ...ends.leaves.map((id) => ({ from: id, to: FINAL })),
  ];
  // A valid plan can have every piece depend on all earlier pieces. Give each route room for its
  // 1.5px stroke even if every arrow uses the same gap; ordinary sparse jobs keep their compact gaps.
  const crowded = pairs.length > 20 ? Math.ceil(pairs.length * 2.5) : 0;
  const gx = Math.max(GX, crowded), gy = Math.max(GY, crowded);
  const rows = Math.max(1, layout.rows);
  // Every row has a gap above it and the last one a gap below: the lanes arrows cross columns in.
  const contentHeight = gy + rows * (H + gy);
  const topInset = Math.max(0, (520 - contentHeight) / 2);
  const rowY = (r: number) => topInset + gy + r * (H + gy), height = contentHeight + 2 * topInset;
  const lanes = Array.from({ length: rows + 1 }, (_, k) => rowY(k) - gy / 2);
  const pieceX = (c: number) => END_W + gx + c * (W + gx);
  const finalX = pieceX(layout.columns), endY = height / 2 - END_H / 2;
  const width = finalX + END_W;
  const name = (id: string) => agentIdentity(agent(id)).name;

  // Each node's column (the lead -1, the final review after the last piece column) and box.
  type Node = { column: number; left: number; right: number; top: number; bottom: number };
  const node = (id: string): Node => {
    if (id === LEAD) return { column: -1, left: 0, right: END_W, top: endY, bottom: endY + END_H };
    if (id === FINAL) return { column: layout.columns, left: finalX, right: finalX + END_W, top: endY, bottom: endY + END_H };
    const n = at.get(id)!;
    return { column: n.column, left: pieceX(n.column), right: pieceX(n.column) + W, top: rowY(n.row), bottom: rowY(n.row) + H };
  };
  const mid = (n: Node) => (n.top + n.bottom) / 2;

  // No two arrows share a line. Each leaves its own port on the right of its source and enters its own on
  // the left of its target; ports sit STEP apart around a box's middle, entries a quarter STEP off the
  // exits' grid so an exit and an entry in one column gap never line up. Each arrow gets its own x in
  // every column gap it climbs through, and its own y in the row gap it crosses columns in.
  const fan = new Map<string, number>();
  for (const e of pairs) for (const k of [`out:${e.from}`, `in:${e.to}`]) fan.set(k, (fan.get(k) ?? 0) + 1);
  const STEP = Math.max(4, Math.min(8, 4 * Math.floor(Math.min(...[...fan].map(([k, n]) =>
    ((k.endsWith(LEAD) || k.endsWith(FINAL) ? END_H : H) - 12) / n)) / 4)));
  const ports = new Map<string, number>();
  const place = (side: "out" | "in", id: string, list: { key: string; toward: number }[]) => {
    list.sort((p, q) => p.toward - q.toward).forEach(({ key }, i) =>
      ports.set(`${side}:${key}`, mid(node(id)) + (i - (list.length - 1) / 2) * STEP + (side === "in" ? STEP / 4 : 0)));
  };
  const key = (e: { from: string; to: string }) => `${e.from}→${e.to}`;
  for (const id of new Set(pairs.flatMap((e) => [e.from, e.to]))) {
    place("out", id, pairs.filter((e) => e.from === id).map((e) => ({ key: key(e), toward: mid(node(e.to)) })));
    place("in", id, pairs.filter((e) => e.to === id).map((e) => ({ key: key(e), toward: mid(node(e.from)) })));
  }
  // A wider row gap can make ports on different boxes land at the same y. Each column gap
  // includes exits on its left and entries on its right, so separate all of those ports together.
  type Port = { id: string; owner: string };
  const gapPorts = new Map<number, Port[]>();
  const addPort = (gap: number, id: string, owner: string) =>
    gapPorts.set(gap, [...(gapPorts.get(gap) ?? []), { id, owner }]);
  for (const e of pairs) {
    addPort(node(e.from).column, `out:${key(e)}`, e.from);
    addPort(node(e.to).column - 1, `in:${key(e)}`, e.to);
  }
  for (const group of gapPorts.values()) {
    const occupied: number[] = [];
    group.sort((a, b) => ports.get(a.id)! - ports.get(b.id)! || a.id.localeCompare(b.id));
    for (const port of group) {
      const original = ports.get(port.id)!;
      const box = node(port.owner);
      for (let step = 0; step < 100; step++) {
        const offset = step === 0 ? 0 : (step % 2 ? 1 : -1) * Math.ceil(step / 2) * 2;
        const y = original + offset;
        if (y < box.top + 4 || y > box.bottom - 4 || occupied.some((used) => Math.abs(used - y) < 2)) continue;
        ports.set(port.id, y);
        occupied.push(y);
        break;
      }
    }
  }
  type Leg = { edge: string; lo: number; hi: number };
  const gaps = new Map<number, Leg[]>(), crossings = new Map<number, Leg[]>();
  const add = (into: Map<number, Leg[]>, at: number, leg: Leg) => into.set(at, [...(into.get(at) ?? []), leg]);
  const plans = pairs.map((e) => {
    const [a, b] = [node(e.from), node(e.to)];
    const [y0, y1] = [ports.get(`out:${key(e)}`)!, ports.get(`in:${key(e)}`)!];
    if (b.column === a.column + 1) {
      add(gaps, a.column, { edge: key(e), lo: Math.min(y0, y1), hi: Math.max(y0, y1) });
      return { e, a, b, y0, y1, lane: null as number | null };
    }
    // Columns between them (or a cycle's arrow back): cross in the row gap nearest the middle.
    const half = (y0 + y1) / 2;
    const lane = lanes.reduce((best, y, k) => Math.abs(y - half) < Math.abs(lanes[best] - half) ? k : best, 0);
    add(gaps, a.column, { edge: key(e), lo: Math.min(y0, lanes[lane]), hi: Math.max(y0, lanes[lane]) });
    add(gaps, b.column - 1, { edge: `${key(e)}:in`, lo: Math.min(y1, lanes[lane]), hi: Math.max(y1, lanes[lane]) });
    add(crossings, lane, { edge: key(e), lo: 0, hi: 0 });
    return { e, a, b, y0, y1, lane };
  });
  const slot = (map: Map<number, Leg[]>, at: number, edge: string, start: number, span: number) => {
    const legs = [...map.get(at)!].sort((p, q) => (p.lo + p.hi) - (q.lo + q.hi) || p.edge.localeCompare(q.edge));
    return start + span * (legs.findIndex((l) => l.edge === edge) + 1) / (legs.length + 1);
  };
  const gapX = (g: number, edge: string) => slot(gaps, g, edge, g < 0 ? END_W : pieceX(g) + W, gx);
  const edges = plans.map(({ e, a, b, y0, y1, lane }) => {
    const x0 = gapX(a.column, key(e));
    if (lane === null) return { ...e, d: rounded([[a.right, y0], [x0, y0], [x0, y1], [b.left, y1]]) };
    const x1 = gapX(b.column - 1, `${key(e)}:in`), y = slot(crossings, lane, key(e), lanes[lane] - gy / 2, gy);
    return { ...e, d: rounded([[a.right, y0], [x0, y0], [x0, y], [x1, y], [x1, y1], [b.left, y1]]) };
  });

  // The hovered piece, else the chosen one: its arrows light up, everything it does not touch dims.
  const active = [hover, focus, selected].find((id) => id !== null && byId.has(id)) ?? null;
  const touches = new Set(active === null ? [] : edges.filter((e) => e.from === active || e.to === active)
    .flatMap((e) => [e.from, e.to]));
  const lit = (e: { from: string; to: string }) => active === null ? "none" : e.from === active || e.to === active ? "on" : "dim";
  const dim = (id: string) => active !== null && id !== active && !touches.has(id);
  const drawn = [...edges].sort((a, b) => Number(lit(a) === "on") - Number(lit(b) === "on"));  // lit arrows on top

  const press = (e: KeyboardEvent, then: () => void) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();  // Space would scroll the page
    then();
  };
  const fin = finalState(jobState, reviews);
  const finalReviewer = fin === "approved" || fin === "gaps"
    ? reviews.filter((r) => r.kind === "final").at(-1)?.agent || team.final_reviewer : team.final_reviewer;
  const box = "piece-box absolute rounded-lg border-[1.5px] transition-opacity";

  return (
    <div className="min-h-0 flex-1 overflow-auto border-b border-white/8 p-6" role="group" aria-label="Pieces" data-testid="task-map">
      <div className="flex min-h-full min-w-full"><div className="relative m-auto shrink-0" style={{ width, height }}>
        <svg width={width} height={height} className="absolute inset-0" aria-hidden="true">
          <defs>
            <marker id={arrow} viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0,0 L8,4 L0,8 z" className="piece-arrow" /></marker>
            <marker id={`${arrow}-on`} viewBox="0 0 8 8" refX="8" refY="4" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M0,0 L8,4 L0,8 z" className="piece-arrow-on" /></marker>
          </defs>
          {drawn.map((e) => {
            const state = lit(e);
            return <path key={key(e)} data-testid="piece-edge" data-from={e.from} data-to={e.to}
                         data-highlight={state} className={`piece-edge piece-edge-${state}`} d={e.d}
                         markerEnd={`url(#${arrow}${state === "on" ? "-on" : ""})`} />;
          })}
        </svg>

        <div role="button" tabIndex={0} aria-pressed={selected === null} aria-label={`Lead, ${name(team.lead)}`}
             title="The whole job" onClick={() => onSelect(null)} onKeyDown={(e) => press(e, () => onSelect(null))}
             className={`${box} piece-lead flex cursor-pointer items-center gap-2 px-2.5 ${selected === null ? "piece-on" : ""} ${active !== null && !touches.has(LEAD) ? "piece-dim" : ""}`}
             style={{ left: 0, top: endY, width: END_W, height: END_H }}>
          <AgentAvatar contact={agent(team.lead)} size={30} />
          <div className="min-w-0">
            <div className="piece-meta text-[10px] font-semibold uppercase tracking-wider">Lead</div>
            <div className="piece-title truncate text-sm font-medium">{name(team.lead)}</div>
          </div>
        </div>

        {pieces.map((p) => {
          const n = at.get(p.id)!;
          const on = selected === p.id;
          const who = onPiece(p);
          const since = shortDuration(now - when(p.state_changed_at));
          const after = p.depends_on.filter((d) => byId.has(d)).map((d) => byId.get(d)!.title);
          const order = after.length ? `after: ${after.join(", ")}`
            : ends.roots.length > 1 ? "in parallel · no dependencies" : "no dependencies";
          const choose = () => onSelect(on ? null : p.id);
          return (
            <div key={p.id} data-piece-id={p.id} data-dim={String(dim(p.id))}
                 className={`${box} piece-${p.state} ${on ? "piece-on" : ""} ${dim(p.id) ? "piece-dim" : ""}`}
                 style={{ left: pieceX(n.column), top: rowY(n.row), width: W, height: H }}
                 onMouseEnter={() => setHover(p.id)} onMouseLeave={() => setHover(null)}>
              <div role="button" tabIndex={0} aria-pressed={on}
                   aria-label={`${p.title}, ${p.state}, ${who.agent ? `${name(who.agent)} ${who.role}` : who.role === "reviewer" ? REVIEWER_NOT_STARTED : "unassigned"}, ${order}`}
                   title={[p.title, p.note || p.description].filter(Boolean).join("\n\n")}
                   className="absolute inset-0 flex cursor-pointer flex-col rounded-lg px-2.5 py-1.5"
                   onFocus={() => setFocus(p.id)} onBlur={() => setFocus(null)}
                   onClick={choose} onKeyDown={(e) => press(e, choose)}>
                <div className={`h-[3.5rem] shrink-0 ${onMessage && pieceOpen(p) ? "pr-6" : ""}`}>
                  <div className="piece-title line-clamp-3 text-sm font-medium leading-[18px]" title={p.title}>
                    <span data-testid="piece-id" className="piece-id mr-1.5 rounded px-1 py-px align-[1px] font-mono text-[10px] font-semibold">{p.id}</span>{p.title}</div>
                </div>
                <div className="mt-1 flex min-w-0 items-center gap-1.5 text-[11px] leading-4">
                  {who.agent ? <>
                    <AgentAvatar contact={agent(who.agent)} size={16} />
                    <span id={`${uid}-${p.id}-who`} className="flex min-w-0 items-center gap-1.5">
                      <span className="piece-agent truncate font-medium">{name(who.agent)}</span>
                      <span className="piece-meta shrink-0">{who.role}</span></span>
                  </> : <span id={`${uid}-${p.id}-who`} className="piece-meta italic">
                    {who.role === "reviewer" ? REVIEWER_NOT_STARTED : "unassigned"}</span>}
                </div>
                <div className="piece-meta truncate pr-14 text-[11px] leading-4" data-testid="piece-status">
                  {stateLabel(p.state)}{since ? ` · ${since}` : ""}</div>
                <div id={`${uid}-${p.id}-order`} className="piece-meta piece-order truncate text-[11px] leading-4" title={order}>{order}</div>
              </div>
              {p.pr_number != null && p.pr_url && <a href={p.pr_url} target="_blank" rel="noreferrer"
                className="piece-pr absolute right-2 inline-flex items-center gap-0.5 text-[11px] leading-4" style={{ bottom: 22 }}>
                PR #{p.pr_number}<ExternalLink size={10} aria-hidden="true" /></a>}
              {onMessage && pieceOpen(p) && <div data-piece-menu className="absolute right-1.5 top-1.5"
                   // Tabbing out closes it. A null relatedTarget (a click that focuses nothing) is left to the mousedown check.
                   onBlur={(e) => { if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) setMenu(null); }}>
                <button type="button" aria-label={`${p.id} ${p.title} menu`} aria-haspopup="menu" aria-expanded={menu === p.id}
                        onClick={() => setMenu(menu === p.id ? null : p.id)}
                        className="piece-meta flex h-6 w-6 items-center justify-center rounded-md hover:bg-white/10">
                  <Ellipsis size={14} aria-hidden="true" /></button>
                {menu === p.id && <div role="menu" aria-label={`${p.id} ${p.title}`}
                     onKeyDown={(e) => {
                       if (e.key !== "Escape") return;
                       e.preventDefault();
                       setMenu(null);
                       e.currentTarget.parentElement?.querySelector<HTMLButtonElement>("button[aria-haspopup]")?.focus();
                     }}
                     className="absolute right-0 top-7 z-10 min-w-40 rounded-lg border border-white/10 bg-(--surface-dialog) p-1 shadow-lg">
                  <button type="button" role="menuitem" autoFocus
                          onClick={() => { setMenu(null); onMessage(p.id); }}
                          className="block w-full rounded-md px-2.5 py-1.5 text-left text-xs text-slate-200 hover:bg-white/8">Message builder</button>
                </div>}
              </div>}
            </div>
          );
        })}

        <div data-testid="final-review-node"
             className={`${box} ${FINAL_CLASS[fin]} flex items-center gap-2 px-2.5 ${active !== null && !touches.has(FINAL) ? "piece-dim" : ""}`}
             style={{ left: finalX, top: endY, width: END_W, height: END_H }}>
          <AgentAvatar contact={agent(finalReviewer)} size={30} />
          <div className="min-w-0">
            <div className="piece-meta whitespace-nowrap text-[10px] font-semibold uppercase tracking-wider">Final review</div>
            <div className="piece-title truncate text-[13px] font-medium leading-5">{name(finalReviewer)}</div>
            <div className="piece-meta text-[11px] leading-4">{fin}</div>
          </div>
        </div>
      </div></div>
    </div>
  );
}
