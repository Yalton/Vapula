import { expect, test } from "@playwright/test";
import type { Piece } from "../src/api";
import { addressLabel, eventActor, messageTouches } from "../src/timeline";

const team = { lead: "lead", builders: ["b1"], piece_reviewer: "rev", final_reviewer: "fin", max_parallel: 2 };
const pieces = [{ id: "p1", title: "Lobby", builder: "b1" }] as Piece[];

test("each team role names its agent", () => {
  expect(eventActor("lead", "", team, pieces)).toEqual({ label: "Lead", agent: "lead" });
  expect(eventActor("builder", "p1", team, pieces)).toEqual({ label: "Builder · Lobby", agent: "b1" });
  // No review attempt yet: the team's piece reviewer is no guess, since a same-model swap reviews as another agent.
  expect(eventActor("piece-review", "p1", team, pieces)).toEqual({ label: "Reviewer · Lobby", agent: "" });
  expect(eventActor("final-review", "", team, pieces)).toEqual({ label: "Final review", agent: "fin" });
});

test("an unknown role has no actor", () => {
  expect(eventActor("planner" as never, "", team, pieces)).toBeNull();
});

test("each piece review event names the agent of its own review attempt", () => {
  const reviewed = [{ id: "p1", title: "Lobby", builder: "b1",
    review_attempts: [{ event_seq: 10, agent: "first" }, { event_seq: 20, agent: "swap" }] }] as Piece[];
  // Round one's events keep round one's agent after a swap runs round two.
  expect(eventActor("piece-review", "p1", team, reviewed, 15)).toEqual({ label: "Reviewer · Lobby", agent: "first" });
  expect(eventActor("piece-review", "p1", team, reviewed, 21)).toEqual({ label: "Reviewer · Lobby", agent: "swap" });
  expect(eventActor("piece-review", "p1", team, reviewed, 5)).toEqual({ label: "Reviewer · Lobby", agent: "" });
  // With no event, the live (latest) attempt's agent.
  expect(eventActor("piece-review", "p1", team, reviewed)).toEqual({ label: "Reviewer · Lobby", agent: "swap" });
  const name = (id: string) => id.toUpperCase();
  expect(addressLabel("reviewer:p1", team, reviewed, name)).toBe("SWAP · p1 reviewer");
  expect(addressLabel("reviewer:p1", team, reviewed, name, 15)).toBe("FIRST · p1 reviewer");
  expect(addressLabel("reviewer:p1", team, pieces, name)).toBe("p1 reviewer (not started)");
});

test("events outside a team job have no actor", () => {
  expect(eventActor("", "", team, pieces)).toBeNull();
  expect(eventActor("lead", "", undefined)).toBeNull();
});

test("team message addresses name their agent and piece", () => {
  const name = (id: string) => id.toUpperCase();
  const label = (address: string) => addressLabel(address, team, pieces, name);
  expect(["lead", "owner", "builders", "p1", "reviewer:p1", "final-reviewer", "p9"].map(label))
    .toEqual(["Lead", "You", "All builders", "B1 · p1", "p1 reviewer (not started)", "FIN · final reviewer", "p9"]);
});

test("a team message belongs to its sender's piece and its recipient's", () => {
  const event = { id: "m", type: "fleet.agent-message", from: "owner", to: "reviewer:p3" };
  expect(messageTouches(event, "", "p3")).toBe(true);
  expect(messageTouches({ ...event, from: "p2", to: "lead" }, "p2", "p2")).toBe(true);
  expect(messageTouches({ ...event, from: "lead", to: "p1" }, "", "p2")).toBe(false);
  expect(messageTouches({ ...event, from: "lead", to: "builders" }, "", "p2")).toBe(false);
});
