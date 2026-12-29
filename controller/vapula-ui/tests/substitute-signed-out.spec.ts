import { expect, test } from "./fixtures";

test.use({ timezoneId: "America/Chicago" });

// vap-m8ue with vap-c4f8: a model field whose provider is signed out runs no model at all, so it
// shows the sign-in notice alone; a substitute note beside it would say a model runs.
test("a signed-out provider shows the sign-in notice and not the substitute note", async ({ page }) => {
  await page.route("**/api/model-substitutes", (route) => route.fulfill({ json: { substitutes: [
    { provider: "codex", named: "gpt-5.6-terra", use: "gpt-6.2-sol", reason: "refused", since: "2026-12-28T20:00:00Z" },
  ] } }));
  await page.route("**/api/provider-sign-ins", (route) => route.fulfill({ json: { providers: [
    { provider: "codex", label: "Codex (OpenAI)", state: "needs-login", signed_out: true, can_sign_in: true, agents: ["Nova", "Vector"],
      waiting: [], switching: ["Nova"] },
  ] } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Nova/ }).first().click();
  await expect(page.getByTestId("signed-out-codex").first()).toBeVisible();
  await expect(page.getByTestId("model-substitute")).toHaveCount(0);
  if (process.env.VAPULA_UI_CAPTURE) {
    const field = page.locator("#agent-model-codex").locator("xpath=ancestor::*[.//*[@data-testid='signed-out-codex']][1]");
    await field.scrollIntoViewIfNeeded();
    for (const [w, h] of [[1440, 900], [390, 844]]) {
      await page.setViewportSize({ width: w, height: h });
      await field.scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${process.env.VAPULA_UI_CAPTURE}/combined-${w}.png` });
      await field.screenshot({ path: `${process.env.VAPULA_UI_CAPTURE}/combined-field-${w}.png` });
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
      expect(overflow).toBe(false);
    }
  }
});
