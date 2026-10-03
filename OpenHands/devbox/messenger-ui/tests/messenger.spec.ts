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

test("seeded direct thread renders agent events, stalled reason, retry, and queues a message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("seeded-agent-text")).toBeVisible();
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

test("seeded bead plan shows planner, checklist, timeline dividers, and list progress", async ({ page }) => {
  await signIn(page);
  const row = page.getByRole("button", { name: /Beaded progress task/ });
  await expect(row).toContainText("running · 2/2");
  await row.click();
  await expect(page.getByText("planned by Claude")).toBeVisible();
  await expect(page.getByText("✓", { exact: true })).toBeVisible();
  await expect(page.getByText("UI", { exact: true })).toBeVisible();
  await expect(page.getByText("Planning", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 1/2: Core", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 2/2: UI", { exact: true })).toBeVisible();
});

test("an empty repository field starts a new-repository thread", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByLabel("Instruction").fill("Make a calculator in python");
  await page.getByRole("button", { name: "Send" }).first().click();
  await expect(page.getByText("new repository").first()).toBeVisible();
});
