import { expect, test, type Page } from "@playwright/test";

// A known default team of live direct agents, whatever earlier specs saved.
const TEAM = { lead: "frontier", builders: ["local"], piece_reviewer: "local", final_reviewer: "frontier", max_parallel: 1 };

async function openTeamJobs(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  const teamJobs = page.getByRole("button", { name: "Team jobs" });
  await expect(teamJobs).toBeVisible();  // signed in: the settings calls below carry the session
  expect(await page.evaluate(async (team) => {
    const { settings } = await (await fetch("/api/settings")).json();
    return (await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: { ...settings, team }, version: settings.version }) })).status;
  }, TEAM)).toBe(200);
  await teamJobs.click();
}

test("a team job starts from the Team jobs list", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Add a lobby");
  await page.getByRole("checkbox", { name: "yalt/agent-integration-lab" }).check();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByRole("button", { name: /Add a lobby/ })).toHaveAttribute("aria-current", "page");
});

test("a field error from the server shows under its field", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("x");
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByTestId("error-repos")).toHaveText("Choose between one and 5 repositories.");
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

test("the graph shows every piece and its dependency", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("button", { name: "Netcode, merged" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Lobby, building" })).toBeVisible();
  await expect(page.getByTestId("piece-edge")).toHaveCount(1);
  await expect(page.getByRole("link", { name: /Netcode · PR #7/ })).toHaveAttribute("href", "https://g/o/r/pulls/7");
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
    return { box: mean(getComputedStyle(g.querySelector("rect")!).fill),
             text: mean(getComputedStyle(g.querySelector("text")!).fill) };
  });
  expect(light.box).toBeLessThan(96);
  expect(light.text).toBeGreaterThan(160);
});

test("each piece graph's arrow marker has its own id", async ({ page }) => {
  await openJob(page);
  const ids = await page.getByRole("group", { name: "Pieces" }).evaluate((graph) => ({
    marker: graph.querySelector("marker")!.id, edge: graph.querySelector("line")!.getAttribute("marker-end") }));
  expect(ids.marker).not.toBe("arrow");  // a bare id would collide with any other graph or SVG on the page
  expect(ids.edge).toBe(`url(#${ids.marker})`);
});

test("choosing a piece filters the timeline to it", async ({ page }) => {
  await openJob(page);
  const lobby = page.getByRole("button", { name: "Lobby, building" });
  await lobby.click();
  await expect(lobby).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("Writing the lobby screen")).toBeVisible();
  await expect(page.getByText("Two pieces: netcode first.")).toBeHidden();
  await lobby.click();
  await expect(lobby).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByText("Two pieces: netcode first.")).toBeVisible();
});

test("events name the role that wrote them", async ({ page }) => {
  await openJob(page);
  await expect(page.getByText("Builder · Lobby")).toBeVisible();
  await expect(page.getByText("Lead", { exact: true }).first()).toBeVisible();
  // The builder's own agent, from the piece, and the lead from the job's team.
  const name = await agentNames(page);
  const view = page.getByRole("main");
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
  await expect(team).toContainText("yalt/agent-integration-lab");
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
  await page.getByLabel("Parallel pieces").fill("1");
  await page.getByRole("button", { name: "Save team" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByText("1 at a time")).toBeVisible();
});

test("Change team shows a refused field under it", async ({ page }) => {
  await openJob(page, /Keep the old team/);
  await page.getByRole("button", { name: "Change team" }).click();
  await page.getByLabel("Parallel pieces").fill("99");
  await page.getByRole("button", { name: "Save team" }).click();
  await expect(page.getByTestId("error-team-max_parallel")).toBeVisible();
  await expect(page.getByRole("dialog")).toBeVisible();
});

test("the owner can message the team", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("textbox", { name: /Message/ })).toBeVisible();
});
