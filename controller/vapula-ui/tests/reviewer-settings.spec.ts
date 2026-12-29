import { expect, test, type Page } from "./fixtures";

// vap-52rg: the Fleet page sets who reviews and the model each provider reviews on. The default
// is the provider's medium-tier model, shown and never saved; a choice survives a reload.
async function openFleet(page: Page) {
  await page.goto("/");
  const settings = page.getByRole("button", { name: "Settings", exact: true });
  await expect(page.getByLabel("Password").or(settings)).toBeVisible();
  if (await page.getByLabel("Password").isVisible()) {
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
  }
  await settings.click();
  await page.getByRole("tab", { name: "Fleet" }).click();
  return page.getByRole("group", { name: "Reviews" });
}

test("the reviewer and each provider's review model save and survive a reload", async ({ page }) => {
  let reviews = await openFleet(page);
  const claude = reviews.getByLabel("Claude reviews on");
  const codex = reviews.getByLabel("Codex reviews on");
  await expect(reviews.getByLabel("Who reviews")).toHaveValue("");
  await expect(claude).toHaveValue("");
  await expect(claude.locator("option").first()).toHaveText(/sonnet.* \(default\)$/i);
  await expect(codex.locator("option").first()).toHaveText(/sol.* \(default\)$/i);
  await expect(reviews.getByText("saved with the Save fleet settings button", { exact: false })).toBeVisible();
  await expect(reviews.getByText(/^The default is .*sonnet.*, Claude's medium model\.$/i)).toBeVisible();
  await expect(claude.locator(`option[value="claude-haiku-4-5-20251001"]`)).toHaveText("Claude Haiku 4.5");
  const labels = await reviews.locator("label").allTextContents();
  expect(labels.filter((l) => l.endsWith("reviews on"))).toEqual(["Claude reviews on", "Gemini reviews on", "Codex reviews on"]);

  await reviews.getByLabel("Who reviews").selectOption({ label: "Nova" });
  await claude.selectOption("claude-haiku-4-5-20251001");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByText("Saved fleet settings")).toBeVisible();
  const saved = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(saved.review_agents).toEqual({ "*": "frontier" });
  expect(saved.review_models).toEqual({ claude: "claude-haiku-4-5-20251001" });

  await page.reload();
  reviews = await openFleet(page);
  await expect(reviews.getByLabel("Who reviews")).toHaveValue("frontier");
  await expect(reviews.getByLabel("Claude reviews on")).toHaveValue("claude-haiku-4-5-20251001");
  await expect(reviews.getByLabel("Codex reviews on")).toHaveValue("");

  // Back to the defaults, which saves no review model at all.
  await reviews.getByLabel("Who reviews").selectOption("");
  await reviews.getByLabel("Claude reviews on").selectOption("");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByText("Saved fleet settings")).toBeVisible();
  const cleared = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(cleared.review_models ?? {}).toEqual({});
  expect(cleared.review_agents ?? {}).toEqual({});
});
