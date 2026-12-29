import { expect, test } from "./fixtures";

// The note's dates are in the browser's zone; pin it so the expected days hold on any host.
test.use({ timezoneId: "America/Chicago" });

// vap-m8ue: a named model the provider refused runs as the provider's medium-tier model. The
// owner's setting stays, and the agent's model field says what runs instead. The list is given
// here; vapulad fills it from refusals and its periodic check of the providers' model lists.
test("a refused model shows the medium-tier model that runs instead", async ({ page }) => {
  await page.route("**/api/model-substitutes", (route) => route.fulfill({ json: { substitutes: [
    { provider: "codex", named: "gpt-5.6-terra", use: "gpt-6.2-sol", reason: "refused", since: "2026-12-28T20:00:00Z" },
  ] } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const agents = page.getByRole("region", { name: "Agent list" });

  await agents.getByRole("button", { name: /Nova/ }).first().click();
  const note = page.getByTestId("model-substitute");
  await expect(note).toHaveCount(1);
  await expect(note).toHaveText(/^Runs for now: gpt-6\.2-sol, a similar Codex model\.Codex refused GPT-5\.6-Terra on Dec\s28\. Vapula tries it again on Dec\s29\.Your choice is still saved\.$/);
  await expect(page.locator("#agent-model-codex")).toHaveValue("gpt-5.6-terra");

  await agents.getByRole("button", { name: /Vector/ }).first().click();
  await expect(page.getByTestId("model-substitute")).toContainText("Runs for now: gpt-6.2-sol");

  await agents.getByRole("button", { name: /Clio/ }).first().click();
  await expect(page.getByTestId("model-substitute")).toHaveCount(0);
});
