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
});

test("seeded ticket thread is read-only", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /#7 Seeded ticket/ }).click();
  await expect(page.getByText(/discuss on the Gitea issue/)).toBeVisible();
  await expect(page.getByLabel("Message")).toHaveCount(0);
});
