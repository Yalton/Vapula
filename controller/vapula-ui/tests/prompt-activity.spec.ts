import { expect, test, type Page } from "./fixtures";

async function signIn(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("img", { name: "Forge avatar" }).first()).toBeVisible();
}

const scroller = (page: Page) => page.locator("main .overflow-y-auto").first();

test("a ticket thread starts with the worker's prompt, folded when long", async ({ page }) => {
  await signIn(page);
  // A bead ticket as the scheduler makes it: the fleet.prompt kickoff, then the agent's events.
  await page.getByRole("button", { name: /lab-9: Add Public Holidays capability/ }).click();
  const prompt = page.getByTestId("kickoff-prompt");
  await expect(prompt).toHaveCount(1);
  await expect(prompt.getByText("Prompt", { exact: true })).toBeVisible();
  // The prompt is the first message, ahead of the agent's own narration.
  const first = scroller(page).locator("[data-testid=kickoff-prompt], [data-testid=opencode-token]").first();
  await expect(first).toHaveAttribute("data-testid", "kickoff-prompt");
  await expect(page.getByTestId("opencode-token")).toContainText("I'll start by exploring the workspace.");
  const text = prompt.getByTestId("kickoff-prompt-text");
  await expect(text).toContainText("Add Public Holidays capability");

  // Long: folded to its first lines until asked for.
  const toggle = prompt.getByRole("button", { name: "Show the whole prompt" });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  const folded = (await text.boundingBox())!.height;
  expect(folded).toBeLessThan(130);
  // The rest, down to its last line, is there but clipped.
  expect(await text.evaluate((el) => el.scrollHeight > el.clientHeight * 2)).toBe(true);
  await expect(text).toContainText("prompt-final-line");
  await page.screenshot({ path: "test-results/kickoff-prompt.png" });
  await toggle.click();
  await expect(prompt.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
  expect((await text.boundingBox())!.height).toBeGreaterThan(folded * 2);
  await prompt.getByRole("button", { name: "Show less" }).click();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
});

test("a short prompt is shown whole, with nothing to unfold", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /lab-10: Short prompt ticket/ }).click();
  const prompt = page.getByTestId("kickoff-prompt");
  await expect(prompt.getByTestId("kickoff-prompt-text")).toHaveText("Fix the typo in README.md, then run the tests.");
  await expect(prompt.getByRole("button")).toHaveCount(0);
});

test("an open ticket replaces a provisional stop error with the controller result", async ({ page }) => {
  const id = "bead-lab-9";
  const error = { seq: 1, series: 0, bead_seq: 0, event: {
    id: "worker-stopped-fleet-worker-prompted", type: "error", timestamp: "2026-10-15T15:26:34Z",
    error: "Worker stopped before its final events could be read.",
  } };
  const result = { seq: 2, series: 0, bead_seq: 0, event: {
    id: "controller-result-fleet-worker-prompted", type: "fleet.say", timestamp: "2026-10-15T15:28:18Z",
    text: "Controller: Candidate verified and published for CI review.",
  } };
  let release!: () => void;
  const ready = new Promise<void>((resolve) => { release = resolve; });
  await page.route(`**/api/threads/${id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    return route.fulfill({ json: { items: after ? [] : [error], next: after || 1 } });
  });
  await page.route(`**/api/threads/${id}/stream?*`, async (route) => {
    await ready;
    await route.fulfill({ status: 200, contentType: "text/event-stream",
      body: `data: ${JSON.stringify({ type: "event", ...result })}\n\n` });
  });
  await signIn(page);
  await page.getByRole("button", { name: /lab-9: Add Public Holidays capability/ }).click();
  await expect(page.getByText("Error: Worker stopped before its final events could be read.")).toBeVisible();
  release();
  await expect(page.getByText("Controller: Candidate verified and published for CI review.")).toBeVisible();
  await expect(page.getByText("Error: Worker stopped before its final events could be read.")).toHaveCount(0);
});

test("a run with only tool activity says so and shows the work open", async ({ page }) => {
  const id = "bead-lab-9";
  const tool = (seq: number, command: string) => ({ seq, series: 0, bead_seq: 0, event: {
    id: `tool-${seq}`, source: "agent", kind: "ActionEvent", timestamp: `2026-10-15T15:2${seq}:00Z`,
    thought: [], thinking_blocks: [], tool_name: "terminal", tool_call_id: `call-${seq}`,
    action: { kind: "TerminalAction", command, is_input: false, timeout: null, reset: false } } });
  await page.route(`**/api/threads/${id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    return route.fulfill({ json: { items: after ? [] : [tool(1, "git diff"), tool(2, "pytest -q")], next: after || 2 } });
  });
  await page.route(`**/api/threads/${id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await signIn(page);
  await page.getByRole("button", { name: /lab-9: Add Public Holidays capability/ }).click();
  await expect(page.getByTestId("activity-only")).toContainText("wrote no messages in this run");
  await expect(page.locator("details.activity-group").last()).toHaveAttribute("open");
  await expect(page.getByText("Ran pytest -q")).toBeVisible();
});

const NOW = Date.parse("2026-10-12T12:00:00Z");
const ago = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString();

/** Open the seeded running ticket with the server's liveness replaced by *activity*. */
async function openLiveTicket(page: Page, activity: unknown, state = "running") {
  await page.clock.install({ time: NOW });
  const id = "bead-lab-8";
  await page.route(`**/api/threads/${id}`, async (route) => {
    const real = await (await route.fetch()).json();
    return route.fulfill({ json: { ...real, state, activity } });
  });
  // The stream would replace the thread with the server's own liveness.
  await page.route(`**/api/threads/${id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await signIn(page);
  await page.getByRole("button", { name: /lab-8: Live usage ticket/ }).click();
  await expect(page.getByTestId("state")).toHaveText(state.replace("-", " "));
}

test("a running thread shows a working indicator with the current tool", async ({ page }) => {
  await openLiveTicket(page, { last_event_at: ago(2), tool: "bash" });
  const indicator = page.getByTestId("working-indicator");
  await expect(indicator).toBeVisible();
  await expect(indicator).toHaveAttribute("data-stale", "false");
  await expect(indicator).toContainText("Running bash · last activity 2m ago");
  await expect(indicator.locator(".animate-spin")).toHaveCount(1);
  // It sits at the bottom of the chat.
  const last = scroller(page).locator(".max-w-4xl > *").last();
  await expect(last).toHaveAttribute("data-testid", "working-indicator");
  await page.screenshot({ path: "test-results/working-indicator.png" });

  // Time passes with no new event: past the threshold it stops spinning and says so.
  // The jump also fires the view's 10 s thread poll. Nothing below waits on its answer, so wait for it
  // at the end: a test that ends while the poll is still in the route above closes the context under it,
  // which throws "Response has been disposed" from route.fetch().
  const polled = page.waitForResponse((response) => response.url().endsWith("/api/threads/bead-lab-8"));
  await page.clock.fastForward("10:00");
  await expect(indicator).toHaveAttribute("data-stale", "true");
  await expect(indicator).toContainText("No activity for 12m · last tool bash");
  await expect(indicator.locator(".animate-spin")).toHaveCount(0);
  await polled;
});

test("a quiet worker is shown as stale, not spinning", async ({ page }) => {
  await openLiveTicket(page, { last_event_at: ago(12), tool: null });
  const indicator = page.getByTestId("working-indicator");
  await expect(indicator).toHaveAttribute("data-stale", "true");
  await expect(indicator).toHaveText(/^No activity for 12m/);
  await page.screenshot({ path: "test-results/working-indicator-stale.png" });
});

test("a fresh worker with no tool running just says it is working", async ({ page }) => {
  await openLiveTicket(page, { last_event_at: ago(0), tool: null });
  await expect(page.getByTestId("working-indicator")).toContainText("Working · last activity just now");
});

for (const state of ["finished", "stalled", "needs-you"]) {
  test(`no working indicator once the thread is ${state}`, async ({ page }) => {
    await openLiveTicket(page, { last_event_at: ago(1), tool: "bash" }, state);
    await expect(page.getByTestId("working-indicator")).toHaveCount(0);
  });
}

test("no working indicator when the server reports no liveness", async ({ page }) => {
  await openLiveTicket(page, null);
  await expect(page.getByTestId("working-indicator")).toHaveCount(0);
});

test("a running job shows Vapula's check-in as a quiet note, not a chat message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /lab-8: Live usage ticket/ }).click();
  const note = page.getByTestId("checkin");
  await expect(note).toHaveCount(1);
  await expect(note).toHaveText(/^in the last 30 min the agent ran 12 commands, edited 5 files and read 3 files; last action 2 min ago\./);
  await expect(note).toHaveAttribute("role", "note");
  if (process.env.CHECKIN_SCREENSHOT) await page.screenshot({ path: process.env.CHECKIN_SCREENSHOT });
});
