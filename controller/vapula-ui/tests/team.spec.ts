import { expect, fetchFromNode, test, type Page } from "./fixtures";

// A known default team of live direct agents, whatever earlier specs saved.
const TEAM = { lead: "frontier", builders: ["local"], piece_reviewer: "local", final_reviewer: "frontier", max_parallel: 1 };
// The default team before this file first set TEAM; afterAll puts it back for the specs that follow.
let original: { team: unknown } | null = null;

async function openTeamJobs(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  const projectsBtn = page.getByRole("button", { name: "Projects" });
  await expect(projectsBtn).toBeVisible();  // signed in: the settings calls below carry the session
  const { status, before } = await page.evaluate(async (team) => {
    const { settings } = await (await fetch("/api/settings")).json();
    const res = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: { ...settings, team }, version: settings.version }) });
    return { status: res.status, before: settings.team };
  }, TEAM);
  expect(status).toBe(200);
  original ??= { team: before };
  await projectsBtn.click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
}

test.afterAll(async ({ browser }) => {
  if (!original) return;
  const page = await browser.newPage();
  await fetchFromNode(page.context());
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: "Projects" })).toBeVisible();
  expect(await page.evaluate(async (team) => {
    const { settings } = await (await fetch("/api/settings")).json();
    return (await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: { ...settings, team }, version: settings.version }) })).status;
  }, original.team)).toBe(200);
  await page.close();
});

test("a team job starts from the Team jobs list", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ matches: ["acme/agent-integration-lab"], create_target: null }),
  }));
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Add a lobby");
  await page.getByLabel("Find main repository").fill("agent-integration-lab");
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "New team job" }).getByText("acme/agent-integration-lab", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByTestId("task-map")).toBeVisible();
  await page.getByRole("button", { name: "Back to team jobs" }).click();
  await page.getByRole("button", { name: /Add a lobby/ }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
});

test("a prompt alone starts a job that will create its own repository", async ({ page }) => {
  let sent: { instruction?: string; repos?: string[] } = {};
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/threads") {
      sent = request.postDataJSON();
    }
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Build acmeorg-status");
  await expect(page.getByText(/Leave this blank to create a private repository/)).toBeVisible();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Build acmeorg-status/ })).toBeVisible();
  expect(sent.instruction).toBe("Build acmeorg-status");
  expect(sent.repos).toEqual([]);
});

test("a team job sends specs and shows skipped files before opening", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ matches: ["acme/agent-integration-lab"], create_target: null }),
  }));
  let sent: { spec_uploads?: { name: string; content_b64: string }[] } = {};
  await page.route("**/api/threads", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    sent = route.request().postDataJSON();
    await route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({
      thread: { id: "j-upload", kind: "team", repo: "acme/agent-integration-lab",
        instruction: "Build from specs", state: "queued" },
      spec_upload_note: "Skipped 1 non-text file: image.png",
    }) });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Build from specs");
  await page.getByLabel("Find main repository").fill("agent-integration-lab");
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await page.getByLabel("Specifications (optional)").setInputFiles({
    name: "brief.md", mimeType: "text/markdown", buffer: Buffer.from("# Brief\n"),
  });
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByText("Skipped 1 non-text file: image.png")).toBeVisible();
  expect(sent.spec_uploads).toEqual([{ name: "brief.md", content_b64: Buffer.from("# Brief\n").toString("base64") }]);
  await expect(page.getByRole("button", { name: "Open team job" })).toBeVisible();
});

test("team job list shows and clears a builder usage wait", async ({ page }) => {
  let waiting = true;
  await page.route("**/api/threads?kind=team", async (route) => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify({ threads: [{
      id: "j-gated", kind: "team", repo: "o/r", instruction: "Build the gated job",
      state: "running", reason: waiting ? "waiting for builders: claude weekly usage 85% (gate 70%)" : "",
      updated_at: new Date().toISOString(), pieces_total: 1, pieces_merged: 0,
    }] }),
  }));
  await openTeamJobs(page);
  const job = page.getByRole("button", { name: /Build the gated job/ });
  await expect(job).toContainText("waiting for builders: claude weekly usage 85% (gate 70%)");
  waiting = false;
  await page.reload();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await expect(page.getByRole("button", { name: /Build the gated job/ })).not.toContainText("waiting for builders");
});

test("the owner can stop a team job", async ({ page }) => {
  await openTeamJobs(page);
  expect(await page.evaluate(async () => (await fetch("/api/threads", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: "team", instruction: "Stop this team job", repos: ["o/r"] }),
  })).status)).toBe(201);
  await page.reload();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Stop this team job/ }).click();
  await page.getByRole("button", { name: "Stop job" }).click();
  await expect(page.getByTestId("state")).toHaveText("stopped");
  await expect(page.getByRole("button", { name: "Stop job" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
});

test("a finished team job can be deleted, an open one cannot", async ({ page }) => {
  await openTeamJobs(page);
  expect(await page.evaluate(async () => (await fetch("/api/threads", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: "team", instruction: "Delete this team job", repos: ["o/r"] }),
  })).status)).toBe(201);
  await page.reload();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Delete this team job/ }).click();
  await expect(page.getByRole("button", { name: "Stop job" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Delete job" })).toHaveCount(0);
  await page.getByRole("button", { name: "Stop job" }).click();
  await expect(page.getByTestId("state")).toHaveText("stopped");
  let message = "";
  page.once("dialog", (dialog) => { message = dialog.message(); dialog.accept(); });
  await page.getByRole("button", { name: "Delete job" }).click();
  await expect(page.getByRole("button", { name: /Delete this team job/ })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Team jobs" })).toBeVisible();
  expect(message).toContain("pull requests will remain");
});

test("a slow team delete shows progress, and one already done elsewhere counts as deleted", async ({ page }) => {
  await openTeamJobs(page);
  expect(await page.evaluate(async () => {
    const created = await (await fetch("/api/threads", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "team", instruction: "Slow delete job", repos: ["o/r"] }),
    })).json();
    return (await fetch(`/api/threads/${created.thread.id}/stop`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })).status;
  })).toBe(200);
  await page.reload();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Slow delete job/ }).click();
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  // Another tab's delete won: this one finds the job gone.
  await page.route(/\/api\/threads\/[^/]+$/, async (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    await held;
    await route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ error: "no such thread" }) });
  });
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Delete job" }).click();
  await expect(page.getByRole("button", { name: "Delete job" })).toHaveText("Deleting…");
  await expect(page.getByRole("button", { name: "Delete job" })).toBeDisabled();
  release();
  await expect(page.getByRole("heading", { name: "Team jobs" })).toBeVisible();
  await expect(page.getByText("no such thread")).toHaveCount(0);
});

test("epic map distinguishes a stale approval from whole-job review gaps", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: /Seeded epic review/ }).click();
  await expect(page.getByRole("region", { name: "Epic sequence" }).getByText("review stale")).toBeVisible();
  await expect(page.getByText("Gaps: missing docs")).toBeVisible();
  await expect(page.getByRole("region", { name: "Selected epic: First epic" }).getByText("approved")).toHaveCount(0);
});

test("repository lookup adds each named repo without a history list", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => {
    const name = new URL(route.request().url()).searchParams.get("q");
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ matches: [`acme/${name}`], create_target: null }) });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await expect(dialog.getByText("fleet/calc", { exact: true })).toBeHidden();
  await dialog.getByLabel("Find main repository").fill("team-lab-docs");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Remove acme/team-lab-docs" })).toBeVisible();
  await expect(dialog.getByText("Main", { exact: true })).toBeVisible();
  await dialog.getByLabel("Find another repository").fill("team-lab-cli");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Remove acme/team-lab-cli" })).toBeVisible();
  await expect(dialog.getByText("Additional", { exact: true })).toBeVisible();
});

test("no match asks before creating a private repository", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ matches: [], create_target: "fleet/new-docs" }),
  }));
  let creations = 0;
  await page.route("**/api/repositories", async (route) => {
    creations++;
    expect(route.request().postDataJSON()).toEqual({ name: "new-docs" });
    await route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({ repo: "fleet/new-docs" }) });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByLabel("Find main repository").fill("new-docs");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByText(/Create private fleet\/new-docs/)).toBeVisible();
  expect(creations).toBe(0);
  await dialog.getByRole("button", { name: "Create repository" }).click();
  await expect(dialog.getByRole("button", { name: "Remove fleet/new-docs" })).toBeVisible();
  expect(creations).toBe(1);
});

test("matching names in two owners require a choice", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ matches: ["fleet/team-lab-docs", "acme/team-lab-docs"], create_target: null }),
  }));
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByLabel("Find main repository").fill("team-lab-docs");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("group", { name: "Matching repositories" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Create repository" })).toHaveCount(0);
  await dialog.getByRole("group", { name: "Matching repositories" }).getByRole("button", { name: "acme/team-lab-docs" }).click();
  await expect(dialog.getByRole("button", { name: "Remove acme/team-lab-docs" })).toBeVisible();
  await expect(dialog.getByText("fleet/team-lab-docs", { exact: true })).toHaveCount(0);
});

test("removing a repo during lookup keeps it removed and blocks Start", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/repositories/resolve?*", async (route) => {
    const name = new URL(route.request().url()).searchParams.get("q");
    if (name === "second") await pending;
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ matches: [`acme/${name}`], create_target: null }) });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByLabel("Find main repository").fill("first");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Remove acme/first" })).toBeVisible();
  await dialog.getByLabel("Find another repository").fill("second");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Start" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Remove acme/first" }).click();
  release();
  await expect(dialog.getByRole("button", { name: "Remove acme/second" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Remove acme/first" })).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Start" })).toBeEnabled();
});

test("creation completes before the team job can start", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ matches: [], create_target: "fleet/new-docs" }),
  }));
  await page.route("**/api/repositories", async (route) => {
    await pending;
    await route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({ repo: "fleet/new-docs" }) });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByLabel("Find main repository").fill("new-docs");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await dialog.getByRole("button", { name: "Create repository" }).click();
  await expect(dialog.getByRole("button", { name: "Start" })).toBeDisabled();
  release();
  await expect(dialog.getByRole("button", { name: "Remove fleet/new-docs" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Start" })).toBeEnabled();
});

test("Change team waits for a repository lookup before Save", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/repositories/resolve?*", async (route) => {
    await pending;
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ matches: ["o/extra"], create_target: null }) });
  });
  await openTeamJobs(page);
  expect(await page.evaluate(async () => (await fetch("/api/threads", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: "team", instruction: "Repository lookup change test", repos: ["o/r"] }),
  })).status)).toBe(201);
  await page.reload();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Repository lookup change test/ }).click();
  await page.getByRole("button", { name: "Change team" }).click();
  const dialog = page.getByRole("dialog", { name: "Change team" });
  await dialog.getByLabel("Find another repository").fill("extra");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Save team" })).toBeDisabled();
  release();
  await expect(dialog.getByRole("button", { name: "Remove o/extra" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Save team" })).toBeEnabled();
  await dialog.getByRole("button", { name: "Save team" }).click();
  await expect(dialog).toBeHidden();
});

test("a dismissed Change team lookup cannot alter a reopened dialog", async ({ page }) => {
  let releaseA!: () => void;
  let releaseB!: () => void;
  const pendingA = new Promise<void>((resolve) => { releaseA = resolve; });
  const pendingB = new Promise<void>((resolve) => { releaseB = resolve; });
  await page.route("**/api/repositories/resolve?*", async (route) => {
    const name = new URL(route.request().url()).searchParams.get("q");
    await (name === "old" ? pendingA : pendingB);
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ matches: [`o/${name}`], create_target: null }) });
  });
  await openJob(page, /Keep the old team/);
  await page.getByRole("button", { name: "Change team" }).click();
  const dialog = page.getByRole("dialog", { name: "Change team" });
  await dialog.getByLabel("Find another repository").fill("old");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Save team" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Close change team" }).click();
  await expect(dialog).toBeHidden();
  await page.getByRole("button", { name: "Change team" }).click();
  await dialog.getByLabel("Find another repository").fill("new");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  const answeredA = page.waitForResponse((r) => r.url().includes("/api/repositories/resolve?q=old"));
  releaseA();
  await answeredA;
  await expect(dialog.getByRole("button", { name: "Remove o/old" })).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Save team" })).toBeDisabled();
  const answeredB = page.waitForResponse((r) => r.url().includes("/api/repositories/resolve?q=new"));
  releaseB();
  await answeredB;
  await expect(dialog.getByRole("button", { name: "Remove o/new" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Save team" })).toBeEnabled();
});

test("repository search failure does not offer creation", async ({ page }) => {
  await page.route("**/api/repositories/resolve?*", async (route) => route.fulfill({
    status: 502, contentType: "application/json", body: JSON.stringify({ error: "Could not search Gitea repositories. Try again." }),
  }));
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByLabel("Find main repository").fill("new-docs");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Could not search Gitea repositories");
  await expect(dialog.getByRole("button", { name: "Create repository" })).toHaveCount(0);
});

test("a field error from the server shows under its field", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("x");
  await page.route("**/api/threads", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    await route.fulfill({ status: 400, json: { error: "Repository unavailable.", field: "repos" } });
  });
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByTestId("error-repos")).toHaveText("Repository unavailable.");
  // A second Start clears the last refusal while it waits for the server's answer.
  let answer!: () => void;
  await page.route("**/api/threads", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    await new Promise<void>((resolve) => { answer = resolve; });
    await route.fulfill({ status: 400, json: { error: "Repository unavailable.", field: "repos" } });
  });
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("button", { name: "Starting…" })).toBeVisible();
  await expect(page.getByTestId("error-repos")).toHaveCount(0);
  answer();
  await expect(page.getByTestId("error-repos")).toBeVisible();
});

test("each team job shows how many of its pieces have merged", async ({ page }) => {
  await openTeamJobs(page);
  await expect(page.getByRole("button", { name: /Seeded team job/ })).toContainText("1/2 pieces merged");
});

// The persona names the settings migration gave the seeded agents, by id.
async function agentNames(page: Page): Promise<Record<string, string>> {
  return page.evaluate(async () => Object.fromEntries(
    ((await (await fetch("/api/contacts")).json()) as { id: string; name: string }[]).map((c) => [c.id, c.name])));
}

async function openJob(page: Page, name: RegExp = /Add co-op mode/) {
  await openTeamJobs(page);
  await page.getByRole("button", { name }).click();
}

test("a team job API link opens the selected job after login", async ({ page }) => {
  await openTeamJobs(page);
  const id = await page.evaluate(async () => {
    const { threads } = await (await fetch("/api/threads?kind=team")).json();
    return threads.find((thread: { instruction: string }) => thread.instruction.startsWith("Add co-op mode"))?.id;
  });
  expect(id).toBeTruthy();
  await page.context().clearCookies();
  await page.goto(`/?pane=team&thread=${encodeURIComponent(id)}`);
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: /Add co-op mode/ })).toBeVisible();
  await expect(page.getByTestId("task-map")).toBeVisible();
  await page.getByRole("button", { name: "Back to team jobs" }).click();
  await expect(page.getByRole("button", { name: /Add co-op mode/ })).toBeVisible();
});

test("the graph shows every piece and its dependency", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("button", { name: "Netcode, merged" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Lobby, building" })).toBeVisible();
  // Lead to Netcode, Netcode to Lobby, Lobby to the final review.
  await expect(page.getByTestId("piece-edge")).toHaveCount(3);
  await expect(page.getByRole("link", { name: /Netcode · PR #7/ })).toHaveAttribute("href", "https://g/o/r/pulls/7");
});

test("task map and chat each get the main viewport and keep the selected piece", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await openJob(page);
  const map = page.getByTestId("task-map");
  await expect(map).toBeVisible();
  expect((await map.boundingBox())!.height).toBeGreaterThan(400);
  const bounds = (await map.boundingBox())!;
  for (const node of [page.getByRole("button", { name: /^Lead, / }),
    page.getByRole("button", { name: "Netcode, merged" }),
    page.getByRole("button", { name: "Lobby, building" }), page.getByTestId("final-review-node")]) {
    const box = (await node.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(bounds.x);
    expect(box.x + box.width).toBeLessThanOrEqual(Math.min(bounds.x + bounds.width, 1280));
  }
  expect(await map.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  await expect(page.getByRole("textbox", { name: "Message" })).toHaveCount(0);
  await page.getByRole("button", { name: "Lobby, building" }).click();
  await page.getByRole("button", { name: "View Lobby activity" }).click();
  await expect(map).toHaveCount(0);
  await expect(page.getByTestId("piece-filter")).toHaveText(/Showing Lobby only/);
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  await page.getByRole("button", { name: "Task map" }).click();
  await expect(page.getByRole("button", { name: "Lobby, building" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Back to team jobs" }).click();
  await expect(page.getByRole("button", { name: /Add co-op mode/ })).toBeVisible();
  await page.getByRole("button", { name: /Build the arcade/ }).click();
  await expect(page.getByTestId("task-map")).toBeVisible();
});

test("piece boxes sit dark on the app's dark surface, with light text", async ({ page }) => {
  await openJob(page);
  // Mean RGB of each fill, painted to a canvas so any CSS color syntax (oklch, hex) compares.
  const light = await page.getByRole("button", { name: "Netcode, merged" }).evaluate((g) => {
    const mean = (color: string) => {
      const paint = document.createElement("canvas").getContext("2d")!;
      paint.fillStyle = color;
      paint.fillRect(0, 0, 1, 1);
      const [r, g, b] = paint.getImageData(0, 0, 1, 1).data;
      return (r + g + b) / 3;
    };
    const box = g.closest(".piece-box")!;
    return { box: mean(getComputedStyle(box).backgroundColor),
             text: mean(getComputedStyle(box.querySelector(".piece-title")!).color) };
  });
  expect(light.box).toBeLessThan(96);
  expect(light.text).toBeGreaterThan(160);
});

test("each piece graph's arrow marker has its own id", async ({ page }) => {
  await openJob(page);
  const ids = await page.getByRole("group", { name: "Pieces" }).evaluate((graph) => ({
    marker: graph.querySelector("marker")!.id,
    edge: graph.querySelector("[data-testid=piece-edge]")!.getAttribute("marker-end") }));
  expect(ids.marker).not.toBe("arrow");  // a bare id would collide with any other graph or SVG on the page
  expect(ids.edge).toBe(`url(#${ids.marker})`);
});

test("choosing a piece filters the timeline to it", async ({ page }) => {
  await openJob(page);
  const lobby = page.getByRole("button", { name: "Lobby, building" });
  await lobby.click();
  await expect(lobby).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.getByText("Writing the lobby screen")).toBeVisible();
  await expect(page.getByText("Two pieces: netcode first.")).toBeHidden();
  await page.getByRole("button", { name: "Task map" }).click();
  await lobby.click();
  await expect(lobby).toHaveAttribute("aria-pressed", "false");
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.getByText("Two pieces: netcode first.")).toBeVisible();
});

test("the graph flows from the lead through parallel pieces to the final review", async ({ page }) => {
  await openJob(page, /Build the arcade/);
  const name = await agentNames(page);
  const graph = page.getByRole("group", { name: "Pieces" });
  const lead = graph.getByRole("button", { name: `Lead, ${name.frontier}` });
  await expect(lead).toBeVisible();
  await expect(lead.getByRole("img", { name: `${name.frontier} avatar` })).toBeVisible();
  const final = graph.getByTestId("final-review-node");
  await expect(final).toContainText("Final review");
  await expect(final).toContainText(name.frontier);
  await expect(final).toContainText("gaps");
  // Lead to both roots, both into Cabinet, Cabinet to the final review.
  await expect(graph.getByTestId("piece-edge")).toHaveCount(5);
  const box = async (l: ReturnType<Page["locator"]>) => (await l.boundingBox())!;
  const [l, s, j, c, f] = await Promise.all([lead, graph.getByRole("button", { name: "Scoreboard, reviewing" }),
    graph.getByRole("button", { name: "Joystick, merged" }), graph.getByRole("button", { name: "Cabinet, pending" }),
    final].map(box));
  expect(l.x).toBeLessThan(s.x);
  expect(s.x).toBe(j.x);  // independent pieces side by side in one column, as parallel rows
  expect(s.y).not.toBe(j.y);
  expect(s.x).toBeLessThan(c.x);
  expect(c.x).toBeLessThan(f.x);
});

test("a team job with no pieces yet shows the lead and the final review", async ({ page }) => {
  await openJob(page, /Keep the old team/);
  const graph = page.getByRole("group", { name: "Pieces" });
  await expect(graph.getByRole("button", { name: /^Lead, / })).toBeVisible();
  await expect(graph.getByTestId("final-review-node")).toContainText("waiting");
  await expect(graph.getByTestId("piece-edge")).toHaveCount(1);
});

test("each piece shows who is on it, how long it has been in its state, and its PR", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-10-07T10:04:10Z") });
  await openJob(page, /Build the arcade/);
  const name = await agentNames(page);
  const scoreboard = page.getByRole("button", { name: "Scoreboard, reviewing" });
  // The agent its live review attempt runs as (a same-model swap): not round one's, not the team's piece
  // reviewer, and not a later attempt that failed to launch.
  await expect(scoreboard).toContainText(name.frontier);
  await expect(scoreboard).not.toContainText(name.codex);
  await expect(scoreboard).not.toContainText(name.claude);
  await expect(scoreboard).toHaveAttribute("title", /instead of Claude: same model as the builder/);
  await expect(scoreboard).toContainText("reviewing · 4m");
  await expect(page.getByRole("link", { name: "PR #12", exact: true })).toHaveAttribute("href", "https://g/o/r/pulls/12");
  await page.clock.fastForward("02:00");
  await expect(scoreboard).toContainText("reviewing · 6m");
});

test("each review round's events name the agent that ran that round", async ({ page }) => {
  await openJob(page, /Build the arcade/);
  const name = await agentNames(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  const row = (text: string) => page.locator("div.flex.items-start.gap-3", { hasText: text }).last();
  // Round two ran as a same-model swap; round one's events keep round one's agent.
  await expect(row("Round one: the font is wrong.")).toContainText(name.codex);
  await expect(row("Round one: the font is wrong.")).not.toContainText(name.frontier);
  await expect(row("Round two: checking the font fix.")).toContainText(name.frontier);
  await expect(row("Round two: checking the font fix.")).not.toContainText(name.codex);
});

test("a building piece names its builder", async ({ page }) => {
  await openJob(page);
  const name = await agentNames(page);
  await expect(page.getByRole("button", { name: "Lobby, building" })).toContainText(name.codex);
});

test("Show all, the Lead node and Esc each bring back the whole job", async ({ page }) => {
  await openJob(page);
  const lobby = page.getByRole("button", { name: "Lobby, building" });
  const lead = page.getByRole("button", { name: /^Lead, / });
  const bar = page.getByTestId("piece-filter");
  const whole = page.getByText("Two pieces: netcode first.");
  await expect(lead).toHaveAttribute("aria-pressed", "true");
  for (const clear of ["Show all", "Lead", "Escape"]) {
    await lobby.click();
    await page.getByRole("button", { name: "Chat", exact: true }).click();
    await expect(bar).toHaveText(/Showing Lobby only/);
    await expect(whole).toBeHidden();
    if (clear === "Show all") await bar.getByRole("button", { name: "Show all" }).click();
    else if (clear === "Lead") {
      await page.getByRole("button", { name: "Task map" }).click();
      await lead.click();
    }
    else await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Chat", exact: true }).click();
    await expect(bar, clear).toHaveCount(0);
    await page.getByRole("button", { name: "Task map" }).click();
    await expect(lead).toHaveAttribute("aria-pressed", "true");
    await page.getByRole("button", { name: "Chat", exact: true }).click();
    await expect(whole).toBeVisible();
    await page.getByRole("button", { name: "Task map" }).click();
  }
});

test("Escape in the composer or Change team dialog does not clear a piece filter", async ({ page }) => {
  await openJob(page);
  await page.getByRole("button", { name: "Lobby, building" }).click();
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  const bar = page.getByTestId("piece-filter");
  await expect(bar).toHaveText(/Showing Lobby only/);
  await page.getByRole("textbox", { name: "Message" }).focus();
  await page.keyboard.press("Escape");
  await expect(bar).toHaveText(/Showing Lobby only/);
  await page.getByRole("button", { name: "Change team" }).click();
  await expect(page.getByRole("dialog", { name: "Change team" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Change team" })).toHaveCount(0);
  await expect(bar).toHaveText(/Showing Lobby only/);
});

test("events name the role that wrote them", async ({ page }) => {
  await openJob(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.getByText("Builder · Lobby")).toBeVisible();
  await expect(page.getByText("Lead", { exact: true }).first()).toBeVisible();
  // The builder's own agent, from the piece, and the lead from the job's team.
  const name = await agentNames(page);
  const view = page.getByRole("main");
  await expect(view.getByRole("img", { name: `${name.codex} avatar` })).toHaveCount(1);
  await expect(view.getByRole("img", { name: `${name.codex} avatar` })).toBeVisible();
  await expect(view.getByRole("img", { name: `${name.frontier} avatar` }).first()).toBeVisible();
});

test("the header shows the job's team", async ({ page }) => {
  await openJob(page);
  const name = await agentNames(page);
  const team = page.getByTestId("team-chips");
  await expect(team).toContainText(`Lead ${name.frontier}`);
  await expect(team).toContainText("Builders 2");
  await expect(team).toContainText(`Reviewers ${name.claude}/${name.frontier}`);
  await expect(team).toContainText("3 at a time");
  await expect(team).toContainText("acme/agent-integration-lab");
  // A team job has no one agent, so the header shows no agent's picture.
  const header = page.locator("header").filter({ has: page.getByTestId("state") });
  await expect(header.getByRole("img", { name: / avatar$/ })).toHaveCount(0);
});

test("team setup warns when frontier fallback shares a builder model", async ({ page }) => {
  await page.route("**/api/contacts", async (route) => {
    const response = await route.fetch();
    const contacts = await response.json();
    if (!Array.isArray(contacts)) return route.fulfill({ response });
    const local = contacts.find((agent: { id: string }) => agent.id === "local");
    const frontier = contacts.find((agent: { id: string }) => agent.id === "frontier");
    frontier.fallback_model = local.engine_model;
    await route.fulfill({ response, json: contacts });
  });
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await dialog.getByText("Team", { exact: true }).click();
  await expect(dialog.getByRole("note")).toContainText("also a selected builder's model");
});

test("team header shows the actual fallback model and review overlap", async ({ page }) => {
  await page.route("**/api/threads/*", async (route) => {
    const response = await route.fetch();
    if (!/^\/api\/threads\/[^/]+$/.test(new URL(route.request().url()).pathname)) return route.fulfill({ response });
    const thread = await response.json();
    if (thread.kind === "team") thread.team_attempts = [
      { role: "lead", piece_id: "", agent: "frontier", provider: "local", model: "test-local-model", status: "FINISHED", created_at: thread.created_at },
      { role: "builder", piece_id: "p1", agent: "local", provider: "local", model: "test-local-model", status: "FINISHED", created_at: thread.created_at },
      { role: "piece-review", piece_id: "p1", agent: "local", provider: "local", model: "test-local-model", status: "FINISHED", created_at: thread.created_at },
      { role: "final-review", piece_id: "", agent: "frontier", provider: "local", model: "test-local-model", status: "FINISHED", created_at: thread.created_at },
    ];
    await route.fulfill({ response, json: thread });
  });
  // Keep the seeded thread from replacing the intercepted detail response.
  await page.route("**/api/threads/*/stream?*", (route) => route.abort());
  await openJob(page);
  const chips = page.getByTestId("team-chips");
  await expect(chips).toContainText("local/test-local-model");
  await expect(chips).toContainText("Piece review used builder model test-local-model");
  await expect(chips).toContainText("Final review used builder model test-local-model");
});

test("a team job with no team offers no Change team", async ({ page }) => {
  await openTeamJobs(page);
  // The job as the server sends it, but with no team (fetched in the page, which carries the session).
  const job = await page.evaluate(async () => {
    const { threads } = await (await fetch("/api/threads?kind=team")).json();
    const id = threads.find((thread: { instruction: string }) => thread.instruction === "Keep the old team").id;
    return { ...(await (await fetch(`/api/threads/${id}`)).json()), team: null };
  });
  await page.route(`**/api/threads/${job.id}`, (route) =>
    route.request().method() === "GET" ? route.fulfill({ json: job }) : route.fallback());
  // The live stream would send the job's real team back.
  await page.route(`**/api/threads/${job.id}/stream?*`, (route) => route.abort());
  await page.getByRole("button", { name: /Keep the old team/ }).click();
  await expect(page.getByTestId("state")).toHaveText("needs you");
  await expect(page.getByRole("button", { name: "Change team" })).toHaveCount(0);
});

test("needs-you explains why and offers Retry", async ({ page }) => {
  await openJob(page);
  await expect(page.getByTestId("thread-reason")).toContainText("the lead used all 25 runs");
  await expect(page.getByTestId("state")).toHaveText("needs you");
  // A real retry wakes the job and moves its pieces; the other tests read them, so answer it here.
  await page.route("**/api/threads/*/retry", (route) => route.fulfill({ status: 202, contentType: "application/json", body: '{"ok":true}' }));
  const retried = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/retry"));
  await page.getByRole("button", { name: "Retry" }).click();
  await retried;
});

test("Change team saves a new team", async ({ page }) => {
  await openJob(page, /Tune the matchmaking/);
  await page.getByRole("button", { name: "Change team" }).click();
  await page.getByLabel("Max parallel pieces").fill("1");
  await page.getByRole("button", { name: "Save team" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByText("1 at a time")).toBeVisible();
});

test("Change team shows a refused field under it", async ({ page }) => {
  await openJob(page, /Keep the old team/);
  await page.getByRole("button", { name: "Change team" }).click();
  await page.getByLabel("Max parallel pieces").fill("99");
  await page.getByRole("button", { name: "Save team" }).click();
  await expect(page.getByTestId("error-team-max_parallel")).toBeVisible();
  await expect(page.getByRole("dialog")).toBeVisible();
});

test("the owner can message the team", async ({ page }) => {
  await openJob(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.getByRole("textbox", { name: /Message/ })).toBeVisible();
});

test("the owner can stop a team job without resuming it", async ({ page }) => {
  await openJob(page, /Keep the old team/);
  await expect(page.getByTestId("state")).toHaveText("needs you");
  await page.getByRole("button", { name: "Stop job" }).click();
  await expect(page.getByTestId("state")).toHaveText("stopped");
  await expect(page.getByText("This job was stopped. Start a new job to continue.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Change team" })).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: /Message/ })).toHaveCount(0);
});

// Team messages (spec 2026-10-12-team-agent-messaging-design: Visibility, Owner messages to one agent).
async function jobId(page: Page, instruction: string): Promise<string> {
  return page.evaluate(async (start) => {
    const { threads } = await (await fetch("/api/threads?kind=team")).json();
    return threads.find((thread: { instruction: string }) => thread.instruction.startsWith(start)).id;
  }, instruction);
}

/** Opens the co-op job with fleet.agent-message events, as Store._insert_agent_message tags them, on its first page. */
async function openWithAgentMessages(page: Page) {
  await openTeamJobs(page);
  const id = await jobId(page, "Add co-op mode");
  const message = (seq: number, piece_id: string, role: string, event: Record<string, unknown>) => ({
    seq, series: 0, bead_seq: 0, piece_id, role,
    event: { id: `agent-message-${seq}`, type: "fleet.agent-message", message_id: seq, ...event } });
  await page.route(`**/api/threads/${id}/events?after=0`, async (route) => {
    const first = await (await route.fetch()).json();
    first.items.push(
      message(900001, "p2", "builder", { from: "p2", to: "lead", text: "Is the netcode API final?", urgent: true,
                                          timestamp: "2026-10-07T10:06:00" }),
      message(900002, "", "", { from: "owner", to: "p2", text: "Use the new lobby art", urgent: false,
                                timestamp: "2026-10-07T10:07:00" }),
      message(900003, "", "lead", { from: "lead", to: "p1", text: "Keep the packet format", urgent: false,
                                    timestamp: "2026-10-07T10:08:00" }));
    await route.fulfill({ json: first });
  });
  await page.getByRole("button", { name: /Add co-op mode/ }).click();
}

test("each piece card shows its id", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("button", { name: "Netcode, merged" }).getByTestId("piece-id")).toHaveText("p1");
  await expect(page.getByRole("button", { name: "Lobby, building" }).getByTestId("piece-id")).toHaveText("p2");
});

test("agent messages show as compact rows, under the sender's piece and the recipient's", async ({ page }) => {
  await openWithAgentMessages(page);
  const name = await agentNames(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  const rows = page.getByTestId("agent-message");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0).getByTestId("agent-message-route")).toHaveText(`${name.codex} · p2 → Lead`);
  await expect(rows.nth(0)).toContainText("Is the netcode API final?");
  await expect(rows.nth(0).getByTestId("agent-message-urgent")).toBeVisible();
  await expect(rows.nth(1).getByTestId("agent-message-route")).toHaveText(`You → ${name.codex} · p2`);
  await expect(rows.nth(1).getByTestId("agent-message-urgent")).toHaveCount(0);
  await expect(rows.nth(2).getByTestId("agent-message-route")).toHaveText(`Lead → ${name.local} · p1`);
  // Lobby (p2) sent the first and got the second; the lead's note to p1 is not about it.
  await page.getByRole("button", { name: "Task map" }).click();
  await page.getByRole("button", { name: "Lobby, building" }).click();
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(rows).toHaveCount(2);
  await expect(page.getByText("Keep the packet format")).toBeHidden();
  await page.getByRole("button", { name: "Task map" }).click();
  await page.getByRole("button", { name: "Netcode, merged" }).click();
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("Keep the packet format");
});

test("the To picker sends to one agent and shows a refusal", async ({ page }) => {
  await openJob(page);
  const name = await agentNames(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  const picker = page.getByRole("combobox", { name: "To" });
  await expect(picker).toHaveValue("lead");
  // Netcode (p1) has merged, so only Lobby's builder and reviewer are offered. Lobby's review has not
  // started, and a same-model swap may give it to another agent than the team's, so it names no one yet.
  expect(await picker.locator("option").allTextContents()).toEqual(["Lead", `${name.codex} · p2 — Lobby`,
    "p2 reviewer (not started) — Lobby", `${name.frontier} · final reviewer`, "All builders"]);
  const urgent = page.getByRole("checkbox", { name: "Urgent" });
  await expect(urgent).toHaveCount(0);
  // The lead is today's route, unchanged; answered here so the seeded job is not woken.
  const toLead: unknown[] = [];
  await page.route("**/api/threads/*/messages", async (route) => {
    toLead.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: { ok: true, result: "queued" } });
  });
  const box = page.getByRole("textbox", { name: "Message" });
  await box.fill("Plan the lobby first");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect.poll(() => toLead).toEqual([{ text: "Plan the lobby first" }]);

  const sent: unknown[] = [];
  let refuse = false;
  await page.route("**/api/threads/*/agent-messages", async (route) => {
    sent.push(route.request().postDataJSON());
    await route.fulfill(refuse
      ? { status: 429, json: { ok: false, refused: "pair_exchanges", error: "too many messages between these two addresses" } }
      : { status: 202, json: { ok: true, messages: [{ id: 1, to: "p2", delivery: "inbox" }], skipped: [] } });
  });
  await picker.selectOption("p2");
  await urgent.check();
  await expect(box).toHaveAttribute("placeholder", `Message ${name.codex} · p2…`);
  await box.fill("Use the new lobby art");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect.poll(() => sent).toEqual([{ to: "p2", text: "Use the new lobby art", urgent: true }]);
  await expect(box).toHaveValue("");
  await expect(urgent).not.toBeChecked();
  refuse = true;
  await picker.selectOption("builders");
  await box.fill("Rebase on main");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("too many messages between these two addresses")).toBeVisible();
  expect(sent.at(-1)).toEqual({ to: "builders", text: "Rebase on main", urgent: false });
  await expect(box).toHaveValue("Rebase on main");
});

test("Message builder on a piece's menu opens the chat addressed to its builder", async ({ page }) => {
  await openJob(page);
  // A merged piece takes no messages.
  await expect(page.getByRole("button", { name: "p1 Netcode menu" })).toHaveCount(0);
  await page.getByRole("button", { name: "p2 Lobby menu" }).click();
  await page.getByRole("menuitem", { name: "Message builder" }).click();
  await expect(page.getByTestId("task-map")).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "To" })).toHaveValue("p2");
  await expect(page.getByRole("textbox", { name: "Message" })).toBeFocused();
  await expect(page.getByTestId("piece-filter")).toHaveText(/Showing Lobby only/);
});

test("filtering the chat to a piece addresses its builder, and clearing the filter restores the choice", async ({ page }) => {
  const sent: unknown[] = [];
  await page.route("**/api/threads/*/agent-messages", async (route) => {
    sent.push(route.request().postDataJSON());
    await route.fulfill({ status: 202, json: { ok: true, messages: [{ id: 1, to: "p2", delivery: "inbox" }], skipped: [] } });
  });
  await openJob(page);
  const chat = page.getByRole("button", { name: "Chat", exact: true });
  const map = page.getByRole("button", { name: "Task map" });
  const bar = page.getByTestId("piece-filter");
  const picker = page.getByRole("combobox", { name: "To" });
  const filterTo = async (name: string) => {
    await map.click();
    await page.getByRole("button", { name }).click();
    await chat.click();
  };
  await chat.click();
  await picker.selectOption("final-reviewer");

  // The filter moves To to the piece's builder, and a message typed there goes to it.
  await filterTo("Lobby, building");
  await expect(bar).toHaveText(/Showing Lobby only/);
  await expect(picker).toHaveValue("p2");
  await page.getByRole("textbox", { name: "Message" }).fill("Use the new lobby art");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect.poll(() => sent).toEqual([{ to: "p2", text: "Use the new lobby art", urgent: false }]);

  // Show all, Esc and the Lead node each put back the choice from before the filter.
  await bar.getByRole("button", { name: "Show all" }).click();
  await expect(picker).toHaveValue("final-reviewer");
  await filterTo("Lobby, building");
  await expect(picker).toHaveValue("p2");
  await page.keyboard.press("Escape");
  await expect(bar).toHaveCount(0);
  await expect(picker).toHaveValue("final-reviewer");
  await filterTo("Lobby, building");
  await expect(picker).toHaveValue("p2");
  await map.click();
  await page.getByRole("button", { name: /^Lead, / }).click();
  await chat.click();
  await expect(picker).toHaveValue("final-reviewer");

  // A choice the owner makes while filtered stays, through re-renders and after the filter clears.
  await filterTo("Lobby, building");
  await picker.selectOption("reviewer:p2");
  await map.click();
  await chat.click();
  await expect(picker).toHaveValue("reviewer:p2");
  await bar.getByRole("button", { name: "Show all" }).click();
  await expect(picker).toHaveValue("reviewer:p2");

  // A merged piece's builder takes no messages, so filtering to it leaves To alone.
  await picker.selectOption("lead");
  await filterTo("Netcode, merged");
  await expect(bar).toHaveText(/Showing Netcode only/);
  await expect(picker).toHaveValue("lead");
});

test("a finished team job offers only the lead's message box", async ({ page }) => {
  await openTeamJobs(page);
  const id = await jobId(page, "Add co-op mode");
  const job = await page.evaluate(async (id) => ({ ...(await (await fetch(`/api/threads/${id}`)).json()), state: "merged" }), id);
  await page.route(`**/api/threads/${id}`, (route) =>
    route.request().method() === "GET" ? route.fulfill({ json: job }) : route.fallback());
  await page.route(`**/api/threads/${id}/stream?*`, (route) => route.abort());
  await page.getByRole("button", { name: /Add co-op mode/ }).click();
  await expect(page.getByTestId("state")).toHaveText("merged");
  await expect(page.getByRole("button", { name: "p2 Lobby menu" })).toHaveCount(0);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "To" })).toHaveCount(0);
});

test("a draft typed while a message sends stays, and skipped builders are named", async ({ page }) => {
  let answer!: () => void;
  const answered = new Promise<void>((resolve) => { answer = resolve; });
  await page.route("**/api/threads/*/agent-messages", async (route) => {
    await answered;
    await route.fulfill({ status: 202, json: { ok: true, messages: [{ id: 2, to: "p3", delivery: "inbox" }],
      skipped: [{ to: "p2", reason: "repeat" }] } });
  });
  await openJob(page);
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  await page.getByRole("combobox", { name: "To" }).selectOption("builders");
  const box = page.getByRole("textbox", { name: "Message" });
  await box.fill("Rebase on main");
  await page.getByRole("button", { name: "Send message" }).click();
  await box.fill("And run the tests");
  answer();
  await expect(page.getByText("p2 skipped: already sent")).toBeVisible();
  await expect(box).toHaveValue("And run the tests");
});

test("a draft for a piece that merged meanwhile waits for the owner to choose again", async ({ page }) => {
  await openTeamJobs(page);
  const id = await jobId(page, "Add co-op mode");
  const pieces = await page.evaluate(async (id) => (await (await fetch(`/api/threads/${id}`)).json()).pieces, id);
  let merge!: () => void;
  const merged = new Promise<void>((resolve) => { merge = resolve; });
  // The stream's next thread frame says Lobby (p2) merged.
  await page.route(`**/api/threads/${id}/stream?*`, async (route) => {
    await merged;
    const thread = { pieces: pieces.map((p: { id: string }) => p.id === "p2" ? { ...p, state: "merged" } : p) };
    await route.fulfill({ status: 200, contentType: "text/event-stream",
      body: `data: ${JSON.stringify({ type: "thread", thread })}\n\n` });
  });
  await page.getByRole("button", { name: /Add co-op mode/ }).click();
  await page.getByRole("button", { name: "Chat", exact: true }).click();
  const picker = page.getByRole("combobox", { name: "To" });
  await picker.selectOption("p2");
  const box = page.getByRole("textbox", { name: "Message" });
  await box.fill("Use the new lobby art");
  merge();
  await expect(page.getByTestId("recipient-gone")).toContainText("p2 can no longer get messages");
  await expect(picker).toHaveValue("p2");
  await expect(page.getByRole("button", { name: "Send message" })).toBeDisabled();
  await expect(page.getByRole("checkbox", { name: "Urgent" })).toHaveCount(0);
  await picker.selectOption("final-reviewer");
  await expect(page.getByTestId("recipient-gone")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Send message" })).toBeEnabled();
  await expect(box).toHaveValue("Use the new lobby art");
});

test("a piece's menu gives the focus back on Escape and closes when the focus leaves it", async ({ page }) => {
  await openJob(page);
  const trigger = page.getByRole("button", { name: "p2 Lobby menu" });
  const item = page.getByRole("menuitem", { name: "Message builder" });
  await trigger.click();
  await expect(item).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(item).toHaveCount(0);
  await expect(trigger).toBeFocused();
  await expect(page.getByRole("button", { name: "Lobby, building" })).toHaveAttribute("aria-pressed", "false");
  await page.keyboard.press("Enter");
  await expect(item).toBeFocused();
  await page.keyboard.press("Shift+Tab");  // to the trigger, still inside
  await expect(item).toBeVisible();
  await page.keyboard.press("Shift+Tab");  // to the piece's card, outside
  await expect(page.getByRole("button", { name: "Lobby, building" })).toBeFocused();
  await expect(item).toHaveCount(0);
});
