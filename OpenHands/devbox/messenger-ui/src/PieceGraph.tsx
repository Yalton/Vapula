import { layoutPieces } from "./graph";
import type { Piece } from "./api";

const W = 168, H = 56, GX = 48, GY = 16;
const STATE_CLASS: Record<string, string> = {
  pending: "fill-gray-50 stroke-gray-300", building: "fill-blue-50 stroke-blue-400",
  reviewing: "fill-violet-50 stroke-violet-400", publishing: "fill-violet-50 stroke-violet-400",
  "awaiting-ci": "fill-amber-50 stroke-amber-400", merged: "fill-green-50 stroke-green-500",
  stuck: "fill-red-50 stroke-red-500", cancelled: "fill-gray-100 stroke-gray-300",
};

/** The job's pieces left to right by dependency; choosing one filters the timeline to it. */
export function PieceGraph({ pieces, selected, onSelect }:
  { pieces: Piece[]; selected: string | null; onSelect(id: string | null): void }) {
  if (pieces.length === 0) return null;
  const layout = layoutPieces(pieces);
  const at = new Map(layout.nodes.map((n) => [n.id, n]));
  const x = (c: number) => c * (W + GX), y = (r: number) => r * (H + GY);
  return (
    <div className="max-h-48 shrink-0 overflow-auto border-b border-white/8 px-4 py-2" role="group" aria-label="Pieces">
      <svg width={layout.columns * (W + GX)} height={layout.rows * (H + GY)}>
        <defs><marker id="arrow" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="8" markerHeight="8" orient="auto">
          <path d="M0,0 L8,4 L0,8 z" className="fill-gray-400" /></marker></defs>
        {layout.edges.map((e) => {
          const a = at.get(e.from)!, b = at.get(e.to)!;
          return <line key={`${e.from}-${e.to}`} data-testid="piece-edge" className="stroke-gray-400"
                       x1={x(a.column) + W} y1={y(a.row) + H / 2} x2={x(b.column)} y2={y(b.row) + H / 2}
                       markerEnd="url(#arrow)" />;
        })}
        {pieces.map((p) => {
          const n = at.get(p.id)!;
          const on = selected === p.id;
          return (
            <g key={p.id} role="button" tabIndex={0} aria-pressed={on} aria-label={`${p.title}, ${p.state}`}
               transform={`translate(${x(n.column)},${y(n.row)})`} className="cursor-pointer"
               onClick={() => onSelect(on ? null : p.id)}
               onKeyDown={(e) => {
                 if (e.key !== "Enter" && e.key !== " ") return;
                 e.preventDefault();  // Space would scroll the page
                 onSelect(on ? null : p.id);
               }}>
              <rect width={W} height={H} rx={8} strokeWidth={on ? 3 : 1.5} className={STATE_CLASS[p.state]} />
              <text x={10} y={22} className="fill-gray-900 text-sm font-medium">{clip(p.title, 20)}</text>
              <text x={10} y={42} className="fill-gray-500 text-xs">{p.builder} · {p.state}</text>
              <title>{p.note || p.description}</title>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
