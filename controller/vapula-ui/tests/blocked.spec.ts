import { expect, test } from "./fixtures";

// CIT-215: a direct job whose worker made no change and left no pull request
// ends blocked with the worker's answer, not done.
test("a blocked job shows its state, the worker's reason and a retry", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();

  // The list shows it blocked, not done.
  await expect(page.getByRole("button", { name: /Seeded blocked task/ })).toBeVisible();
  const item = page.getByRole("button", { name: /Seeded blocked task/ });
  await expect(item.locator(".state-pill")).toHaveText("blocked");
  await item.click();

  // The job page says so too, with the worker's own answer as its reason.
  await expect(page.getByTestId("state")).toHaveText("blocked");
  await expect(page.getByTestId("thread-reason")).toContainText("No change made: the seeded answer says no change is needed.");

  // An owner or supervisor can act on it: Retry offers to run it again.
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
});