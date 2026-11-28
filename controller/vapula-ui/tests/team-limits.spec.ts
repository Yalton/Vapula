import { expect, test, type Page } from "./fixtures";

// GET /api/settings carries the server's team limits; the forms read them rather than copies of their own.
const SMALL = { team: { repos: 2, builders: 8, max_parallel: 3, instruction_length: 100 } };

/** Rewrite the limits in every GET /api/settings reply; null drops them, as an older server would. */
async function serveLimits(page: Page, limits: typeof SMALL | null) {
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const response = await route.fetch();
    const body = await response.json();
    if (limits) body.limits = limits;
    else delete body.limits;
    await route.fulfill({ response, json: body });
  });
  await page.route("**/api/repositories/resolve?*", async (route) => {
    const name = new URL(route.request().url()).searchParams.get("q");
    await route.fulfill({ json: { matches: [`yalt/${name}`], create_target: null } });
  });
}

async function signIn(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: "Projects" })).toBeVisible();
}

async function openTeamJobs(page: Page) {
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
}

async function newTeamJob(page: Page) {
  await openTeamJobs(page);
  await page.getByRole("button", { name: "New team job" }).click();
  const dialog = page.getByRole("dialog", { name: "New team job" });
  await expect(dialog.getByLabel("Max parallel pieces")).toHaveCount(1);  // the team has loaded
  return dialog;
}

test("the new team job form follows the server's limits", async ({ page }) => {
  await serveLimits(page, SMALL);
  await signIn(page);
  const dialog = await newTeamJob(page);
  await expect(dialog.getByLabel("What should the team build?")).toHaveAttribute("maxlength", "100");
  await expect(dialog.getByLabel("Max parallel pieces")).toHaveAttribute("max", "3");
  await expect(dialog.getByText("add up to 2 if the task spans repos")).toBeVisible();
  for (const name of ["limit-one", "limit-two"]) {
    await dialog.getByRole("textbox", { name: /Find (main|another) repository/ }).fill(name);
    await dialog.getByRole("button", { name: "Find", exact: true }).click();
    await expect(dialog.getByRole("button", { name: `Remove yalt/${name}` })).toBeVisible();
  }
  await expect(dialog.getByLabel("Find another repository")).toBeDisabled();
});

test("the default team and Change team follow the server's limits", async ({ page }) => {
  await serveLimits(page, SMALL);
  await signIn(page);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("tab", { name: "Default team" }).click();
  await expect(page.getByLabel("Max parallel pieces")).toHaveAttribute("max", "3");
  // Change team loads no settings of its own; a fresh page reaches it with nothing fetched yet.
  expect(await page.evaluate(async () => (await fetch("/api/threads", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: "team", instruction: "Team limits change test", repos: ["o/r"] }),
  })).status)).toBe(201);
  await page.reload();
  await openTeamJobs(page);
  await page.getByRole("button", { name: /Team limits change test/ }).first().click();
  await page.getByRole("button", { name: "Change team" }).click();
  const dialog = page.getByRole("dialog", { name: "Change team" });
  await expect(dialog.getByLabel("Max parallel pieces")).toHaveAttribute("max", "3");
  await dialog.getByLabel("Find another repository").fill("limit-two");
  await dialog.getByRole("button", { name: "Find", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Remove yalt/limit-two" })).toBeVisible();
  await expect(dialog.getByLabel("Find another repository")).toBeDisabled();
});

test("a settings reply without limits falls back to today's", async ({ page }) => {
  await serveLimits(page, null);
  await signIn(page);
  const dialog = await newTeamJob(page);
  await expect(dialog.getByLabel("What should the team build?")).toHaveAttribute("maxlength", "20000");
  await expect(dialog.getByLabel("Max parallel pieces")).toHaveAttribute("max", "8");
  await expect(dialog.getByText("add up to 5 if the task spans repos")).toBeVisible();
});
