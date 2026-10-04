import { expect, test } from "@playwright/test";

test("login, open a contact, start a task, see it queued", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Local/ })).toBeVisible();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Add a --version flag");
  await page.getByRole("button", { name: "Send" }).first().click();
  await expect(page.getByTestId("state")).toHaveText(/queued|starting|running/);
});

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Local/ })).toBeVisible();
}

test("planning shows activity before a bead plan is available", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) =>
    item.instruction === "Beaded progress task");
  await page.route(`**/api/threads/${thread.id}`, (route) =>
    route.fulfill({ json: { ...thread, state: "planning", beads: [], bead_plans: [], messages: [] } }));
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) =>
    route.fulfill({ json: { items: [], next: 0 } }));
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByRole("status", { name: "Planning in progress" })).toBeVisible();
  await expect(page.getByRole("progressbar", { name: "Planning in progress" })).toBeVisible();
});

test("known HTTPS fallback notice does not obscure a finished message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("Planner finished safely.")).toBeVisible();
  await expect(page.getByText(/Falling back from WebSockets/)).toHaveCount(0);
});

test("OpenCode text snapshots stay one bubble during streaming and reload", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) =>
    item.instruction === "Seeded direct task");
  const first = { seq: 1, series: 0, bead_seq: 0, event: {
    id: "token-1", type: "token", content: "Hello", messageId: "turn-1", partId: "part-1",
  } };
  const second = { seq: 2, series: 0, bead_seq: 0, event: {
    id: "token-2", type: "token", content: "Hello world", messageId: "turn-1", partId: "part-1",
  } };
  let loaded = false;
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    const items = after ? [] : loaded ? [first, second] : [first];
    if (!after) loaded = true;
    return route.fulfill({ json: { items, next: items.at(-1)?.seq ?? after } });
  });
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream",
      body: `data: ${JSON.stringify({ type: "event", ...second })}\n\n` }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("opencode-token")).toHaveCount(1);
  await expect(page.getByTestId("opencode-token")).toContainText("Hello world");
  await page.reload();
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("opencode-token")).toHaveCount(1);
  await expect(page.getByTestId("opencode-token")).toContainText("Hello world");
});

test("seeded direct thread renders agent events, stalled reason, retry, and queues a message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("seeded-agent-text")).toBeVisible();
  await expect(page.getByText(/^Planning · series/)).toHaveCount(0);
  await expect(page.getByText(/Bead \d+\/\d+:/)).toHaveCount(0);
  await expect(page.getByText("echo seeded-command").first()).toBeVisible();
  await expect(page.getByText("seeded stall reason").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();

  await page.getByLabel("Message").fill("please also add tests");
  await page.getByLabel("Message").locator("xpath=following-sibling::button").click();
  await expect(page.getByText("queued — will be sent as a follow-up")).toBeVisible();
  const queued = page.getByTestId("owner-message").filter({ hasText: "please also add tests" });
  await expect(queued).toBeVisible();
  await expect(queued.getByText("queued", { exact: true })).toBeVisible();
});

test("the owner's delivered messages render in the thread without a queued mark", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  const delivered = page.getByTestId("owner-message").filter({ hasText: "seeded-delivered-message" });
  await expect(delivered).toBeVisible();
  await expect(delivered.getByText("queued", { exact: true })).toHaveCount(0);
});

test("seeded ticket thread is read-only", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /#7 Seeded ticket/ }).click();
  await expect(page.getByText(/discuss on the Gitea issue/)).toBeVisible();
  await expect(page.getByLabel("Message")).toHaveCount(0);
});

test("seeded bead plan shows planner, active checklist, historical series dividers, and list progress", async ({ page }) => {
  await signIn(page);
  const row = page.getByRole("button", { name: /Beaded progress task/ });
  await expect(row).toContainText("running · 2/2");
  await row.click();
  await expect(page.getByText("planned by Claude")).toBeVisible();
  await expect(page.getByTestId("bead-status-2")).toHaveText("▶");
  await expect(page.getByText("Current UI", { exact: true })).toBeVisible();
  await expect(page.getByText("Planning · series 1", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 1/2: Core · series 1", { exact: true })).toBeVisible();
  await expect(page.getByText("Planning · series 2", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 1/2: Current Core · series 2", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 2/2: Current UI · series 2", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Stalled bead task/ }).click();
  await expect(page.getByTestId("bead-status-2")).toHaveText("✗");
});

test("an empty repository field starts a new-repository thread", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByLabel("Instruction").fill("Make a calculator in python");
  await page.getByRole("button", { name: "Send" }).first().click();
  await expect(page.getByText("new repository").first()).toBeVisible();
});
