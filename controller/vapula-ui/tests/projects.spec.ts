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

const ENROLLED = { prefix: "watchtower", database: "watch", command: null, fleet_json: null };
const TWO_EPICS = {
  ...VIEW,
  epics: [...VIEW.epics, { id: "w-2", title: "Docs", priority: 2, agent: null, team: null, state: "not-started",
    usage_wait_until: null, agents: [], counts: { total: 2, done: 0, in_progress: 0, needs_owner: 0 } },
  { id: "w-3", title: "Site", priority: 2, agent: null, team: "web", state: "queued",
    usage_wait_until: null, agents: [], counts: { total: 1, done: 0, in_progress: 0, needs_owner: 0 } }],
};
const project = (extra: Record<string, unknown> = {}) => ({
  id: "p-0123456789ab", repo: "yalt/watchtower", database: "watch", epics: ["w-2"], agent: "local",
  past_gate: "on", needs_approval: false, source: "beads", state: "active", labels: "applied", labels_failed: [],
  writing: false,
  created_at: "2026-11-02T18:00:00+00:00", updated_at: "2026-11-02T18:00:00+00:00",
  run: { state: "queued", usage_wait_until: null, needs_owner: 0 }, ...extra,
});

test("a project starts from chosen epics, and a partial label write is shown and retried", async ({ page }) => {
  let listed: unknown[] = [project({ id: "p-aaaaaaaaaaaa", epics: ["w-1"], agent: "frontier", past_gate: "inherit" })];
  const posted: Record<string, unknown>[] = [];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.accept(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: listed } });
    posted.push(route.request().postDataJSON());
    if (posted.length === 1) {
      return route.fulfill({ status: 409, json: { error: "Already pinned", field: "replace",
        pins: [{ epic: "w-2", agent: "codex" }], other_pins: [] } });
    }
    const started = project({ agent: posted[0].agent, labels: "pending", writing: true });
    // The write finishes in the background: the next read of the list shows how it went.
    listed = [{ ...started, writing: false, labels: "partial", labels_failed: [{ epic: "w-2", error: "bd timed out" }] }, ...listed];
    return route.fulfill({ status: 201, json: { project: started, replaced: [{ epic: "w-2", agent: "codex" }],
      other_pins: [{ id: "w-2.1", epic: "w-2", agent: null, team: "docs" }] } });
  });
  let retried = 0;
  await page.route("**/api/projects/p-0123456789ab/labels", (route) => {
    retried += 1;
    listed = listed.map((row) => (row as { id: string }).id === "p-0123456789ab" ? { ...(row as object), labels: "applied", labels_failed: [] } : row);
    return route.fulfill({ json: { project: listed[0] } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project")).toHaveCount(1);
  await page.getByRole("button", { name: "New project" }).click();
  const form = page.getByTestId("start-project");
  await expect(form.getByLabel("Epic w-1")).toBeDisabled();  // in the listed project
  await expect(form.getByLabel("Epic w-3")).toBeDisabled();  // a team holds it
  await expect(form.getByLabel("Wait for plan approval")).toBeDisabled();
  await form.getByLabel("Epic w-2").check();
  const agent = await form.getByLabel("Agent").inputValue();
  await form.getByLabel("Usage gate").selectOption("on");
  await form.getByRole("button", { name: "Start" }).click();
  await expect(form).toHaveCount(0);
  const first = { repo: "yalt/watchtower", epics: ["w-2"], agent, past_usage_gate: "on" };
  expect(posted).toEqual([first, { ...first, replace: true }]);
  expect(asked[0]).toContain("past the usage gate");  // the "on" choice is confirmed first
  expect(asked[1]).toContain("w-2 is pinned to Vector");
  await expect(page.getByTestId("project-started")).toContainText("w-2.1");
  await expect(page.getByTestId("project-started")).toContainText("w-2 was pinned to Vector");
  const labels = page.getByTestId("project-labels");
  await expect(labels).toContainText("w-2: bd timed out");
  await labels.getByRole("button", { name: "Write the labels again" }).click();
  await expect(page.getByTestId("project-labels")).toHaveCount(0);
  expect(retried).toBe(1);
  // One project's epics alone.
  await page.getByTestId("project").filter({ hasText: "w-2" }).getByRole("button", { name: "Show only this project" }).click();
  await expect(page.getByTestId("epic-lane")).toHaveCount(1);
  await expect(page.getByTestId("epic-lane")).toContainText("Docs");
});

test("a project's usage gate is changed from its card", async ({ page }) => {
  const puts: unknown[] = [];
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project()] } }));
  await page.route("**/api/projects/p-0123456789ab/usage-gate", (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ past_gate: "off" }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByLabel("Usage gate for p-0123456789ab").selectOption("off");
  await expect.poll(() => puts).toEqual([{ past_usage_gate: "off" }]);
  await expect(page.getByLabel("Usage gate for p-0123456789ab")).toHaveValue("off");
});

test("taking over pinned epics waits for the owner's yes", async ({ page }) => {
  const posted: unknown[] = [];
  page.on("dialog", (dialog) => void dialog.dismiss());
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: [] } });
    posted.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { error: "Already pinned", field: "replace",
      pins: [{ epic: "w-1", agent: "claude" }], other_pins: [] } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "New project" }).click();
  const form = page.getByTestId("start-project");
  await form.getByLabel("Epic w-1").check();
  await form.getByRole("button", { name: "Start" }).click();
  await expect(form.getByRole("alert")).toContainText("Not started");
  expect(posted).toHaveLength(1);
});

test("allowing a project past the usage gate is confirmed first", async ({ page }) => {
  const puts: unknown[] = [];
  let answer = false;
  page.on("dialog", (dialog) => void (answer ? dialog.accept() : dialog.dismiss()));
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project({ past_gate: "off" })] } }));
  await page.route("**/api/projects/p-0123456789ab/usage-gate", (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ past_gate: "on" }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const gate = page.getByLabel("Usage gate for p-0123456789ab");
  await gate.selectOption("on");
  await expect(gate).toHaveValue("off");
  expect(puts).toEqual([]);
  answer = true;
  await gate.selectOption("on");
  await expect.poll(() => puts).toEqual([{ past_usage_gate: "on" }]);
  await expect(gate).toHaveValue("on");
});

test("a project is released after a confirm, and the hold is followed", async ({ page }) => {
  let listed = [project()];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.accept(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: listed } }));
  await page.route("**/api/projects/p-0123456789ab/release", (route) => {
    const releasing = project({ state: "releasing", labels: "pending", writing: true });
    listed = [{ ...releasing, state: "released", writing: false, labels: "applied" }];
    return route.fulfill({ json: { project: releasing } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const card = page.getByTestId("project");
  await card.getByRole("button", { name: "Release project" }).click();
  expect(asked[0]).toContain("never merged");
  await expect(card.getByTestId("project-run")).toContainText("Releasing");
  await expect(card.getByTestId("project-writing")).toContainText("Holding its beads");
  await expect(card.getByTestId("project-writing")).toHaveCount(0);  // the poll sees the write finish
  await expect(card.getByTestId("project-run")).toHaveText("Released");
  await expect(card.getByTestId("project-labels")).toHaveCount(0);
  await expect(card.getByRole("button", { name: "Release project" })).toHaveCount(0);
  await expect(card.getByLabel("Usage gate for p-0123456789ab")).toHaveCount(0);
  await expect(card.getByLabel("Hand off p-0123456789ab")).toHaveCount(0);
});

test("held beads are listed with the branch their work went to", async ({ page }) => {
  const held = bead("w-1.2", "held", { released_branch: "vapula/released/w-1.2" });
  const waiting = bead("w-1.4", "held");
  const view = { ...VIEW, beads: [...VIEW.beads.filter((b) => b.id !== "w-1.2"), held, waiting] };
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view, enroll: ENROLLED } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const list = page.getByTestId("held");
  await expect(list).toContainText("Handed back to you");
  await expect(list.getByTestId("released-branch")).toHaveText(["vapula/released/w-1.2"]);
  await expect(list).toContainText("w-1.4");
  await expect(page.locator('[data-bead-id="w-1.2"]')).toHaveAttribute("data-state", "held");
});

test("a hand-off is confirmed first and names who finishes running work", async ({ page }) => {
  const posted: unknown[] = [];
  const asked: string[] = [];
  let answer = false;
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void (answer ? dialog.accept() : dialog.dismiss()); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project()] } }));
  await page.route("**/api/projects/p-0123456789ab/handoff", (route) => {
    posted.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ agent: "claude", labels: "pending", writing: true }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const choose = page.getByLabel("Hand off p-0123456789ab");
  await expect(choose.locator("option[value=local]")).toHaveCount(0);  // not to the agent it already runs on
  await choose.selectOption("claude");
  expect(posted).toEqual([]);
  expect(asked[0]).toContain("already running finishes on");
  answer = true;
  await choose.selectOption("claude");
  await expect.poll(() => posted).toEqual([{ agent: "claude" }]);
  await expect(page.getByTestId("project").getByTestId("project-writing")).toBeVisible();
});

test("starting a project past the usage gate is confirmed first", async ({ page }) => {
  const posted: unknown[] = [];
  page.on("dialog", (dialog) => void dialog.dismiss());
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "yalt/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: [] } });
    posted.push(route.request().postDataJSON());
    return route.fulfill({ status: 500, json: { error: "unexpected" } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("yalt/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "New project" }).click();
  const form = page.getByTestId("start-project");
  await form.getByLabel("Epic w-2").check();
  await form.getByLabel("Usage gate").selectOption("on");
  await form.getByRole("button", { name: "Start" }).click();
  await expect(form).toBeVisible();
  expect(posted).toEqual([]);
});

