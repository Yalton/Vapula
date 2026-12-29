import { contrastWithPage } from "./contrast";
import { expect, test } from "./fixtures";

// vap-wulp: a blocked job missing a token went to an agent, and one an API
// client sent went back to it. Neither is in the owner's Inbox, and each
// job page says in plain words where its stop went.
const shots = process.env.STOP_ROUTE_SHOTS;

for (const view of [{ name: "desktop", width: 1440, height: 900 }, { name: "mobile", width: 390, height: 844 }]) {
  test(`a routed stop says where it went, not in the Inbox (${view.name})`, async ({ page }) => {
    await page.setViewportSize({ width: view.width, height: view.height });
    await page.goto("/");
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();

    await page.getByRole("button", { name: "Inbox" }).click();
    const inbox = page.getByRole("region", { name: "Inbox" });
    await expect(inbox.getByTestId("inbox-item").filter({ hasText: "Seeded blocked task" })).toBeVisible();
    await expect(inbox.getByTestId("inbox-item").filter({ hasText: "Seeded job missing a token" })).toHaveCount(0);
    await expect(inbox.getByTestId("inbox-item").filter({ hasText: "Seeded job from an API client" })).toHaveCount(0);

    await page.goto("/?contact=local&thread=d-seeded-to-agent");
    await expect(page.getByTestId("stop-route")).toHaveText("No action needed. A helper agent will pick this job up. It lacks a token or login; you hear about it only if no helper can provide that.");
    await expect(page.getByTestId("thread-summary")).toHaveCount(0);
    await expect(page.getByTestId("thread-reason")).not.toContainText("Retry");
    if (shots) await page.screenshot({ path: `${shots}/to-agent-${view.name}.png` });

    await page.goto("/?contact=local&thread=d-seeded-to-sender");
    await expect(page.getByTestId("stop-route")).toHaveText("No action needed. cibot, the program that sent this job, has the outcome and handles it.");
    if (shots) await page.screenshot({ path: `${shots}/to-sender-${view.name}.png` });
    // The note and its Details toggle stay readable in both themes.
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      expect(await contrastWithPage(page.getByTestId("stop-route"))).toBeGreaterThan(4.5);
      expect(await contrastWithPage(page.getByTestId("stop-route").locator("strong"))).toBeGreaterThan(4.5);
      expect(await contrastWithPage(page.getByTestId("thread-reason").locator("summary"))).toBeGreaterThan(4.5);
    }
    if (shots) await page.screenshot({ path: `${shots}/to-sender-${view.name}-light.png` });
  });
}
