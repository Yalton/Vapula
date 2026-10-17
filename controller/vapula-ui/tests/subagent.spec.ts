import { expect, test } from "./fixtures";

// "Seeded subagent task" replays the real capture in controller/tests/fixtures/opencode/task-tool through
// the harness translator (scripts/playwright-backend.py): the agent delegates with the
// task tool, and the subagent runs glob, grep and write in its own session.
test("a Task subagent's tool calls nest, collapsed, under the task call", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: /Seeded subagent task/ }).click();
  await expect(page.getByText(/calc\/ops\.py defines add and sub/)).toBeVisible();

  const group = page.locator("details.activity-group").first();
  await expect(group.locator("summary")).toContainText("Agent activity · 1 update");
  await expect(group.locator("summary")).toContainText("task");
  await group.locator("summary").click();

  const taskRow = group.locator("[data-event-id]").filter({ hasText: "task · completed" }).first();
  const child = taskRow.getByTestId("child-activity");
  await expect(child).toBeVisible();
  await expect(child).not.toHaveAttribute("open", "");
  await expect(child.locator("summary")).toContainText("Subagent activity · 3 updates");
  await expect(child.locator("summary")).toContainText("glob, grep, write");
  await expect(page.getByText("glob · completed")).toHaveCount(0);

  await child.locator("summary").click();
  for (const tool of ["glob", "grep", "write"])
    await expect(child.getByText(`${tool} · completed`)).toBeVisible();
  // The subagent's calls are not also rows of the parent timeline.
  await expect(group.locator(":scope > div > [data-event-id]")).toHaveCount(1);
  await page.screenshot({ path: process.env.SUBAGENT_SCREENSHOT || "test-results/subagent-nested.png", fullPage: true, animations: "disabled" });

  await child.locator("summary").click();
  await expect(child.getByText("glob · completed")).toHaveCount(0);
});
