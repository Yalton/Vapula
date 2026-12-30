import { expect, test } from "./fixtures";

// The left column (Inbox, Projects, agents, Settings) can be taller than a low window.
// A wheel over it must scroll it, so Settings at the bottom can always be reached.
for (const size of [{ width: 890, height: 600 }, { width: 1440, height: 560 }, { width: 390, height: 500 }]) {
  test(`the left column scrolls to Settings in a ${size.width}x${size.height} window`, async ({ page }) => {
    await page.setViewportSize(size);
    await page.goto("/");
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
    const nav = page.getByRole("navigation", { name: "Agents" });
    await expect(nav.getByRole("button", { name: /Forge/ })).toBeVisible();
    const settings = nav.getByRole("button", { name: "Settings" });
    await expect(settings).not.toBeInViewport();
    const box = (await nav.boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + 200);
    for (let i = 0; i < 10; i++) await page.mouse.wheel(0, 400);
    await expect(settings).toBeInViewport();
    await settings.click();
    await expect(page.getByRole("heading", { name: "Settings" }).first()).toBeVisible();
  });
}
