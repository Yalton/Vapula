import { expect, test } from "./fixtures";

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Forge/ })).toBeVisible();
}

test("a bead run several times is one ticket whose stages each open their own run", async ({ page }) => {
  // vap-z0az: one build on Local, then a repair, a review and a review repair on Frontier.
  await signIn(page);
  const group = page.getByTestId("ticket-group").filter({ hasText: "#21 Staged ticket" });
  await expect(group).toHaveCount(1);
  await expect(group).toContainText("4 runs");
  await expect(group).toContainText("4M tokens");
  await page.getByRole("button", { name: "Show 4 stages" }).click();
  const stages = page.getByRole("list", { name: "Stages" }).getByRole("button");
  await expect(stages).toHaveText([/^Build.*local.*Candidate needs repair/, /^Repair.*frontier/,
    /^Review.*frontier.*finished/, /^Review repair.*broker refused 11 requests.*2\.8M/]);
  const opened = page.waitForResponse((r) => r.url().endsWith("/api/threads/t-stage-review"));
  await stages.nth(2).click();
  await opened;
  await expect(stages.nth(2)).toHaveAttribute("aria-current", "page");
  await expect(page.getByText(/discuss on the Gitea issue/)).toBeVisible();
  // The older single-run tickets, with no stage recorded, still show as before.
  await expect(page.getByRole("button", { name: /lab-7: Seeded ticket/ })).toBeVisible();
});
