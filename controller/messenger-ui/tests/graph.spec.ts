import { expect, test } from "@playwright/test";
import { flowEnds, layoutPieces } from "../src/graph";

const p = (id: string, ...depends_on: string[]) => ({ id, depends_on });

test("columns follow the longest dependency chain", () => {
  const out = layoutPieces([p("a"), p("b"), p("c", "a"), p("d", "c", "b")]);
  const at = Object.fromEntries(out.nodes.map((n) => [n.id, [n.column, n.row]]));
  expect(at).toEqual({ a: [0, 0], b: [0, 1], c: [1, 0], d: [2, 0] });
  expect(out.edges).toContainEqual({ from: "c", to: "d" });
  expect([out.columns, out.rows]).toEqual([3, 2]);
});

test("unknown dependencies draw nothing and cycles end", () => {
  const out = layoutPieces([p("a", "ghost"), p("b", "c"), p("c", "b")]);
  expect(out.edges).toEqual([{ from: "c", to: "b" }, { from: "b", to: "c" }]);
  expect(out.nodes.map((n) => n.column)).toEqual([0, 1, 1]);
});

test("no pieces is an empty graph", () => {
  expect(layoutPieces([])).toEqual({ nodes: [], edges: [], columns: 0, rows: 0 });
});

test("the lead feeds pieces with no dependencies; pieces nothing depends on feed the final review", () => {
  expect(flowEnds([p("a"), p("b"), p("c", "a", "b"), p("d", "ghost")])).toEqual({ roots: ["a", "b", "d"], leaves: ["c", "d"] });
  expect(flowEnds([])).toEqual({ roots: [], leaves: [] });
});
