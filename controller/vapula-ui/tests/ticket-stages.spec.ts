import { expect, test } from "./fixtures";

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Forge/ })).toBeVisible();
}

test("a bead run several times is one ticket that lists its runs", async ({ page }) => {
  // vap-ukce: a retry and a step up to another agent keep the bead's one thread; its runs come
  // from vap_attempts. Two runs on Forge, then Clio finished it.
  await signIn(page);
  await page.getByRole("button", { name: /Clio/ }).click();
  const ticket = page.getByRole("button", { name: /lab-21: Staged ticket/ });
  await expect(ticket).toHaveCount(1);
  await ticket.click();
  const runs = page.getByTestId("ticket-runs");
  await expect(runs.locator("summary")).toHaveText("3 runs · finished by Clio after 2 failed runs");
  await runs.locator("summary").click();
  await expect(page.getByRole("list", { name: "Runs" }).getByRole("listitem")).toHaveText([
    /^Run 1 · Forgefailed, ran again.*Model test-local-modelWhy verify failed: 2 tests fail$/,
    /^Run 2 · Forgefailedstarted.*Model test-local-modelWhy verify failed again$/,
    /^Run 3 · Clio(finished).*Model opus$/,
  ]);
  await page.screenshot({ path: process.env.TICKET_RUNS_SCREENSHOT || "test-results/ticket-runs.png", fullPage: true, animations: "disabled" });

  // A ticket run once lists no runs.
  await page.getByRole("button", { name: /Forge/ }).first().click();
  await page.getByRole("button", { name: /lab-7: Seeded ticket/ }).click();
  await expect(page.getByTestId("kickoff-prompt")).toBeVisible();
  await expect(page.getByTestId("ticket-runs")).toHaveCount(0);
});
