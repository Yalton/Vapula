import { expect, test } from "./fixtures";

// "Seeded subagent task" (go/cmd/vapula-uiseed/subagent.go) has the events the ACP
// harness records for an OpenCode subagent: the subagent call, then the subagent's
// glob, grep and write calls, each with parentCallId naming the subagent call.
// Tools are labelled by ACP kind (think, search, edit).
test("a subagent's tool calls nest, collapsed, under the subagent call", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: /Seeded subagent task/ }).click();
  await expect(page.getByText(/calc\/ops\.py defines add and sub/)).toBeVisible();

  const group = page.locator("details.activity-group").first();
  await expect(group.locator("summary")).toContainText("Agent activity · 1 update");
  await expect(group.locator("summary")).toContainText("think");
  await group.locator("summary").click();

  const taskRow = group.locator("[data-event-id]").filter({ hasText: "think · completed" }).first();
  const child = taskRow.getByTestId("child-activity");
  await expect(child).toBeVisible();
  await expect(child).not.toHaveAttribute("open", "");
  await expect(child.locator("summary")).toContainText("Subagent activity · 3 updates");
  await expect(child.locator("summary")).toContainText("search, edit");
  await expect(page.getByText("search · completed")).toHaveCount(0);

  await child.locator("summary").click();
  await expect(child.getByText("search · completed")).toHaveCount(2);
  await expect(child.getByText("edit · completed")).toBeVisible();
  // The subagent's calls are not also rows of the parent timeline.
  await expect(group.locator(":scope > div > [data-event-id]")).toHaveCount(1);
  await page.screenshot({ path: process.env.SUBAGENT_SCREENSHOT || "test-results/subagent-nested.png", fullPage: true, animations: "disabled" });

  await child.locator("summary").click();
  await expect(child.getByText("search · completed")).toHaveCount(0);
});
