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
  await page.getByLabel("Main repository").fill("yalt/agent-integration-lab");
  await page.getByRole("button", { name: "Add repository" }).click();
  await expect(page.getByRole("dialog", { name: "New team job" }).getByText("yalt/agent-integration-lab", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByTestId("task-map")).toBeVisible();
  await page.getByRole("button", { name: "Back to team jobs" }).click();
  await page.getByRole("button", { name: /Add a lobby/ }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
});

test("new team job hides past task repositories until requested", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await expect(dialog.getByText("fleet/calc", { exact: true })).toBeHidden();
  await expect(dialog.getByText(/The team can read and change the repositories you name/)).toBeVisible();
  await dialog.getByText("Choose a previously used repository").click();
  await dialog.getByRole("button", { name: "yalt/agent-integration-lab" }).click();
  await expect(dialog.getByRole("button", { name: "Remove yalt/agent-integration-lab" })).toBeVisible();
  await expect(dialog.getByText("Main", { exact: true })).toBeVisible();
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
  // The reviewer the piece's last review recorded, not the team's piece reviewer.
  await expect(scoreboard).toContainText(name.codex);
  await expect(scoreboard).toContainText("reviewing · 4m");
  await expect(page.getByRole("link", { name: "PR #12", exact: true })).toHaveAttribute("href", "https://g/o/r/pulls/12");
  await page.clock.fastForward("02:00");
  await expect(scoreboard).toContainText("reviewing · 6m");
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
