import { expect, test } from "./fixtures";

test("maintained repos show pilot outcomes and can be stopped through a review PR", async ({ page }) => {
  let stopped = false;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [
      { number: 2, title: "Assess x/net", url: "https://gitea.test/acme/watchtower/issues/2",
        state: "not-applicable", summary: "Not applicable proposed; human review remains" },
      { number: 11, title: "Assess protobuf", url: "https://gitea.test/acme/watchtower/issues/11",
        state: "pending-default", summary: "Fix merged to integration; waiting for default-branch review" },
    ] } });
    if (route.request().method() === "DELETE") {
      stopped = true;
      return route.fulfill({ json: { repo: "acme/watchtower", pr_number: 8,
        pr_url: "https://gitea.test/acme/watchtower/pulls/8" } });
    }
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "acme/watchtower": { status: stopped ? "unenroll-pending" : "maintained", ecosystem: "go", modules: 145, deferred: 98,
        ...(stopped ? { unenroll_pr_number: 8, unenroll_pr_url: "https://gitea.test/acme/watchtower/pulls/8" } : {}),
        last_scan: "2026-10-15T12:00:00Z", events: [] },
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect(page.getByRole("heading", { name: "acme/watchtower" })).toBeVisible();
  await expect(page.getByText("Not applicable proposed; human review remains")).toBeVisible();
  await expect(page.getByText("Fix merged to integration; waiting for default-branch review")).toBeVisible();
  await expect(page.getByText("145 Go modules")).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Stop maintaining this repo" }).click();
  await expect(page.getByRole("link", { name: /Review unenrollment PR #8/ })).toBeVisible();
  await expect(page.getByText("New scans and worker launches are paused.", { exact: false })).toBeVisible();
  // Adding a repository is hidden until vap-ygek.2; its enrollment steps come back with it.
});

test("a Python repository is labelled by its ecosystem", async ({ page }) => {
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [] } });
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "acme/gradio": { status: "maintained", ecosystem: "python", modules: 12, deferred: 0, events: [] },
      "acme/legacy": { status: "maintained", modules: 4, deferred: 0, events: [] },
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect(page.getByText("12 Python packages")).toBeVisible();
  await page.getByRole("button", { name: /acme\/legacy/ }).click();
  await expect(page.getByText("4 dependencies")).toBeVisible();
  // Adding a repository is hidden until vap-ygek.2; its enrollment steps come back with it.
});

test("late issue responses cannot change the selected repository", async ({ page }) => {
  let releaseIssues: (() => Promise<void>) | undefined;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/issues")) {
      const first = url.pathname.includes("/first/");
      const reply = { issues: [{ number: first ? 1 : 2, title: first ? "First issue" : "Second issue",
        url: "https://gitea.test", state: "open", summary: first ? "First outcome" : "Second outcome" }] };
      if (first) return new Promise<void>((resolve) => {
        releaseIssues = async () => { await route.fulfill({ json: reply }); resolve(); };
      });
      return route.fulfill({ json: reply });
    }
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "acme/first": { status: "maintained", events: [] },
      "acme/second": { status: "maintained", events: [] },
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect.poll(() => Boolean(releaseIssues)).toBe(true);
  await page.getByRole("button", { name: /acme\/second/ }).click();
  await expect(page.getByText("Second outcome")).toBeVisible();
  await releaseIssues!();
  await expect(page.getByText("First outcome")).toHaveCount(0);
  // Adding a repository is hidden until vap-ygek.2; its enrollment steps come back with it.
});

test("adding a maintained repository is hidden until maintenance scans for real", async ({ page }) => {
  await page.route("**/api/maintenance/repos**", (route) => route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {} } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect(page.getByRole("note")).toHaveText("Adding repositories is off for now: dependency scans do not work yet.");
  await expect(page.getByText("Choose a maintained repository.")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Add repository" })).toHaveCount(0);
});

test("on a phone the maintained repos sit beside the rail, rows and refresh in view", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [] } });
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "acme/gradio": { status: "maintained", ecosystem: "python", modules: 12, deferred: 0, events: [] },
      "acme/watchtower": { status: "maintained", ecosystem: "go", modules: 145, deferred: 98, events: [] },
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  for (const name of [/acme\/gradio/, /acme\/watchtower/]) await expect(page.getByRole("button", { name })).toBeInViewport();
  await expect(page.getByRole("button", { name: /Refresh/ })).toBeInViewport();
  const rail = await page.getByRole("button", { name: "Maintained repos" }).boundingBox();
  const row = await page.getByRole("button", { name: /acme\/gradio/ }).boundingBox();
  expect(row!.x).toBeGreaterThanOrEqual(rail!.x + rail!.width);   // beside the rail, not below it
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
