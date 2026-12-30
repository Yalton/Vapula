import { expect, test, type Page } from "./fixtures";

// The Other configuration tab reads in plain words (vap-f4r8): problems first, plain names,
// and variable names, addresses, paths and limits only behind one closed Technical details section.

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
  const other = page.getByRole("region", { name: "Other configuration" });
  await expect(other.getByRole("region", { name: "This service" })).toBeVisible();
  return other;
}

const shots = process.env.OTHER_CONFIG_SHOTS;

/** The whole page: the app scrolls inside <main>, so the viewport grows to its height first. */
async function fullShot(page: Page, name: string, width: number, height: number) {
  if (!shots) return;
  await page.setViewportSize({ width, height });
  const tall = await page.evaluate(() => document.querySelector("main")!.scrollHeight);
  await page.setViewportSize({ width, height: Math.max(height, tall) });
  await page.screenshot({ path: `${shots}/${name}.png` });
  await page.setViewportSize({ width, height });
}

/** Everything up to the closed Technical details line shows without scrolling. */
async function fitsFirstScreen(page: Page, other: ReturnType<Page["getByRole"]>) {
  const summary = other.locator("summary").filter({ hasText: "Technical details" });
  const box = await summary.boundingBox();
  expect(box!.y + box!.height).toBeLessThanOrEqual(900);
}

const rawText = /forge_url|VAPULA_|limits\.|settings\.json|\/home\/|\/tmp\/|\b\d{1,3}(\.\d{1,3}){3}\b|https?:\/\/|vapula (password|client-token|forge-token)|API client|principal/;

test("the page opens with plain names and keeps raw keys, addresses and paths behind Technical details", async ({ page }) => {
  test.setTimeout(90_000);  // the screenshots, when asked for, are slow under nice
  await page.setViewportSize({ width: 1440, height: 900 });
  const other = await openOther(page);
  await expect(other.getByLabel("Needs your attention")).toBeVisible();
  for (const name of ["Connections", "Sign-in and access", "Agents", "This service"])
    await expect(other.getByRole("region", { name })).toBeVisible();
  await expect(other.getByText("Code forge", { exact: true })).toBeVisible();
  const details = other.locator("details").filter({ has: page.locator("summary", { hasText: "Technical details" }) });
  await expect(details).toHaveCount(1);
  await expect(details).not.toHaveAttribute("open", /.*/);
  // Nothing raw shows until Technical details is opened: no keys, addresses, paths or commands.
  const shown = await other.evaluate((el) => (el as HTMLElement).innerText);
  expect(shown).not.toMatch(rawText);
  await fitsFirstScreen(page, other);
  // The sidebar's agents are the page's agents.
  await expect(other.getByRole("region", { name: "Agents" })).toContainText("Forge");
  // Only what the banner lists is marked for attention; optional items stay neutral.
  const banner = await other.getByLabel("Needs your attention").innerText();
  await expect(other.locator('li[data-tone="attention"]')).toHaveCount(banner.includes("Fleet forge sign-in") ? 1 : 0);
  await expect(other.locator('li[data-tone]').filter({ hasText: "GitHub sign-in" })).toHaveAttribute("data-tone", "neutral");
  if (shots) await page.screenshot({ path: `${shots}/populated-desktop.png` });
  await fullShot(page, "populated-desktop-full", 1440, 900);
  await page.setViewportSize({ width: 390, height: 844 });
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  expect(overflow).toBe(false);
  await fullShot(page, "populated-mobile-full", 390, 844);
  await page.setViewportSize({ width: 1440, height: 900 });
  await details.locator("summary").click();
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("forge_url");
  await expect(other.getByLabel("Job limit values", { exact: true })).toContainText("Wait for checks");
  await fullShot(page, "technical-open-desktop-full", 1440, 900);
  await fullShot(page, "technical-open-mobile-full", 390, 844);
  // The Agents group's control opens the Agents tab.
  await details.locator("summary").click();
  await other.getByRole("button", { name: "Change agents" }).click();
  await expect(page.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
});

test("problems come first, in plain sentences, agree with the rows, and secrets never show", async ({ page }) => {
  test.setTimeout(90_000);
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
  await expect(alert).toContainText("Owner password is not set.");
  await expect(alert).toContainText("Fleet forge sign-in is not set");
  await expect(alert).toContainText("treats Codex as out of usage");
  const alertBox = await alert.boundingBox();
  const groupBox = await other.getByRole("region", { name: "Connections" }).boundingBox();
  expect(alertBox!.y).toBeLessThan(groupBox!.y);
  // Each listed problem marks its row, and nothing else is marked.
  const marked = other.locator('li[data-tone="attention"]');
  await expect(marked).toHaveCount(3);
  // The banner uses the rows' own names.
  for (const name of ["Owner password", "Fleet forge sign-in", "Usage drill"]) {
    await expect(marked.filter({ hasText: name })).toHaveCount(1);
    await expect(alert).toContainText(`${name} is`);
  }
  // A long name keeps its state on the same line.
  const sessions = other.locator("li[data-tone]").filter({ hasText: "Agent sessions" });
  const [title, pill] = [sessions.locator("span").first(), sessions.locator("span").nth(1)];
  expect(Math.abs((await title.boundingBox())!.y - (await pill.boundingBox())!.y)).toBeLessThan(8);
  await fitsFirstScreen(page, other);
  if (shots) await page.screenshot({ path: `${shots}/problems-desktop.png` });
  await fullShot(page, "problems-mobile-full", 390, 844);
  await other.getByText("Technical details", { exact: true }).click();
  await expect(other).not.toContainText("sk-should-never-show");
  // A key the page has no name for still reads as words.
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("New thing url");
  await fullShot(page, "problems-technical-open-desktop-full", 1440, 900);
});

test("with no agents and no programs the page still reads plainly", async ({ page }) => {
  await openOther(page);  // signs in first; the empty replies below start with the next load
  await page.route((url) => url.pathname === "/api/contacts", (route) => route.fulfill({ json: [] }));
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
  await page.goto("/settings?tab=other");
  const other = page.getByRole("region", { name: "Other configuration" });
  await expect(other.getByRole("region", { name: "Agents" })).toContainText("No agents yet.");
  await expect(other.getByRole("region", { name: "Sign-in and access" })).toContainText("none yet");
  await expect(other.getByRole("region", { name: "Sign-in and access" })).toContainText("off");
  await fitsFirstScreen(page, other);
  if (shots) await page.screenshot({ path: `${shots}/empty-desktop.png` });
  await fullShot(page, "empty-mobile-full", 390, 844);
});

// The usage drill was a settings-file edit; it now has its own block on the Fleet tab, and the
// Other configuration page says it is on.
test("the usage drill is set on the Fleet tab and shows on Other configuration", async ({ page }) => {
  const other = await openOther(page);
  await expect(other.getByRole("region", { name: "This service" })).toContainText("Change it on the Fleet tab.");
  await page.getByRole("tab", { name: "Fleet" }).click();
  const drill = page.getByRole("group", { name: "Usage drill" });
  await drill.getByRole("checkbox", { name: "Codex" }).check();
  // The Reviews card has its own button of that name, which saves the same; this is the one at the bottom.
  const save = page.getByRole("button", { name: "Save fleet settings" }).last();
  await save.click();
  await expect(page.getByRole("status").filter({ hasText: "Saved fleet settings" })).toBeVisible();
  const saved = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(saved.drill_frontier_out).toEqual(["codex"]);
  await page.reload();
  await page.getByRole("tab", { name: "Other configuration" }).click();
  await expect(page.getByRole("alert", { name: "Needs your attention" })).toContainText("treats Codex as out of usage");
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(drill.getByRole("checkbox", { name: "Codex" })).toBeChecked();
  if (shots) await drill.screenshot({ path: `${shots}/fleet-drill-block.png` });
  await drill.getByRole("checkbox", { name: "Codex" }).uncheck();
  await save.click();
  await expect(page.getByRole("status").filter({ hasText: "Saved fleet settings" })).toBeVisible();
  const cleared = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(cleared.drill_frontier_out ?? []).toEqual([]);
});

// An agent on Auto is described from its saved settings: the providers it picks from, in the
// fleet's order, and its own job limit; a pinned agent says what it runs (owner review, 2026-12-29).
test("an agent on Auto says which providers it picks from, from its real settings", async ({ page }) => {
  const other = await openOther(page);
  const settings = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings);
  const order: string[] = settings.fleet.fallback_order?.length ? settings.fleet.fallback_order : ["claude", "antigravity", "codex", "local"];
  const names: Record<string, string> = { claude: "Claude", codex: "Codex", antigravity: "Gemini" };
  const card = other.getByRole("region", { name: "Agents" });
  type Saved = { name: string; archived: boolean; max_concurrent?: number;
    engine: { runtime: string; provider: string; model?: string; models?: Record<string, string>; fallback_model?: string } };
  const auto = (settings.agents as Saved[]).filter((a) => !a.archived && (a.engine.runtime === "auto" || !a.engine.runtime || a.engine.provider === "frontier"));
  expect(auto.length).toBeGreaterThan(0);
  for (const a of auto) {
    const row = card.getByRole("listitem").filter({ hasText: a.name });
    await expect(row).toContainText(`${a.name} picks`);
    await expect(row).not.toContainText("runs Claude Code on Claude");
    for (const p of order.filter((p) => p !== "local" && a.engine.models?.[p]))
      await expect(row).toContainText(`${names[p] ?? p} (${a.engine.models![p]})`);
    if (a.max_concurrent) await expect(row).toContainText(`up to ${a.max_concurrent} job`);
  }
  // A changed setting changes the line: give the first Auto agent its own limit.
  const first = auto[0];
  await page.route((url) => url.pathname === "/api/settings", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const body = await (await route.fetch()).json();
    body.settings.agents.find((x: Saved) => x.name === first.name).max_concurrent = 7;
    await route.fulfill({ json: body });
  });
  await page.goto("/settings?tab=other");
  await expect(page.getByRole("region", { name: "Agents" }).getByRole("listitem").filter({ hasText: first.name }))
    .toContainText("up to 7 jobs at once");
});
