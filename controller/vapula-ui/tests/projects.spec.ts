import { expect, test } from "./fixtures";

const bead = (id: string, state: string, extra: Record<string, unknown> = {}) => ({
  id, title: `Title ${id}`, status: state === "done" ? "closed" : state === "in-progress" ? "in_progress" : "open",
  issue_type: "task", priority: 2, assignee: null, labels: [], parent: "w-1", epic: "w-1", depends_on: [],
  agent: "claude", team: null, state, assumed: false, usage_wait_until: null, usage_wait_provider: null, ticket: null,
  ...extra,
});

const asked = bead("w-1.3", "needs-owner", { labels: ["human"], depends_on: ["w-1.1"] });
const assumed = bead("w-1.1", "done", { assumed: true, labels: ["assumed"] });
const running = bead("w-1.2", "in-progress", { depends_on: ["w-1.1"],
  ticket: { thread_id: "t-fleet-1", contact: "local", state: "running" } });
const VIEW = {
  state: "running", usage_wait_until: null, agents: ["claude"],
  epics: [{ id: "w-1", title: "Parser", priority: 1, agent: "claude", team: null, state: "running", usage_wait_until: null,
    agents: ["claude"], counts: { total: 3, done: 1, in_progress: 1, needs_owner: 1 } }],
  beads: [{ ...bead("w-1", "epic"), issue_type: "epic", parent: null }, assumed, running, asked],
  needs_owner: [asked], assumptions: [assumed],
};

async function openProjects(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.evaluate(() => window.localStorage.removeItem("vapula.projects.recent"));
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Projects" }).click();
}

test("a repository's epics show as a bead graph with what waits on the owner", async ({ page }) => {
  const asks: string[] = [];
  await page.route("**/api/projects/repo**", (route) => {
    asks.push(new URL(route.request().url()).searchParams.get("repo") ?? "");
    return route.fulfill({ json: { repo: "yalt/watchtower", database: "watch", state: "ok", view: VIEW,
      enroll: { prefix: "watchtower", database: "watch", command: "beads-enroll watchtower", fleet_json: { beads: { database: "watch" } } } } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-state")).toContainText("Running");
  expect(asks[0]).toBe("yalt/watchtower");
  const lane = page.getByTestId("epic-lane");
  await expect(lane.getByTestId("epic-state")).toContainText("1/3 done · 1 waiting on you");
  await expect(lane.getByTestId("bead-node")).toHaveCount(3);  // the epic is the lane, not a box
  await expect(lane.locator('[data-bead-id="w-1.3"]')).toHaveAttribute("data-state", "needs-owner");
  await expect(lane.getByTestId("bead-edge")).toHaveCount(2);
  await expect(lane.locator('[data-bead-id="w-1.2"]').getByRole("button", { name: "Open run" })).toBeVisible();
  await expect(page.getByTestId("needs-owner")).toContainText("w-1.3");
  await expect(page.getByTestId("assumptions")).toContainText("w-1.1");
  // The repository is remembered in the pane's list.
  await expect(page.getByRole("button", { name: "yalt/watchtower" })).toHaveAttribute("aria-current", "page");
});

test("an unenrolled repository shows how to enroll it", async ({ page }) => {
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/My-Tool", database: null, state: "no-config", view: null,
    enroll: { prefix: "My-Tool", database: "My_Tool", command: "beads-enroll My-Tool",
      fleet_json: { beads: { database: "My_Tool" } } } } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/My-Tool");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const card = page.getByTestId("enroll");
  await expect(card).toContainText("beads-enroll My-Tool");
  await expect(card).toContainText('"database": "My_Tool"');
  await expect(page.getByTestId("bead-graph")).toHaveCount(0);
});

test("a beads server outage is said, never shown as an empty project", async ({ page }) => {
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "unavailable", view: null,
    enroll: { prefix: "watchtower", database: "watch", command: null, fleet_json: null } } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("enroll")).toContainText("could not be read");
  await expect(page.getByText("No open epics")).toHaveCount(0);
});

test("polls wait for a stalled request instead of piling up", async ({ page }) => {
  await page.clock.install();
  let asks = 0;
  let answer: (() => void) | null = null;
  await page.route("**/api/projects/repo**", async (route) => {
    asks += 1;
    await new Promise<void>((resolve) => { answer = resolve; });
    await route.fulfill({ json: { repo: "yalt/watchtower", database: "watch", state: "ok",
      view: { ...VIEW, state: "needs-owner" },
      enroll: { prefix: "watchtower", database: "watch", command: null, fleet_json: null } } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect.poll(() => asks).toBe(1);
  await page.clock.runFor(60_000);  // four poll ticks while the first request hangs
  await page.getByRole("button", { name: "Refresh" }).click();
  expect(asks).toBe(1);
  answer!();
  await expect(page.getByTestId("project-state")).toContainText("Waiting on you");
});
