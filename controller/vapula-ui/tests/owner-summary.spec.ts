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
  await expect(entry.getByTestId("inbox-summary")).toContainText("changed nothing: the agent says no change is needed");
  await expect(entry.getByTestId("inbox-summary")).not.toContainText("seeded answer");
  await entry.getByRole("button").first().click();

  const summary = page.getByTestId("thread-summary");
  await expect(summary.locator("strong")).toHaveText("Needs you:");
  await expect(summary).toContainText("delete the job, otherwise reply with what to change");
  await expect(page.getByRole("button", { name: "Delete chat" })).toBeVisible();
  const report = page.getByText("No change made: the seeded answer says no change is needed.");
  await expect(report).toBeHidden();
  await page.getByText("Details", { exact: true }).click();
  await expect(report).toBeVisible();
});
