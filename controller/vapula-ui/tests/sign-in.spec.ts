import { expect, Page, test } from "./fixtures";

// vap-c4f8: a signed-out provider is signed in again from the page. The sign-in itself runs through
// vapulad and the test backend's stand-in broker (scripts/playwright-backend.py), where the code
// "good#code" signs in. The stand-in has no provider status, so the list is given here: Claude
// signed out until the sign-in works.
async function signedOutClaude(page: Page) {
  let signedIn = false;
  await page.route("**/api/provider-sign-ins", (route) => route.fulfill({ json: { providers: [
    { provider: "claude", label: "Claude", state: signedIn ? "ok" : "needs-login", signed_out: !signedIn, can_sign_in: true, agents: ["Clio", "Nova"],
      waiting: signedIn ? [] : ["Clio"], switching: signedIn ? [] : ["Nova"] },
    { provider: "codex", label: "Codex (OpenAI)", state: "ok", signed_out: false, can_sign_in: true, agents: ["Nova", "Vector"] },
    { provider: "antigravity", label: "Gemini (Google Antigravity)", state: "unknown", signed_out: false, can_sign_in: false, agents: ["Gem"],
      steps: "A sign-in button for this provider is not available yet. Until there is one, it is signed in once in a terminal on the computer that runs the fleet; ask your agent session to do it." },
  ] } }));
  await page.route("**/api/sign-ins/**", async (route) => {
    const reply = await route.fetch();
    const body = await reply.json().catch(() => ({}));
    if (body.state === "done") signedIn = true;
    await route.fulfill({ response: reply, json: body });
  });
}

async function openSettings(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
}

test("Claude is signed in again from the Providers tab", async ({ page }) => {
  await signedOutClaude(page);
  await openSettings(page);
  await page.getByRole("tab", { name: "Providers" }).click();
  const claude = page.getByTestId("sign-in-claude");
  await expect(page.getByText("Sign-in expired")).toBeVisible();
  await expect(page.getByText("Used by Clio, Nova. Clio's jobs wait until you sign in again. Nova uses another provider meanwhile.")).toBeVisible();
  await expect(page.getByText("A sign-in button for this provider is not available yet.")).toBeVisible();

  await expect(claude.getByText("This signs Claude in for the whole fleet")).toHaveCount(0);
  await claude.getByRole("button", { name: "Sign in again" }).click();
  await expect(page.getByTestId("sign-in-state-claude")).toHaveText("Signing in again");
  const link = claude.getByRole("link", { name: /Open the Claude sign-in page/ });
  await expect(link).toHaveAttribute("href", "https://claude.com/cai/oauth/authorize?code=true&state=fixture");
  await expect(link).toHaveAttribute("target", "_blank");
  await claude.getByLabel("Paste the code the sign-in page shows:").fill("good#code");
  await claude.getByRole("button", { name: "Finish sign-in" }).click();
  await expect(claude.getByRole("status")).toHaveText("Signed in. Jobs waiting for this provider will continue by themselves.");
  await expect(page.getByTestId("sign-in-state-claude")).toHaveText("Signed in");
});

test("a wrong code says the old sign-in is unchanged and offers a new start", async ({ page }) => {
  await signedOutClaude(page);
  await openSettings(page);
  await page.getByRole("tab", { name: "Providers" }).click();
  const claude = page.getByTestId("sign-in-claude");
  await claude.getByRole("button", { name: "Sign in again" }).click();
  await claude.getByLabel("Paste the code the sign-in page shows:").fill("wrong#code");
  await claude.getByRole("button", { name: "Finish sign-in" }).click();
  await expect(claude.getByRole("status")).toContainText("The old sign-in is unchanged.");
  await expect(claude.getByRole("button", { name: "Start again" })).toBeVisible();
});

test("an attempt that ran out of time says so and offers a new start", async ({ page }) => {
  await signedOutClaude(page);
  await openSettings(page);
  await page.getByRole("tab", { name: "Providers" }).click();
  const claude = page.getByTestId("sign-in-claude");
  await claude.getByRole("button", { name: "Sign in again" }).click();
  await claude.getByLabel("Paste the code the sign-in page shows:").fill("late#code");
  await claude.getByRole("button", { name: "Finish sign-in" }).click();
  await expect(claude.getByRole("status")).toHaveText("The sign-in was not finished in time and was stopped. The old sign-in is unchanged. Start again.");
  await expect(claude.getByRole("button", { name: "Start again" })).toBeVisible();
});

test("Codex shows its one-time code", async ({ page }) => {
  await signedOutClaude(page);
  await openSettings(page);
  await page.getByRole("tab", { name: "Providers" }).click();
  const codex = page.getByTestId("sign-in-codex");
  await codex.getByRole("button", { name: "Sign in again" }).click();
  await expect(codex.getByTestId("device-code")).toHaveText("ABCD-12345");
  await expect(codex.getByRole("link", { name: /Open the Codex \(OpenAI\) sign-in page/ })).toHaveAttribute("href", "https://auth.openai.com/codex/device");
  await codex.getByRole("button", { name: "Cancel" }).click();
  await expect(codex.getByRole("status")).toHaveText("The sign-in was cancelled. The old sign-in is unchanged.");
});

test("an agent on a signed-out provider says so in plain words, with the button", async ({ page }) => {
  await signedOutClaude(page);
  await openSettings(page);
  await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Clio/ }).first().click();
  const notice = page.getByTestId("signed-out-claude");
  await expect(notice).toContainText("The Claude sign-in has expired, so Clio cannot use Claude until it is signed in again.");
  await expect(notice).toContainText("This signs Claude in for the whole fleet: Clio, Nova.");
  await expect(notice.getByRole("button", { name: "Sign in again" })).toBeVisible();
});

// vap-i6ch: the sign-in alert's link opens Settings on the Providers tab, through the login.
test("the sign-in alert's link opens the Providers tab", async ({ page }) => {
  await signedOutClaude(page);
  await page.goto("/settings?tab=providers");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("tab", { name: "Providers" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("sign-in-claude").getByRole("button", { name: "Sign in again" })).toBeVisible();
});

// vap-mcxm: Gemini signs in from the page too. Google's sign-in page ends on a page that shows a
// code; agy takes that code or the page's full address, and the page says so.
test("Gemini is signed in again from the Providers tab", async ({ page }) => {
  let signedIn = false;
  await page.route("**/api/provider-sign-ins", (route) => route.fulfill({ json: { providers: [
    { provider: "antigravity", label: "Gemini (Google Antigravity)", state: signedIn ? "ok" : "needs-login", signed_out: !signedIn,
      can_sign_in: true, agents: ["Gem"], waiting: signedIn ? [] : ["Gem"], switching: [] },
  ] } }));
  await page.route("**/api/sign-ins/**", async (route) => {
    const reply = await route.fetch();
    const body = await reply.json().catch(() => ({}));
    if (body.state === "done") signedIn = true;
    await route.fulfill({ response: reply, json: body });
  });
  await openSettings(page);
  await page.getByRole("tab", { name: "Providers" }).click();
  const gemini = page.getByTestId("sign-in-antigravity");
  await expect(page.getByText("A sign-in button for this provider is not available yet.")).toHaveCount(0);
  await gemini.getByRole("button", { name: "Sign in again" }).click();
  await expect(gemini.getByRole("link", { name: /Open the Gemini \(Google Antigravity\) sign-in page/ }))
    .toHaveAttribute("href", /^https:\/\/accounts\.google\.com\/o\/oauth2\/auth\?/);
  if (process.env.VAPULA_UI_CAPTURE) {
    for (const [w, h, name] of [[1440, 900, "desktop"], [390, 844, "mobile"]] as const) {
      await page.setViewportSize({ width: w, height: h });
      await gemini.scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${process.env.VAPULA_UI_CAPTURE}/gemini-signin-${name}.png` });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    }
  }
  await gemini.getByLabel("Paste the code the sign-in page shows, or the full address of the page it ends on:").fill("good#code");
  await gemini.getByRole("button", { name: "Finish sign-in" }).click();
  await expect(gemini.getByRole("status")).toHaveText("Signed in. Jobs waiting for this provider will continue by themselves.");
});
