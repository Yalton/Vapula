import { expect, test } from "@playwright/test";
import type { Piece } from "../src/api";
import { eventActor } from "../src/timeline";

const team = { lead: "lead", builders: ["b1"], piece_reviewer: "rev", final_reviewer: "fin", max_parallel: 2 };
const pieces = [{ id: "p1", title: "Lobby", builder: "b1" }] as Piece[];

test("each team role names its agent", () => {
  expect(eventActor("lead", "", team, pieces)).toEqual({ label: "Lead", agent: "lead" });
  expect(eventActor("builder", "p1", team, pieces)).toEqual({ label: "Builder · Lobby", agent: "b1" });
  expect(eventActor("piece-review", "p1", team, pieces)).toEqual({ label: "Reviewer · Lobby", agent: "rev" });
  expect(eventActor("final-review", "", team, pieces)).toEqual({ label: "Final review", agent: "fin" });
});

test("events outside a team job have no actor", () => {
  expect(eventActor("", "", team, pieces)).toBeNull();
  expect(eventActor("lead", "", undefined)).toBeNull();
});
