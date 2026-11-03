import { expect, test, type Page } from "./fixtures";

async function openTrackRecord(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("tab", { name: "Track record" }).click();
}

test("the track record shows outcomes per risk, tier and model, read-only", async ({ page }) => {
  await openTrackRecord(page);
  const panel = page.getByRole("region", { name: "Track record" });
  await expect(panel.getByRole("status")).toContainText("2 closed pull requests since 2026-10-01; 1 still open");
  const risk = panel.getByRole("region", { name: "By risk" });
  const low = risk.getByRole("row", { name: /^low/ });
  await expect(low.getByRole("cell")).toHaveText(["1", "1", "0", "0", "0", "0", "100%", "100%", "45 min", "24"]);
  const high = risk.getByRole("row", { name: /^high/ });
  await expect(high.getByRole("cell").nth(2)).toHaveText("1");  // merged after owner commits
  await expect(high.getByRole("cell").nth(6)).toHaveText("0%");
  await expect(panel.getByRole("region", { name: "By tier" }).getByRole("rowheader")).toHaveText(["frontier", "local"]);
  await expect(panel.getByRole("region", { name: "By model" }).getByRole("rowheader"))
    .toHaveText(["seed-frontier-model", "seed-local-model"]);
  await expect(panel.getByRole("button")).toHaveCount(0);
  await expect(panel.getByRole("textbox")).toHaveCount(0);
});

test("an empty track record says so", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/track-record", (route) => route.fulfill({
    json: { settled: 0, open: 3, since: null, by_risk: [], by_tier: [], by_model: [] } }));
  await openTrackRecord(page);
  await expect(page.getByRole("region", { name: "Track record" }).getByRole("status"))
    .toHaveText("No closed fleet pull requests are recorded yet (3 still open).");
});
