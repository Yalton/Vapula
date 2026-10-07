import { expect, test, type Page } from "@playwright/test";

// A known default team of live direct agents, whatever earlier specs saved.
const TEAM = { lead: "frontier", builders: ["local"], piece_reviewer: "local", final_reviewer: "frontier", max_parallel: 1 };

async function openTeamJobs(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  const teamJobs = page.getByRole("button", { name: "Team jobs" });
  await expect(teamJobs).toBeVisible();  // signed in: the settings calls below carry the session
  expect(await page.evaluate(async (team) => {
    const { settings } = await (await fetch("/api/settings")).json();
    return (await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: { ...settings, team }, version: settings.version }) })).status;
  }, TEAM)).toBe(200);
  await teamJobs.click();
}

test("a team job starts from the Team jobs list", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Add a lobby");
  await page.getByRole("checkbox", { name: "yalt/agent-integration-lab" }).check();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByRole("button", { name: /Add a lobby/ })).toHaveAttribute("aria-current", "page");
});

test("a field error from the server shows under its field", async ({ page }) => {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("x");
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByTestId("error-repos")).toHaveText("Choose between one and 5 repositories.");
});

test("each team job shows how many of its pieces have merged", async ({ page }) => {
  await openTeamJobs(page);
  await expect(page.getByRole("button", { name: /Seeded team job/ })).toContainText("1/2 pieces merged");
});
