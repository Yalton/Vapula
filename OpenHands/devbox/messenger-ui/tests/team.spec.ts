import { expect, test, type Page } from "@playwright/test";

async function newTeamJob(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: "New team job" }).click();
}

test("a team job starts from the Team jobs list", async ({ page }) => {
  await newTeamJob(page);
  await page.getByLabel("What should the team build?").fill("Add a lobby");
  await page.getByRole("checkbox", { name: "yalt/agent-integration-lab" }).check();
  // team-settings.spec leaves an archived agent in the saved team; trade it for live ones.
  await page.getByText("Team", { exact: true }).click();
  await page.getByLabel("Piece reviewer").selectOption("local");
  const stale = page.getByRole("checkbox", { name: /\(unavailable\)/ });
  while (await stale.count() > 0) await stale.first().click();  // an unchecked unavailable builder leaves the list
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByRole("button", { name: /Add a lobby/ })).toHaveAttribute("aria-current", "page");
});

test("a field error from the server shows under its field", async ({ page }) => {
  await newTeamJob(page);
  await page.getByLabel("What should the team build?").fill("x");
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByTestId("error-repos")).toHaveText("Choose between one and 5 repositories.");
});
