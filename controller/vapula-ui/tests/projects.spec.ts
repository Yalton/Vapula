import { expect, test } from "./fixtures";

const bead = (id: string, state: string, extra: Record<string, unknown> = {}) => ({
  id, title: `Title ${id}`, status: state === "done" ? "closed" : state === "in-progress" ? "in_progress" : "open",
  issue_type: "task", priority: 2, assignee: null, labels: [], parent: "w-1", epic: "w-1", depends_on: [],
  agent: "claude", team: null, state, assumed: false, usage_wait_until: null, usage_wait_provider: null, ticket: null,
  ...extra,
});

const asked = bead("w-1.3", "needs-owner", { labels: ["human"], depends_on: ["w-1.1"] });
const assumed = bead("w-1.1", "done", { assumed: true, labels: ["assumed"] });
const running = bead("w-1.2", "in-progress", { depends_on: ["w-1.1"], live: true, phase: "running",
  ticket: { thread_id: "t-fleet-1", contact: "local", state: "running", live: { thread_id: "t-fleet-1", contact: "local" } } });
const VIEW = {
  state: "running", usage_wait_until: null, agents: ["claude"],
  epics: [{ id: "w-1", title: "Parser", priority: 1, agent: "claude", team: null, state: "running", usage_wait_until: null,
    agents: ["claude"], counts: { total: 3, done: 1, in_progress: 1, needs_owner: 1 },
    walk: { state: null, summary: "Journey walk 1: 0 of 1 journeys passed; 1 bug filed." } }],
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
    return route.fulfill({ json: { repo: "acme/watchtower", database: "watch", state: "ok", view: VIEW,
      enroll: { prefix: "watchtower", database: "watch", command: "beads-enroll watchtower", fleet_json: { beads: { database: "watch" } } } } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-state")).toContainText("Running");
  await expect(page.getByTestId("project-focus")).toContainText("w-1.2 agent working");
  await expect(page.getByTestId("project-focus").getByRole("button", { name: "Open the live run" })).toBeVisible();
  expect(asks[0]).toBe("acme/watchtower");
  const lane = page.getByTestId("epic-lane");
  await expect(lane.getByTestId("epic-state")).toContainText("1/3 done · 1 waiting on you");
  await expect(lane.getByTestId("epic-walk")).toHaveText("Journey walk 1: 0 of 1 journeys passed; 1 bug filed.");
  await expect(lane.getByTestId("bead-node")).toHaveCount(3);  // the epic is the lane, not a box
  await expect(lane.locator('[data-bead-id="w-1.3"]')).toHaveAttribute("data-state", "needs-owner");
  await expect(lane.getByTestId("bead-edge")).toHaveCount(2);
  await expect(lane.locator('[data-bead-id="w-1.2"]').getByRole("button", { name: "Open run" })).toBeVisible();
  await expect(lane.getByRole("button", { name: /^Choose the agent/ })).toHaveCount(0);  // in no project: no per-bead pin
  await expect(page.getByTestId("needs-owner")).toContainText("w-1.3");
  await expect(page.getByTestId("assumptions")).toContainText("w-1.1");
  // The repository is remembered in the pane's list.
  await expect(page.getByRole("button", { name: "acme/watchtower", exact: true })).toHaveAttribute("aria-current", "page");
});

test("a review that is due but not started says why (vap-u4bf)", async ({ page }) => {
  const waiting = bead("w-1.2", "between-runs", { depends_on: ["w-1.1"], status: "in_progress", live: false,
    phase: "publication-review:pending", wait: "waiting for codex review usage" });
  const view = { ...VIEW, state: "between-runs",
    epics: [{ ...VIEW.epics[0], state: "between-runs" }], beads: [VIEW.beads[0], assumed, waiting, asked] };
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view, enroll: ENROLLED } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-focus")).toContainText("w-1.2 waiting for review: waiting for codex review usage");
});

test("a claimed bead with no live worker is between runs, never Running", async ({ page }) => {
  const waiting = bead("w-1.2", "between-runs", { depends_on: ["w-1.1"], status: "in_progress", live: false,
    phase: "publication-review:approved", ticket: { thread_id: "t-fleet-1", contact: "local", state: "finished" } });
  const view = { ...VIEW, state: "between-runs",
    epics: [{ ...VIEW.epics[0], state: "between-runs" }], beads: [VIEW.beads[0], assumed, waiting, asked] };
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view, enroll: ENROLLED } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-state")).toContainText("Between runs: no agent working now");
  await expect(page.getByTestId("project-state")).not.toContainText("Running");
  const box = page.locator('[data-bead-id="w-1.2"]');
  await expect(box).toContainText("approved, waiting to publish");  // the fleet's own phase, copied by the scanner
  await expect(page.getByTestId("project-focus")).toContainText("w-1.2 approved, waiting to publish");
  await expect(page.getByTestId("project-focus").getByRole("button")).toHaveCount(0);  // no live run to open
  await expect(box.getByRole("button", { name: "Open run" })).toBeVisible();  // its finished run is still readable
});

test("an unenrolled repository shows how to enroll it", async ({ page }) => {
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/My-Tool", database: null, state: "no-config", view: null,
    enroll: { prefix: "My-Tool", database: "My_Tool", command: "beads-enroll My-Tool",
      fleet_json: { beads: { database: "My_Tool" } } } } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/My-Tool");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const card = page.getByTestId("enroll");
  await expect(card).toContainText("beads-enroll My-Tool");
  await expect(card).toContainText('"database": "My_Tool"');
  await expect(page.getByTestId("bead-graph")).toHaveCount(0);
});

test("a beads server outage is said, never shown as an empty project", async ({ page }) => {
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "unavailable", view: null,
    enroll: { prefix: "watchtower", database: "watch", command: null, fleet_json: null } } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
    await route.fulfill({ json: { repo: "acme/watchtower", database: "watch", state: "ok",
      view: { ...VIEW, state: "needs-owner" },
      enroll: { prefix: "watchtower", database: "watch", command: null, fleet_json: null } } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
  id: "p-0123456789ab", repo: "acme/watchtower", database: "watch", epics: ["w-2"], agent: "local",
  past_gate: "on", needs_approval: false, source: "beads", state: "active", labels: "applied", labels_failed: [],
  writing: false,
  created_at: "2026-11-02T18:00:00+00:00", updated_at: "2026-11-02T18:00:00+00:00",
  run: { state: "queued", usage_wait_until: null, needs_owner: 0 }, ...extra,
});

test("an epic's Assign agent action starts a project for only that epic", async ({ page }) => {
  const posted: Record<string, unknown>[] = [];
  let listed = [project({ id: "p-aaaaaaaaaaaa", epics: ["w-1"] })];
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: listed } });
    posted.push(route.request().postDataJSON());
    const started = project({ agent: "codex", past_gate: "inherit" });
    listed = [started, ...listed];
    return route.fulfill({ status: 201, json: { project: started,
      replaced: [], other_pins: [] } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByRole("region", { name: "Epic w-1" }).getByRole("button", { name: /Assign w-1/ })).toHaveCount(0);
  await page.getByRole("region", { name: "Epic w-2" }).getByRole("button", { name: "Assign w-2 to an agent" }).click();
  const form = page.getByTestId("start-project");
  await expect(form.getByLabel("Epic w-2")).toBeChecked();
  await expect(form.getByLabel("Epic w-1")).not.toBeChecked();
  await form.getByLabel("Agent").selectOption("codex");
  await form.getByRole("button", { name: "Start" }).click();
  await expect.poll(() => posted).toEqual([{
    repo: "acme/watchtower", epics: ["w-2"], agent: "codex", past_usage_gate: "inherit",
  }]);
  await expect(page.getByTestId("project").filter({ hasText: "w-2" })).toContainText("Vector");
});

test("Assign all open epics preselects the repository's available epics", async ({ page }) => {
  const posted: Record<string, unknown>[] = [];
  const view = { ...TWO_EPICS, epics: TWO_EPICS.epics.map((epic) => ({ ...epic, agent: null, team: null })) };
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: [] } });
    posted.push(route.request().postDataJSON());
    return route.fulfill({ status: 201, json: { project: project({ epics: ["w-1", "w-2", "w-3"], agent: "codex" }),
      replaced: [], other_pins: [] } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "Assign all open epics" }).click();
  await page.getByTestId("start-project").getByLabel("Epic w-2").uncheck();
  await page.getByRole("button", { name: "Assign all open epics" }).click();
  const form = page.getByTestId("start-project");
  for (const id of ["w-1", "w-2", "w-3"]) await expect(form.getByLabel(`Epic ${id}`)).toBeChecked();
  await form.getByLabel("Agent").selectOption("codex");
  await form.getByRole("button", { name: "Start" }).click();
  await expect.poll(() => posted).toEqual([{
    repo: "acme/watchtower", epics: ["w-1", "w-2", "w-3"], agent: "codex", past_usage_gate: "inherit",
  }]);
});

test("a project starts from chosen epics, and a partial label write is shown and retried", async ({ page }) => {
  let listed: unknown[] = [project({ id: "p-aaaaaaaaaaaa", epics: ["w-1"], agent: "frontier", past_gate: "inherit" })];
  const posted: Record<string, unknown>[] = [];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.accept(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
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
  await page.getByLabel("Repository").fill("acme/watchtower");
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
  const first = { repo: "acme/watchtower", epics: ["w-2"], agent, past_usage_gate: "on" };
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
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project()] } }));
  await page.route("**/api/projects/p-0123456789ab/usage-gate", (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ past_gate: "off" }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByLabel("Usage gate for p-0123456789ab").selectOption("off");
  await expect.poll(() => puts).toEqual([{ past_usage_gate: "off" }]);
  await expect(page.getByLabel("Usage gate for p-0123456789ab")).toHaveValue("off");
});

test("taking over pinned epics waits for the owner's yes", async ({ page }) => {
  const posted: unknown[] = [];
  page.on("dialog", (dialog) => void dialog.dismiss());
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: [] } });
    posted.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { error: "Already pinned", field: "replace",
      pins: [{ epic: "w-1", agent: "claude" }], other_pins: [] } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project({ past_gate: "off" })] } }));
  await page.route("**/api/projects/p-0123456789ab/usage-gate", (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ past_gate: "on" }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: listed } }));
  await page.route("**/api/projects/p-0123456789ab/release", (route) => {
    const releasing = project({ state: "releasing", labels: "pending", writing: true });
    listed = [{ ...releasing, state: "released", writing: false, labels: "applied" }];
    return route.fulfill({ json: { project: releasing } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
    repo: "acme/watchtower", database: "watch", state: "ok", view, enroll: ENROLLED } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project()] } }));
  await page.route("**/api/projects/p-0123456789ab/handoff", (route) => {
    posted.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: project({ agent: "claude", labels: "pending", writing: true }) } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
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

test("after a hand-off the card says the fleet starts now, not at its next pass (vap-4l0m)", async ({ page }) => {
  let scan = "starting";
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project({
    scan, run: { state: "between-runs", usage_wait_until: null, needs_owner: 0 } })] } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const run = page.getByTestId("project").getByTestId("project-run");
  await expect(run).toHaveText("Starting now: the fleet is scanning for work");
  scan = "queued";
  await expect(run).toHaveText("Starting soon: queued behind the scan already running");
  scan = "";  // the scan ended; the card says what the fleet left
  await expect(run).toContainText("Between runs: no agent working now");
});

test("one bead of a running project is given to another agent from its graph box", async ({ page }) => {
  const posted: { url: string; body: unknown }[] = [];
  const ready = bead("w-1.4", "ready");
  let pinned = false;
  const view = () => ({ ...VIEW, beads: [...VIEW.beads, pinned ? { ...ready, labels: ["agent:local"], agent: "local" } : ready] });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: view(), enroll: ENROLLED } }));
  const running = project({ epics: ["w-1"], agent: "claude", run: { state: "running", usage_wait_until: null, needs_owner: 1 } });
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [running] } }));
  await page.route("**/api/projects/p-0123456789ab/beads/**", (route) => {
    posted.push({ url: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
    pinned = (route.request().postDataJSON() as { agent: string | null }).agent !== null;
    return route.fulfill({ json: { project: { ...running, bead_pins: pinned ? { "w-1.4": "local" } : {} },
      bead: "w-1.4", agent: pinned ? "local" : null, before: pinned ? null : "local" } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const lane = page.getByTestId("epic-lane");
  // Running, done and owner-held beads keep their agent; only open, unclaimed work can be given.
  await expect(lane.locator('[data-bead-id="w-1.2"]').getByRole("button", { name: /^Choose the agent/ })).toHaveCount(0);
  await expect(lane.locator('[data-bead-id="w-1.1"]').getByRole("button", { name: /^Choose the agent/ })).toHaveCount(0);
  await lane.locator('[data-bead-id="w-1.4"]').click();
  const panel = page.getByTestId("bead-agent");
  await expect(panel).toContainText("Only this bead changes");
  await panel.getByLabel("Agent for w-1.4").selectOption("local");
  await panel.getByRole("button", { name: "Give it to this agent" }).click();
  await expect.poll(() => posted).toEqual([{ url: "/api/projects/p-0123456789ab/beads/w-1.4/agent", body: { agent: "local" } }]);
  await expect(panel).toHaveCount(0);
  await expect(lane.locator('[data-bead-id="w-1.4"]')).toContainText("· Forge");
  // Back on the epic's agent: the bead's own pin comes off.
  await lane.locator('[data-bead-id="w-1.4"]').getByRole("button", { name: "Choose the agent for w-1.4" }).click();
  await page.getByTestId("bead-agent").getByRole("button", { name: /^Back to/ }).click();
  await expect.poll(() => posted.length).toBe(2);
  expect(posted[1].body).toEqual({ agent: null });
});

test("a bead the fleet gave up on is tried again on the agent chosen for it", async ({ page }) => {
  const posted: unknown[] = [];
  const failed = bead("w-1.4", "failed", { labels: ["fleet:failed", "human"] });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: { ...VIEW, beads: [...VIEW.beads, failed] }, enroll: ENROLLED } }));
  const running = project({ epics: ["w-1"], agent: "claude", run: { state: "running", usage_wait_until: null, needs_owner: 1 } });
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [running] } }));
  await page.route("**/api/projects/p-0123456789ab/beads/**", (route) => {
    posted.push(route.request().postDataJSON());
    return route.fulfill({ json: { project: { ...running, bead_pins: { "w-1.4": "local" } },
      bead: "w-1.4", agent: "local", before: null, retried: true } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByTestId("epic-lane").locator('[data-bead-id="w-1.4"]').click();
  const panel = page.getByTestId("bead-agent");
  await expect(panel.getByTestId("bead-retry")).toContainText("tries it again there");
  await panel.getByLabel("Agent for w-1.4").selectOption("local");
  await panel.getByRole("button", { name: "Try it again on this agent" }).click();
  await expect.poll(() => posted).toEqual([{ agent: "local" }]);
});

test("starting a project past the usage gate is confirmed first", async ({ page }) => {
  const posted: unknown[] = [];
  page.on("dialog", (dialog) => void dialog.dismiss());
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { projects: [] } });
    posted.push(route.request().postDataJSON());
    return route.fulfill({ status: 500, json: { error: "unexpected" } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "New project" }).click();
  const form = page.getByTestId("start-project");
  await form.getByLabel("Epic w-2").check();
  await form.getByLabel("Usage gate").selectOption("on");
  await form.getByRole("button", { name: "Start" }).click();
  await expect(form).toBeVisible();
  expect(posted).toEqual([]);
});


test("a concept is planned in a chat, and the breakdown is previewed as a bead graph", async ({ page }) => {
  const at = "2026-11-02T18:00:00+00:00";
  const planned = project({ id: "p-0000000000aa", epics: [], agent: "claude", past_gate: "inherit", needs_approval: true,
    source: "concept", state: "planning", labels: "pending", run: null, brief: "A calculator with a CLI", spec: "",
    breakdown: null, planning_thread: "d-000000000001",
    planning: { thread_id: "d-000000000001", state: "planning", reason: "", resume_at: "", messages: [] } });
  const BREAKDOWN = { summary: "One core epic", questions: ["Which shell?"], epics: [{ key: "core", title: "Calculator core",
    description: "Arithmetic and parsing", children: [
      { key: "lex", title: "Lexer", description: "Tokens", acceptance: "tests pass", priority: 1, depends_on: [] },
      { key: "parse", title: "Parser", description: "Trees", acceptance: "tests pass", priority: 2, depends_on: ["lex"] }] }] };
  let listed: Record<string, unknown>[] = [];
  const posted: Record<string, unknown>[] = [];
  const replies: unknown[] = [];
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: listed } }));
  await page.route("**/api/projects/plan", (route) => {
    posted.push(route.request().postDataJSON());
    // The planner's first turn finishes before the next read: it asks a question and proposes a breakdown.
    listed = [{ ...planned, breakdown: BREAKDOWN, spec: "# Calculator", planning: { ...planned.planning as object,
      state: "planned", reason: "the planner has questions for you",
      messages: [{ role: "planner", turn: 1, at, summary: "One core epic", questions: ["Which shell?"], note: "" }] } }];
    return route.fulfill({ status: 201, json: { project: planned } });
  });
  await page.route("**/api/projects/p-0000000000aa/messages", (route) => {
    replies.push(route.request().postDataJSON());
    const row = { ...listed[0], planning: { ...(listed[0].planning as object), state: "queued", reason: "the owner replied",
      messages: [...((listed[0].planning as { messages: unknown[] }).messages), { role: "owner", text: "bash", at }] } };
    listed = [row];
    return route.fulfill({ status: 202, json: { project: row } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "New project" }).click();
  const form = page.getByTestId("start-project");
  await form.getByRole("radio", { name: "Spec or concept" }).check();
  await expect(form.getByLabel("Epic w-2")).toHaveCount(0);
  await expect(form.getByLabel("Wait for plan approval")).toBeChecked();
  await form.getByLabel("Your concept").fill("A calculator with a CLI");
  await form.getByLabel("Agent").selectOption("claude");
  await form.getByRole("button", { name: "Start planning" }).click();
  await expect(form).toHaveCount(0);
  expect(posted).toEqual([{ repo: "acme/watchtower", agent: "claude", kind: "concept", text: "A calculator with a CLI",
    past_usage_gate: "inherit", approval: true }]);
  const planning = page.getByTestId("planning");
  await expect(planning.getByTestId("planning-state")).toContainText("the agent is working");
  // The next read of the list shows the finished turn: the question, the spec and the breakdown.
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(planning.getByTestId("planning-questions")).toContainText("Which shell?");
  await expect(planning.getByTestId("planning-state")).toContainText("waiting on you");
  await expect(planning.getByTestId("planning-spec")).toContainText("The spec it wrote");
  const epic = planning.getByTestId("breakdown-epic");
  await expect(epic).toContainText("Calculator core");
  await expect(epic.getByTestId("bead-node")).toHaveCount(2);
  await expect(epic.locator('[data-bead-id="parse"]')).toHaveAttribute("data-state", "planned");
  await expect(epic.getByTestId("bead-edge")).toHaveCount(1);
  await expect(page.getByTestId("epic-lane")).toHaveCount(0);  // a plan, not the repository's epics
  await expect(page.getByTestId("project").getByLabel("Hand off p-0000000000aa")).toHaveCount(0);
  await planning.getByLabel("Reply to the planner").fill("bash");
  await planning.getByRole("button", { name: "Send" }).click();
  expect(replies).toEqual([{ text: "bash" }]);
  await expect(planning.locator('[data-role="owner"]')).toHaveText("bash");
  await expect(planning.getByTestId("planning-state")).toContainText("the agent is working");
});

test("a planned breakdown is created as beads, then approved or revised", async ({ page }) => {
  const at = "2026-11-02T18:00:00+00:00";
  const BREAKDOWN = { summary: "One core epic", questions: [], epics: [{ key: "core", title: "Calculator core",
    description: "Arithmetic", children: [
      { key: "lex", title: "Lexer", description: "Tokens", acceptance: "tests pass", priority: 1, depends_on: [] },
      { key: "parse", title: "Parser", description: "Trees", acceptance: "tests pass", priority: 2, depends_on: ["lex"] }] }] };
  const chat = { thread_id: "d-000000000001", state: "planned", reason: "breakdown ready", resume_at: "",
    messages: [{ role: "planner", turn: 1, at, summary: "One core epic", questions: [], note: "" }] };
  const base = project({ id: "p-0000000000bb", epics: [], agent: "claude", past_gate: "inherit", needs_approval: true,
    source: "spec", state: "planning", labels: "pending", run: null, brief: "A calculator", breakdown: BREAKDOWN,
    planning_thread: "d-000000000001", planning: chat, plan_beads: {}, plan_kept: [] });
  const written = { core: "w-9", lex: "w-9.1", parse: "w-9.2" };
  let listed: Record<string, unknown>[] = [base];
  const calls: string[] = [];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.accept(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: listed } }));
  await page.route(/\/api\/projects\/p-0000000000bb\/(create-beads|approve|revise)$/, (route) => {
    const action = new URL(route.request().url()).pathname.split("/").pop()!;
    calls.push(`${action} ${route.request().postData()}`);
    const next = action === "create-beads"
      ? { ...base, state: "creating", writing: true, labels: "pending" }
      : action === "approve" ? { ...base, state: "active", approved: true, epics: ["w-9"], plan_beads: written, writing: true }
      : { ...base, plan_beads: written, planning: { ...chat, state: "queued" } };
    // Each write finishes before the next read of the list.
    listed = [action === "create-beads" ? { ...base, state: "awaiting-approval", labels: "applied", epics: ["w-9"],
      plan_beads: written, plan_pending: true } : { ...next, writing: false }];
    return route.fulfill({ status: action === "create-beads" ? 202 : 200, json: { project: next } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.getByRole("button", { name: "Open the plan" }).click();
  const planning = page.getByTestId("planning");
  await planning.getByRole("button", { name: "Create beads" }).click();
  expect(calls).toEqual(["create-beads {}"]);
  expect(asked[0]).toContain("as 3 beads in watch");
  expect(asked[0]).toContain("wait for your approval");
  await expect(page.getByTestId("project-writing")).toContainText("Writing the plan's beads");
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByTestId("project-run")).toHaveText("Beads created: waiting for your approval");
  const approval = planning.getByTestId("plan-approval");
  await expect(approval).toContainText("3 beads are written, labelled plan:pending");
  await expect(planning.getByRole("button", { name: "Send" })).toHaveCount(0);  // the chat waits for a revise
  // Revise with a note: back to the chat, which reads it next turn.
  await planning.getByLabel("Reply to the planner").fill("split the parser");
  await approval.getByRole("button", { name: "Revise" }).click();
  expect(calls[1]).toBe('revise {"text":"split the parser"}');
  await expect(page.getByTestId("project-run")).toContainText("Planning");
  await expect(planning.getByRole("button", { name: "Update the beads" })).toBeDisabled();  // its turn is running
  // Back to awaiting approval, then approved.
  listed = [{ ...base, state: "awaiting-approval", labels: "applied", epics: ["w-9"], plan_beads: written,
    plan_kept: [{ key: "old", id: "w-9.4", why: "it is claimed by fleet", epic: false }] }];
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(planning.getByTestId("plan-kept")).toContainText("w-9.4 (old): it is claimed by fleet");
  await planning.getByRole("button", { name: "Approve the plan" }).click();
  expect(calls[2]).toBe("approve {}");
  await expect(page.getByTestId("planning")).toHaveCount(0);
  await expect(page.getByTestId("project").locator(".font-mono").first()).toHaveText("w-9");
});

test("releasing a plan whose first write began says its beads are closed", async ({ page }) => {
  const rows = [project({ id: "p-0000000000cc", epics: [], agent: "claude", source: "concept", state: "planning",
    labels: "pending", run: null, plan_beads: {}, plan_pending: true, approved: false, planning: null }),
  project({ id: "p-0000000000dd", epics: [], agent: "claude", source: "concept", state: "releasing",
    labels: "pending", run: null, plan_beads: {}, plan_pending: true, approved: true, planning: null })];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.dismiss(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: TWO_EPICS, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: rows } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const cards = page.getByTestId("project");
  await expect(cards.nth(1).getByTestId("project-run")).toHaveText("Releasing: closing the plan's beads");
  await cards.nth(0).getByRole("button", { name: "Release project" }).click();
  expect(asked[0]).toContain("closed as dropped");
});

test("beads waiting for approval outside any plan are approved or dismissed", async ({ page }) => {
  const theme = (id: string, title: string) => ({ id, title, priority: 3, status: "open", issue_type: "task",
    labels: ["review-theme", "plan:pending"] });
  let pending = [theme("w-7", "Wrap long lines"), theme("w-8", "Name magic numbers"), theme("w-9", "Flaky retry")];
  const calls: string[] = [];
  const asked: string[] = [];
  page.on("dialog", (dialog) => { asked.push(dialog.message()); void dialog.accept(); });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: { ...VIEW, pending_approval: pending },
    enroll: { prefix: "watchtower", database: "watch", command: "beads-enroll watchtower", fleet_json: { beads: { database: "watch" } } } } }));
  await page.route(/\/api\/projects\/pending\/(approve|dismiss)$/, (route) => {
    const action = route.request().url().endsWith("approve") ? "approve" : "dismiss";
    const body = route.request().postDataJSON() as { repo: string; bead: string };
    calls.push(`${action} ${body.repo} ${body.bead}`);
    if (body.bead === "w-9") return route.fulfill({ status: 502, json: { error: "bd failed: server unreachable" } });
    pending = pending.filter((b) => b.id !== body.bead);
    return route.fulfill({ json: { bead: body.bead, state: action === "approve" ? "approved" : "dismissed" } });
  });
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const list = page.getByTestId("pending-approval");
  await expect(list.getByRole("heading")).toHaveText("Waiting for approval (3)");
  await expect(list).toContainText("Wrap long lines");
  await expect(list).toContainText("review-theme");
  await list.getByRole("button", { name: "Approve w-7" }).click();
  await expect(list.getByRole("heading")).toHaveText("Waiting for approval (2)");
  expect(asked).toEqual([]);  // approving needs no confirm
  await list.getByRole("button", { name: "Dismiss w-8" }).click();
  expect(asked[0]).toContain("closes w-8");
  await expect(list.getByRole("heading")).toHaveText("Waiting for approval (1)");
  // A beads server error is said on the list; the bead stays.
  await list.getByRole("button", { name: "Approve w-9" }).click();
  await expect(list.getByRole("alert")).toHaveText("bd failed: server unreachable");
  await expect(list).toContainText("Flaky retry");
  expect(calls).toEqual(["approve acme/watchtower w-7", "dismiss acme/watchtower w-8", "approve acme/watchtower w-9"]);
});

test("no list is drawn when nothing waits for approval", async ({ page }) => {
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: { ...VIEW, pending_approval: [] },
    enroll: { prefix: "watchtower", database: "watch", command: null, fleet_json: null } } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-state")).toContainText("Running");
  await expect(page.getByTestId("pending-approval")).toHaveCount(0);
});

test("a bead under a blocked epic says what holds it", async ({ page }) => {
  // vap-aab2: bd ready keeps work under a blocked epic blocked; the box names the epic and its blocker.
  const held = bead("w-1.4", "blocked", { blocked_by: ["w-0"], blocked_via: "w-1" });
  const own = bead("w-1.5", "blocked", { blocked_by: ["w-1.4"], blocked_via: null });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok", view: { ...VIEW, beads: [...VIEW.beads, held, own] },
    enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [] } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const lane = page.getByTestId("epic-lane");
  await expect(lane.locator('[data-bead-id="w-1.4"]')).toContainText("blocked: w-1 waits on w-0");
  await expect(lane.locator('[data-bead-id="w-1.5"]')).toContainText("blocked by w-1.4");
});

test("a finished project shows its epics under Finished, not an empty page (vap-kik1)", async ({ page }) => {
  const done = (id: string) => bead(id, "done", { parent: "a-1", epic: "a-1", agent: "codex" });
  const view = {
    state: "finished", usage_wait_until: null, agents: [], epics: [], beads: [], needs_owner: [], assumptions: [],
    finished: [{ id: "a-1", title: "Milestone 3", priority: 1, agent: "codex", team: null, state: "finished",
      usage_wait_until: null, agents: ["codex"], closed: true, closed_at: "2026-11-08T07:00:00Z",
      close_reason: "Merged in PR #50", counts: { total: 2, done: 2, in_progress: 0, needs_owner: 0 } }],
    finished_beads: [{ ...done("a-1"), issue_type: "epic", parent: null }, done("a-1.1"), done("a-1.2")],
    totals: { closed: 2, deferred: 1, open: 0 }, complete: true,
  };
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/allstotle", database: "all", state: "ok", view, enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [project({
    repo: "acme/allstotle", epics: ["a-1"], labels: "partial", labels_failed: [{ epic: "a-1", error: "a-1 is closed" }],
    run: { state: "finished", usage_wait_until: null, needs_owner: 0 } })] } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/allstotle");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByTestId("project-complete")).toContainText("Project complete. 2 beads closed, 1 deferred.");
  await expect(page.getByText("No open epics")).toHaveCount(0);
  await expect(page.getByTestId("project-labels")).toHaveCount(0);  // a closed epic needs no labels
  const lane = page.getByTestId("finished-epics").getByTestId("epic-lane");
  await expect(lane.getByTestId("epic-finished")).toContainText("finished 2026-11-08 · Merged in PR #50");
  await expect(lane.getByTestId("bead-node")).toHaveCount(2);
});

test("bead boxes link their pull requests and say merged, and the epic links the review pull request (vap-iriw)", async ({ page }) => {
  const url = (n: number) => `https://repo.example/acme/watchtower/pulls/${n}`;
  const merged = bead("w-1.4", "done", { pull: { number: 4, url: url(4), state: "merged", merged_at: "2026-11-08T15:00:00Z" } });
  const ci = bead("w-1.5", "between-runs", { pull: { number: 5, url: url(5), state: "ci", merged_at: null } });
  await page.route("**/api/projects/repo**", (route) => route.fulfill({ json: {
    repo: "acme/watchtower", database: "watch", state: "ok",
    view: { ...VIEW, beads: [...VIEW.beads, merged, ci], integration_pull: { number: 9, url: url(9) } },
    enroll: ENROLLED } }));
  await page.route(/\/api\/projects(\?.*)?$/, (route) => route.fulfill({ json: { projects: [] } }));
  await openProjects(page);
  await page.getByLabel("Repository").fill("acme/watchtower");
  await page.getByRole("button", { name: "Open", exact: true }).click();
  const lane = page.getByTestId("epic-lane");
  const done = lane.locator('[data-bead-id="w-1.4"]').getByTestId("bead-pull");
  await expect(done).toHaveAttribute("href", url(4));
  await expect(done).toHaveAttribute("data-pull-state", "merged");
  await expect(done).toContainText("#4 merged");
  await expect(lane.locator('[data-bead-id="w-1.5"]').getByTestId("bead-pull")).toHaveText("#5 CI running");
  await expect(lane.locator('[data-bead-id="w-1.1"]').getByTestId("bead-pull")).toHaveCount(0);
  await expect(lane.getByTestId("integration-pull")).toHaveAttribute("href", url(9));
  await expect(lane.getByTestId("integration-pull")).toHaveText("Review pull request #9");
});
