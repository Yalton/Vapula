import { contrastWithPage } from "./contrast";
import { expect, test } from "./fixtures";

// vap-xw46: a stopped job leads with "Needs you" and one or two plain
// sentences; the worker's full report stays behind a closed Details section.
test("a blocked job leads with a plain summary and keeps its report behind Details", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Inbox" }).click();
  const entry = page.getByRole("region", { name: "Inbox" }).getByTestId("inbox-item").filter({ hasText: "Seeded blocked task" });
  await expect(entry.getByTestId("inbox-summary").locator("strong")).toHaveText("Needs you:");
  await expect(entry.getByTestId("inbox-summary")).toContainText("so Vapula stopped it for you to check");
  await expect(entry.getByTestId("inbox-summary")).not.toContainText("seeded answer");
  // The cue must stay readable in either theme: it once rendered pale yellow on white.
  expect(await contrastWithPage(entry.getByTestId("inbox-summary").locator("strong"))).toBeGreaterThan(4.5);
  await page.emulateMedia({ colorScheme: "light" });
  expect(await contrastWithPage(entry.getByTestId("inbox-summary").locator("strong"))).toBeGreaterThan(4.5);
  await page.emulateMedia({ colorScheme: "dark" });
  await entry.getByRole("button").first().click();

  const summary = page.getByTestId("thread-summary");
  await expect(summary.locator("strong")).toHaveText("Needs you:");
  expect(await contrastWithPage(summary.locator("strong"))).toBeGreaterThan(4.5);
  await expect(summary).toContainText("delete the job if it is right, or reply with what to change");
  await expect(page.getByRole("button", { name: "Delete chat" })).toBeVisible();
  const report = page.getByText("No change made: the seeded answer says no change is needed.");
  await expect(report).toBeHidden();
  await page.getByText("Details", { exact: true }).click();
  await expect(report).toBeVisible();
});
