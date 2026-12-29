import { expect, Page, test } from "./fixtures";

// vap-xkla: Nova's Gemini (Google Antigravity) model. The test backend has no Antigravity sign-in, so
// vapulad offers the known Gemini models and says it is signed out, and the page shows the sign-in
// button; a list that cannot be loaded opens a text field. Nova is put back as it was.
test.describe.configure({ mode: "serial" });

const FIELD = "Gemini (Google Antigravity) model (optional)";
const TYPED = "Custom model ID (antigravity)";

async function openNova(page: Page) {
  await page.goto("/");
  const settings = page.getByRole("button", { name: "Settings", exact: true });
  await expect(page.getByLabel("Password").or(settings)).toBeVisible();
  if (await page.getByLabel("Password").isVisible()) {
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
  }
  await settings.click();
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Nova/ }).first().click();
  await expect(page.getByLabel(FIELD)).toBeVisible();
}

async function save(page: Page) {
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Nova");
}

async function capture(page: Page, name: string) {
  const dir = process.env.VAPULA_UI_CAPTURE;
  if (!dir) return;
  for (const [w, h, size] of [[1440, 900, "desktop"], [390, 844, "mobile"]] as const) {
    await page.setViewportSize({ width: w, height: h });
    await page.getByLabel(FIELD).scrollIntoViewIfNeeded();
    await page.screenshot({ path: `${dir}/${name}-${size}.png` });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
  await page.setViewportSize({ width: 1280, height: 720 });
}

test("Nova picks gemini-3.8-flash-medium from the list, and it stays after a reload", async ({ page }) => {
  await openNova(page);
  const field = page.getByLabel(FIELD);
  await expect(field.locator("option[value='gemini-3.8-flash-medium']")).toHaveText("gemini-3.8-flash-medium");
  // The backend's own reply (no stand-in): no sign-in, so the sign-in button shows with the known models.
  await expect(page.getByTestId("signed-out-antigravity").getByRole("button", { name: "Sign in again" })).toBeVisible();
  await field.selectOption("gemini-3.8-flash-medium");
  await expect(page.getByLabel(TYPED)).toHaveCount(0);
  await save(page);
  await page.reload();
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Nova/ }).first().click();
  await expect(page.getByLabel(FIELD)).toHaveValue("gemini-3.8-flash-medium");
});

test("signed in, the list is agy's Gemini models and the known ones, and the pick shows plainly", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models" && url.searchParams.get("provider") === "antigravity",
    (route) => route.fulfill({ json: { error: "", models: ["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-medium", "gemini-3.8-flash-medium"]
      .map((id) => ({ id, name: id })) } }));
  await page.route("**/api/provider-sign-ins", (route) => route.fulfill({ json: { providers: [
    { provider: "antigravity", label: "Gemini (Google Antigravity)", state: "ok", signed_out: false, can_sign_in: true, agents: ["Gem", "Nova"] },
  ] } }));
  await openNova(page);
  const field = page.getByLabel(FIELD);
  await expect(field).toHaveValue("gemini-3.8-flash-medium");
  await expect(field.locator("option")).toHaveText(["Not set (off)", "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-medium", "gemini-3.8-flash-medium", "Other…"]);
  await expect(page.getByTestId("signed-out-antigravity")).toHaveCount(0);
  await expect(page.getByLabel(TYPED)).toHaveCount(0);
  await capture(page, "gemini-picked");
});

test("a Gemini list that cannot be loaded opens a text field, and a typed model saves", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models" && url.searchParams.get("provider") === "antigravity",
    (route) => route.fulfill({ status: 502, json: { error: "the server is restarting" } }));
  await openNova(page);
  const typed = page.getByLabel(TYPED);
  await expect(typed).toBeVisible();
  await expect(typed).toHaveValue("gemini-3.8-flash-medium");
  await expect(page.getByText("Vapula could not load the model list (the server is restarting), so type the model name.")).toBeVisible();
  await typed.fill("gemini-4-neon-medium");
  await save(page);
  await page.reload();
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Nova/ }).first().click();
  await expect(page.getByLabel(TYPED)).toHaveValue("gemini-4-neon-medium");
  await capture(page, "gemini-unlisted");
});

test("signed out, the field still takes a typed model and shows the sign-in button", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models" && url.searchParams.get("provider") === "antigravity",
    (route) => route.fulfill({ json: { models: [], error: "Vapula could not read the full Gemini model list: Gemini (Google Antigravity) is not signed in on the computer that runs the fleet.", signed_out: true } }));
  await page.route("**/api/provider-sign-ins", (route) => route.fulfill({ json: { providers: [
    { provider: "antigravity", label: "Gemini (Google Antigravity)", state: "needs-login", signed_out: true, can_sign_in: true,
      agents: ["Gem", "Nova"], waiting: ["Gem"], switching: ["Nova"] },
  ] } }));
  await openNova(page);
  const notice = page.getByTestId("signed-out-antigravity");
  await expect(notice).toContainText("The Gemini (Google Antigravity) sign-in has expired, so Nova cannot use Gemini (Google Antigravity) until it is signed in again.");
  await expect(notice.getByRole("button", { name: "Sign in again" })).toBeVisible();
  await expect(page.getByLabel(TYPED)).toHaveValue("gemini-4-neon-medium");
  await expect(page.getByText("Gemini (Google Antigravity) cannot list its models until it is signed in again. Type the model name above; it is saved with the agent.")).toBeVisible();
  await capture(page, "gemini-signed-out");
});

test("an optional field with no list starts as a text field, empty meaning off", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models" && url.searchParams.get("provider") === "antigravity",
    (route) => route.fulfill({ json: { models: [], error: "Vapula has no model list for Gemini (Google Antigravity), so type the model name." } }));
  await openNova(page);
  await page.getByLabel(FIELD).selectOption("");
  await save(page);
  await page.reload();
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Nova/ }).first().click();
  const typed = page.getByLabel(TYPED);
  await expect(typed).toBeVisible();
  await expect(typed).toHaveValue("");
  await expect(typed).toHaveAttribute("placeholder", "Not set (off): type a model name to turn it on");
});
