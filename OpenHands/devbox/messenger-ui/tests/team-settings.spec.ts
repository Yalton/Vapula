import { expect, test, type Page } from "@playwright/test";
import type { Contact } from "../src/api";
import { defaultTeam } from "../src/TeamForm";

// Cheapest first, as TIER_COST in fleet/settings.py ranks them; codex and claude tie there.
const TIER_COST: Record<string, number> = { local: 1, codex: 2, claude: 2, frontier: 3 };

async function openTeam(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("tab", { name: "Default team" }).click();
}

test("the default team is chosen by role and saved", async ({ page }) => {
  await openTeam(page);
  await page.getByLabel("Lead").selectOption("frontier");
  await page.getByRole("checkbox", { name: /Vector codex/ }).check();
  await page.getByLabel("Max parallel pieces").fill("2");
  await page.getByRole("button", { name: "Save default team" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved default team");
  await page.reload();
  await page.getByRole("tab", { name: "Default team" }).click();
  await expect(page.getByLabel("Lead")).toHaveValue("frontier");
  await expect(page.getByRole("checkbox", { name: /Vector codex/ })).toBeChecked();
  await expect(page.getByLabel("Max parallel pieces")).toHaveValue("2");
});

test("a builder list orders cheapest first, each with its tier", async ({ page }) => {
  await openTeam(page);
  const builders = page.getByRole("group", { name: "Builders" });
  const tiers = await builders.getByRole("checkbox").evaluateAll(
    (boxes) => boxes.map((b) => b.getAttribute("data-tier") ?? ""));
  expect(tiers.length).toBeGreaterThan(1);
  expect(tiers).toEqual([...tiers].sort((a, b) => TIER_COST[a] - TIER_COST[b]));
  // The tie keeps the owner's agent order: Clio (claude) is before Vector (codex) in the settings.
  const names = await builders.getByRole("checkbox").evaluateAll(
    (boxes) => boxes.map((b) => b.parentElement?.textContent ?? ""));
  expect(names.findIndex((n) => n.startsWith("Clio"))).toBeLessThan(names.findIndex((n) => n.startsWith("Vector")));
  await expect(builders.getByRole("checkbox", { name: /Vector codex/ })).toHaveAttribute("data-tier", "codex");
  await expect(builders.getByRole("checkbox", { name: /Nova frontier/ })).toHaveAttribute("data-tier", "frontier");
});

test("a server field error shows under its role", async ({ page }) => {
  await openTeam(page);
  await page.getByLabel("Max parallel pieces").fill("9");
  await page.getByRole("button", { name: "Save default team" }).click();
  await expect(page.getByTestId("error-team-max_parallel")).toBeVisible();
});

test("a tickets-only agent is offered for no role", async ({ page }) => {
  await openTeam(page);
  // Add Pip, tickets only, through the settings API.
  const settings = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings);
  expect(await page.evaluate(async (body) => (await fetch("/api/settings",
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).status,
    { settings: { ...settings, agents: [...settings.agents, { id: "", name: "Pip", handle: "pip", avatar: "",
      engine: { runtime: "opencode", provider: "codex", model: "gpt-5.6-terra" }, modes: ["tickets"], archived: false }] },
      version: settings.version })).toBe(200);
  await page.reload();
  await page.getByRole("tab", { name: "Default team" }).click();
  for (const role of ["Lead", "Piece reviewer", "Final reviewer"]) {
    await expect(page.getByLabel(role).locator("option", { hasText: "Pip" })).toHaveCount(0);
  }
  await expect(page.getByRole("group", { name: "Builders" }).getByRole("checkbox", { name: /Pip/ })).toHaveCount(0);
  await expect(page.getByRole("group", { name: "Builders" }).getByRole("checkbox", { name: /Forge/ })).toHaveCount(1);
});

test("a saved agent that is now archived shows as unavailable, not as another agent", async ({ page }) => {
  await openTeam(page);
  // Add Relic, archived, through the settings API and make it the piece reviewer and a builder.
  const read = () => page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings);
  const save = async (settings: { version: number }) => expect(await page.evaluate(async (body) => (await fetch("/api/settings",
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).status,
    { settings, version: settings.version })).toBe(200);
  const before = await read();
  await save({ ...before, agents: [...before.agents, { id: "", name: "Relic", handle: "relic", avatar: "",
    engine: { runtime: "opencode", provider: "local", model: "qwen" }, modes: ["direct"], archived: true }] });
  const after = await read();
  const relic = after.agents.find((a: { handle: string }) => a.handle === "relic").id;
  await save({ ...after, team: { ...after.team, piece_reviewer: relic, builders: [...after.team.builders, relic] } });
  await page.reload();
  await page.getByRole("tab", { name: "Default team" }).click();
  await expect(page.getByLabel("Piece reviewer")).toHaveValue(relic);
  await expect(page.getByLabel("Piece reviewer").locator("option:checked")).toHaveText("Relic (unavailable)");
  await expect(page.getByRole("group", { name: "Builders" }).getByRole("checkbox", { name: "Relic (unavailable)" })).toBeChecked();
});

test("an error naming one builder shows under Builders", async ({ page }) => {
  await openTeam(page);
  await page.route("**/api/settings", (route) => route.request().method() === "PUT"
    ? route.fulfill({ status: 400, json: { error: "must name an agent", field: "team.builders.1" } })
    : route.fallback());
  await page.getByRole("button", { name: "Save default team" }).click();
  await expect(page.getByRole("group", { name: "Builders" }).getByTestId("error-team-builders")).toHaveText("must name an agent");
});

// Contacts as /api/contacts reports them: claude and codex agents are tier "frontier" with their provider set.
const contact = (id: string, tier: string, provider: string | null, model: string, modes = ["direct"], archived = false): Contact =>
  ({ id, name: id, tier, provider, modes, archived,
     engine: `OpenCode · ${provider ?? tier} · ${model}` });

test("defaultTeam puts frontier in charge and local agents to work, as fleet/settings.py does", () => {
  const agents = [
    contact("forge", "local", null, "qwen"),
    contact("pip", "local", null, "nemo", ["direct"]),
    contact("vector", "local", null, "gpt-oss"),
    contact("nova", "frontier", null, "c / x"),
    contact("old", "local", null, "qwen", ["direct"], true),
  ];
  expect(defaultTeam(agents, 2)).toEqual(
    { lead: "nova", builders: ["forge", "pip", "vector"], piece_reviewer: "pip", final_reviewer: "nova", max_parallel: 2 });
});

test("defaultTeam without frontier or local agents uses the first direct agent", () => {
  expect(defaultTeam([contact("clio", "frontier", "claude", "m")], 4)).toEqual(
    { lead: "clio", builders: ["clio"], piece_reviewer: "clio", final_reviewer: "clio", max_parallel: 3 });
});

test("defaultTeam chooses the least common local model for review", () => {
  const agents = [
    contact("a1", "local", null, "a"), contact("a2", "local", null, "a"),
    contact("b1", "local", null, "b"), contact("b2", "local", null, "b"),
    contact("rare", "local", null, "c"),
  ];
  expect(defaultTeam(agents, 2).piece_reviewer).toBe("rare");
});

test("defaultTeam uses a frontier reviewer when local builders share one model", () => {
  const agents = [contact("forge", "local", null, "qwen"), contact("atlas", "local", null, "qwen"),
    contact("nova", "frontier", "claude", "opus")];
  expect(defaultTeam(agents, 2).piece_reviewer).toBe("nova");
});

test("defaultTeam prefers a claude or codex agent as lead over the first", () => {
  const agents = [contact("forge", "local", null, "qwen"), contact("vector", "frontier", "codex", "gpt")];
  expect(defaultTeam(agents, 1)).toMatchObject({ lead: "vector", builders: ["forge"], piece_reviewer: "vector", max_parallel: 1 });
});

test("defaultTeam keeps at most the server's builder limit, eight without one", () => {
  const locals = Array.from({ length: 10 }, (_, i) => contact(`b${i}`, "local", null, "qwen"));
  expect(defaultTeam(locals, 1, 3).builders).toEqual(["b0", "b1", "b2"]);
  expect(defaultTeam(locals, 1).builders).toHaveLength(8);
});
