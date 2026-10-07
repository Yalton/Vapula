import { expect, test } from "@playwright/test";
import type { Piece, Review } from "../src/api";
import { eventActor } from "../src/timeline";

const team = { lead: "lead", builders: ["b1"], piece_reviewer: "rev", final_reviewer: "fin", max_parallel: 2 };
const pieces = [{ id: "p1", title: "Lobby", builder: "b1" }] as Piece[];

test("each team role names its agent", () => {
  expect(eventActor("lead", "", team, pieces)).toEqual({ label: "Lead", agent: "lead" });
  expect(eventActor("builder", "p1", team, pieces)).toEqual({ label: "Builder · Lobby", agent: "b1" });
  expect(eventActor("piece-review", "p1", team, pieces)).toEqual({ label: "Reviewer · Lobby", agent: "rev" });
  expect(eventActor("final-review", "", team, pieces)).toEqual({ label: "Final review", agent: "fin" });
});

test("an unknown role has no actor", () => {
  expect(eventActor("planner" as never, "", team, pieces)).toBeNull();
});

test("a piece review names the agent that wrote the piece's latest review", () => {
  const reviews = [
    { piece_id: "p1", kind: "piece", round: 1, agent: "old-rev", model: "m", verdict: "changes", notes: [] },
    { piece_id: "p1", kind: "piece", round: 2, agent: "new-rev", model: "m", verdict: "approve", notes: [] },
    { piece_id: "", kind: "final", round: 1, agent: "fin", model: "m", verdict: "approve", notes: [] },
  ] as Review[];
  expect(eventActor("piece-review", "p1", team, pieces, reviews)).toEqual({ label: "Reviewer · Lobby", agent: "new-rev" });
  expect(eventActor("piece-review", "p2", team, pieces, reviews)).toEqual({ label: "Reviewer · p2", agent: "rev" });
});

test("events outside a team job have no actor", () => {
  expect(eventActor("", "", team, pieces)).toBeNull();
  expect(eventActor("lead", "", undefined)).toBeNull();
});
