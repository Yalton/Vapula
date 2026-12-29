import { expect, test, type Page } from "./fixtures";

// The Other configuration tab reads in plain words (vap-f4r8): problems first, plain names,
// and variable names, paths and limits only behind one closed Technical details section.

async function openOther(page: Page) {
  await page.goto("/");
  const settings = page.getByRole("button", { name: "Settings", exact: true });
  await expect(page.getByLabel("Password").or(settings)).toBeVisible();
  if (await page.getByLabel("Password").isVisible()) {
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
  }
  await settings.click();
  await page.getByRole("tab", { name: "Other configuration" }).click();
  return page.getByRole("region", { name: "Other configuration" });
}

const shots = process.env.OTHER_CONFIG_SHOTS;

test("the page opens with plain names and keeps raw keys and paths behind Technical details", async ({ page }) => {
  test.setTimeout(90_000);  // the screenshots, when asked for, are slow under nice
  await page.setViewportSize({ width: 1440, height: 900 });
  const other = await openOther(page);
  await expect(other.getByLabel("Needs your attention")).toBeVisible();
  for (const name of ["Connections", "Sign-in and access", "Agents", "This service"])
    await expect(other.getByRole("region", { name })).toBeVisible();
  await expect(other.getByText("Code forge", { exact: true })).toBeVisible();
  const details = other.locator("details").filter({ hasText: "Technical details" });
  await expect(details).toHaveCount(1);
  await expect(details).not.toHaveAttribute("open", /.*/);
  // Nothing raw shows until it is opened.
  for (const raw of ["forge_url", "VAPULA_", "limits.", "settings.json", "/home/"])
    await expect(other.getByText(raw, { exact: false }).filter({ visible: true })).toHaveCount(0);
  // The overview fits on the first screen.
  const box = await other.getByRole("region", { name: "This service" }).boundingBox();
  expect(box!.y + box!.height).toBeLessThanOrEqual(900);
  if (shots) await page.screenshot({ path: `${shots}/populated-desktop.png` });
  await page.setViewportSize({ width: 390, height: 844 });
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  expect(overflow).toBe(false);
  if (shots) await page.screenshot({ path: `${shots}/populated-mobile.png`, fullPage: true });
  await page.setViewportSize({ width: 1440, height: 900 });
  await details.locator("summary").click();
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("forge_url");
  await expect(other.getByLabel("Job limit values", { exact: true })).toContainText("Wait for checks");
  if (shots) await page.screenshot({ path: `${shots}/technical-details.png`, fullPage: true });
  // The Agents group's control opens the Agents tab.
  await details.locator("summary").click();
  await other.getByRole("button", { name: "Change agents" }).click();
  await expect(page.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
});

test("problems come first, in plain sentences, and secrets never show", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/v1/config/effective", async (route) => {
    const body = await (await route.fetch()).json();
    for (const v of body.service) {
      if (v.key === "forge_token") v.value = "not set";
      if (v.key === "drill_frontier_out") v.value = "on: codex";
      if (v.key === "model_api_key") v.value = "sk-should-never-show";
    }
    body.service.push({ key: "new_thing_url", value: "http://example.test", source: "default" });
    await route.fulfill({ json: body });
  });
  await page.route((url) => url.pathname === "/api/operator-config", async (route) => {
    const body = await (await route.fetch()).json();
    body.password_configured = false;
    await route.fulfill({ json: body });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  const other = await openOther(page);
  const alert = other.getByRole("alert", { name: "Needs your attention" });
  await expect(alert).toContainText("No owner password is set.");
  await expect(alert).toContainText("no forge sign-in");
  await expect(alert).toContainText("treats Codex as out of usage");
  const alertBox = await alert.boundingBox();
  const groupBox = await other.getByRole("region", { name: "Connections" }).boundingBox();
  expect(alertBox!.y).toBeLessThan(groupBox!.y);
  if (shots) {
    await page.screenshot({ path: `${shots}/problems-desktop.png` });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: `${shots}/problems-mobile.png` });
    await page.setViewportSize({ width: 1440, height: 900 });
  }
  await other.getByText("Technical details", { exact: true }).click();
  await expect(other).not.toContainText("sk-should-never-show");
  // A key the page has no name for still reads as words.
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("New thing url");
});

test("with no agents and no clients the page still reads plainly", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/v1/config/effective", async (route) => {
    const body = await (await route.fetch()).json();
    body.agents = [];
    await route.fulfill({ json: body });
  });
  await page.route((url) => url.pathname === "/api/operator-config", async (route) => {
    const body = await (await route.fetch()).json();
    body.config.api_clients = []; body.config.coordination = { enabled: false, principals: [] };
    await route.fulfill({ json: body });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  const other = await openOther(page);
  await expect(other.getByRole("region", { name: "Agents" })).toContainText("No agents yet.");
  await expect(other.getByRole("region", { name: "Sign-in and access" })).toContainText("off");
  if (shots) await page.screenshot({ path: `${shots}/empty-desktop.png` });
});

// The usage drill was a settings-file edit; it now has a control on the Fleet tab, and the
// Other configuration page says it is on.
test("the usage drill is set on the Fleet tab and shows on Other configuration", async ({ page }) => {
  const other = await openOther(page);
  await expect(other.getByRole("region", { name: "This service" })).toContainText("Change it on the Fleet tab.");
  await page.getByRole("tab", { name: "Fleet" }).click();
  await page.getByRole("checkbox", { name: "Codex" }).check();
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved fleet settings");
  const saved = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(saved.drill_frontier_out).toEqual(["codex"]);
  await page.reload();
  await page.getByRole("tab", { name: "Other configuration" }).click();
  await expect(page.getByRole("alert", { name: "Needs your attention" })).toContainText("treats Codex as out of usage");
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByRole("checkbox", { name: "Codex" })).toBeChecked();
  await page.getByRole("checkbox", { name: "Codex" }).uncheck();
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved fleet settings");
  const cleared = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(cleared.drill_frontier_out ?? []).toEqual([]);
});
