import type { Locator } from "@playwright/test";
import { expect, test } from "./fixtures";

// contrastWithPage is the WCAG contrast ratio between the element's text colour
// and the first opaque background behind it.
async function contrastWithPage(el: Locator): Promise<number> {
  return el.evaluate((node) => {
    // Computed colours may be oklch(); a canvas pixel turns any CSS colour into RGBA.
    const ctx = document.createElement("canvas").getContext("2d")!;
    const rgb = (c: string) => {
      ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = c; ctx.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b, a / 255];
    };
    const lum = ([r, g, b]: number[]) => {
      const f = (v: number) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    let bg = [255, 255, 255];
    for (let n: Element | null = node as Element; n; n = n.parentElement) {
      const c = rgb(getComputedStyle(n).backgroundColor);
      if (c[3] > 0.9) { bg = c.slice(0, 3); break; }
    }
    const a = lum(rgb(getComputedStyle(node as Element).color)), b = lum(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  });
}

// vap-xw46: a stopped job leads with "Needs you" and one or two plain
// sentences; the worker's full report stays behind a closed Details section.
test("a blocked job leads with a plain summary and keeps its report behind Details", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Inbox" }).click();
  const entry = page.getByRole("region", { name: "Inbox" }).getByTestId("inbox-item").filter({ hasText: "Seeded blocked task" });
  await expect(entry.getByTestId("inbox-summary").locator("strong")).toHaveText("Needs you:");
  await expect(entry.getByTestId("inbox-summary")).toContainText("so Vapula stopped it for you to check");
  await expect(entry.getByTestId("inbox-summary")).not.toContainText("seeded answer");
  // The cue must stay readable in either theme: it once rendered pale yellow on white.
  expect(await contrastWithPage(entry.getByTestId("inbox-summary").locator("strong"))).toBeGreaterThan(4.5);
  await page.emulateMedia({ colorScheme: "light" });
  expect(await contrastWithPage(entry.getByTestId("inbox-summary").locator("strong"))).toBeGreaterThan(4.5);
  await page.emulateMedia({ colorScheme: "dark" });
  await entry.getByRole("button").first().click();

  const summary = page.getByTestId("thread-summary");
  await expect(summary.locator("strong")).toHaveText("Needs you:");
  expect(await contrastWithPage(summary.locator("strong"))).toBeGreaterThan(4.5);
  await expect(summary).toContainText("delete the job if it is right, or reply with what to change");
  await expect(page.getByRole("button", { name: "Delete chat" })).toBeVisible();
  const report = page.getByText("No change made: the seeded answer says no change is needed.");
  await expect(report).toBeHidden();
  await page.getByText("Details", { exact: true }).click();
  await expect(report).toBeVisible();
});
