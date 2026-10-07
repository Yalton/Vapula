import type { Piece } from "./api";

export type Layout = { nodes: { id: string; column: number; row: number }[];
  edges: { from: string; to: string }[]; columns: number; rows: number };

/** Place pieces left to right by dependency depth, keeping the lead's order inside a column. */
export function layoutPieces(pieces: Pick<Piece, "id" | "depends_on">[]): Layout {
  const known = new Set(pieces.map((p) => p.id));
  const edges = pieces.flatMap((p) => p.depends_on.filter((d) => known.has(d)).map((d) => ({ from: d, to: p.id })));
  const column = new Map<string, number>();
  let placed = true;
  while (placed) {
    placed = false;
    for (const p of pieces) {
      if (column.has(p.id)) continue;
      const deps = p.depends_on.filter((d) => known.has(d));
      if (deps.every((d) => column.has(d))) {
        column.set(p.id, deps.reduce((m, d) => Math.max(m, column.get(d)! + 1), 0));
        placed = true;
      }
    }
  }
  const last = Math.max(-1, ...column.values()) + 1;
  for (const p of pieces) if (!column.has(p.id)) column.set(p.id, last);  // a cycle: park the rest
  const rows = new Map<number, number>();
  const nodes = pieces.map((p) => {
    const c = column.get(p.id)!;
    const row = rows.get(c) ?? 0;
    rows.set(c, row + 1);
    return { id: p.id, column: c, row };
  });
  return { nodes, edges, columns: rows.size, rows: Math.max(0, ...rows.values()) };
}

/** The pieces the lead's plan starts from (no known dependency) and those the final review waits on (nothing depends on them). */
export function flowEnds(pieces: Pick<Piece, "id" | "depends_on">[]): { roots: string[]; leaves: string[] } {
  const known = new Set(pieces.map((p) => p.id));
  const needed = new Set(pieces.flatMap((p) => p.depends_on.filter((d) => known.has(d))));
  return { roots: pieces.filter((p) => !p.depends_on.some((d) => known.has(d))).map((p) => p.id),
           leaves: pieces.filter((p) => !needed.has(p.id)).map((p) => p.id) };
}
