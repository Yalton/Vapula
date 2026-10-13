import { expect, test } from "@playwright/test";
import type { Piece, Review } from "../src/api";
import { addressLabel, eventActor, messageTouches } from "../src/timeline";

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

test("a piece review names the agent its review attempt ran as, over the team's and the last review's", () => {
  const swapped = [{ id: "p1", title: "Lobby", builder: "b1", reviewer_agent: "swap" }] as Piece[];
  const reviews = [{ piece_id: "p1", kind: "piece", round: 1, agent: "old-rev", model: "m", verdict: "changes", notes: [] }] as Review[];
  expect(eventActor("piece-review", "p1", team, swapped, reviews)).toEqual({ label: "Reviewer · Lobby", agent: "swap" });
  expect(addressLabel("reviewer:p1", team, swapped, reviews, (id) => id.toUpperCase())).toBe("SWAP · p1 reviewer");
});

test("events outside a team job have no actor", () => {
  expect(eventActor("", "", team, pieces)).toBeNull();
  expect(eventActor("lead", "", undefined)).toBeNull();
});

test("team message addresses name their agent and piece", () => {
  const name = (id: string) => id.toUpperCase();
  const label = (address: string) => addressLabel(address, team, pieces, [], name);
  expect(["lead", "owner", "builders", "p1", "reviewer:p1", "final-reviewer", "p9"].map(label))
    .toEqual(["Lead", "You", "All builders", "B1 · p1", "REV · p1 reviewer", "FIN · final reviewer", "p9"]);
});

test("a team message belongs to its sender's piece and its recipient's", () => {
  const event = { id: "m", type: "fleet.agent-message", from: "owner", to: "reviewer:p3" };
  expect(messageTouches(event, "", "p3")).toBe(true);
  expect(messageTouches({ ...event, from: "p2", to: "lead" }, "p2", "p2")).toBe(true);
  expect(messageTouches({ ...event, from: "lead", to: "p1" }, "", "p2")).toBe(false);
  expect(messageTouches({ ...event, from: "lead", to: "builders" }, "", "p2")).toBe(false);
});
