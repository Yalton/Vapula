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
