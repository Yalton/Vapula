import { expect, test } from "./fixtures";

test("maintained repos show pilot outcomes and allow enrollment through a review PR", async ({ page }) => {
  let enrolled = false;
  let stopped = false;
  let submitted: Record<string, unknown> | null = null;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/preview")) return route.fulfill({ json: {
      repo: "yalt/another", default_branch: "main", ecosystem: "go", upstream: "", enrolled: false,
    } });
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [
      { number: 2, title: "Assess x/net", url: "https://gitea.test/yalt/watchtower/issues/2",
        state: "not-applicable", summary: "Not applicable proposed; human review remains" },
      { number: 11, title: "Assess protobuf", url: "https://gitea.test/yalt/watchtower/issues/11",
        state: "pending-default", summary: "Fix merged to integration; waiting for default-branch review" },
    ] } });
    if (route.request().method() === "POST") {
      submitted = route.request().postDataJSON();
      enrolled = true;
      return route.fulfill({ status: 201, json: { repo: "yalt/another", pr_number: 7,
        pr_url: "https://gitea.test/yalt/another/pulls/7" } });
    }
    if (route.request().method() === "DELETE") {
      stopped = true;
      return route.fulfill({ json: { repo: "yalt/watchtower", pr_number: 8,
        pr_url: "https://gitea.test/yalt/watchtower/pulls/8" } });
    }
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "yalt/watchtower": { status: stopped ? "unenroll-pending" : "maintained", ecosystem: "go", modules: 145, deferred: 98,
        ...(stopped ? { unenroll_pr_number: 8, unenroll_pr_url: "https://gitea.test/yalt/watchtower/pulls/8" } : {}),
        last_scan: "2026-10-15T12:00:00Z", events: [] },
      ...(enrolled ? { "yalt/another": { status: "pending", pr_number: 7,
        pr_url: "https://gitea.test/yalt/another/pulls/7", events: [] } } : {}),
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect(page.getByRole("heading", { name: "yalt/watchtower" })).toBeVisible();
  await expect(page.getByText("Not applicable proposed; human review remains")).toBeVisible();
  await expect(page.getByText("Fix merged to integration; waiting for default-branch review")).toBeVisible();
  await expect(page.getByText("145 Go modules")).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Stop maintaining this repo" }).click();
  await expect(page.getByRole("link", { name: /Review unenrollment PR #8/ })).toBeVisible();
  await expect(page.getByText("New scans and worker launches are paused.", { exact: false })).toBeVisible();

  await page.getByRole("button", { name: "Add repository" }).click();
  const dialog = page.getByRole("dialog", { name: "Add maintained repository" });
  await dialog.getByLabel("Repository").fill("yalt/another");
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect(dialog.getByText("protected main")).toBeVisible();
  await dialog.getByLabel("Security scan").selectOption("weekly");
  await dialog.getByLabel("Maximum new issues per scan (1–20)").fill("3");
  await dialog.getByRole("button", { name: "Propose enrollment" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "yalt/another" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Review enrollment PR #7/ })).toBeVisible();
  expect(submitted).toMatchObject({ repo: "yalt/another", settings: { security_scan: "weekly", max_new_issues: 3 } });
});

test("late issue and preview responses cannot change the selected repository", async ({ page }) => {
  let releaseIssues: (() => Promise<void>) | undefined;
  let releasePreview: (() => Promise<void>) | undefined;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/preview")) {
      const repo = url.searchParams.get("repo");
      if (repo === "yalt/first") return new Promise<void>((resolve) => {
        releasePreview = async () => { await route.fulfill({ json: {
          repo, default_branch: "main", ecosystem: "go", upstream: "", enrolled: false,
        } }); resolve(); };
      });
      return route.fulfill({ json: { repo: "yalt/second", default_branch: "main",
        ecosystem: "go", upstream: "", enrolled: false } });
    }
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
      "yalt/first": { status: "maintained", events: [] },
      "yalt/second": { status: "maintained", events: [] },
    } } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect.poll(() => Boolean(releaseIssues)).toBe(true);
  await page.getByRole("button", { name: /yalt\/second/ }).click();
  await expect(page.getByText("Second outcome")).toBeVisible();
  await releaseIssues!();
  await expect(page.getByText("First outcome")).toHaveCount(0);

  await page.getByRole("button", { name: "Add repository" }).click();
  const dialog = page.getByRole("dialog", { name: "Add maintained repository" });
  await dialog.getByLabel("Repository").fill("yalt/first");
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect.poll(() => Boolean(releasePreview)).toBe(true);
  await dialog.getByLabel("Repository").fill("yalt/second");
  await releasePreview!();
  await expect(dialog.getByText("yalt/first · GO · protected main")).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Propose enrollment" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect(dialog.getByText("yalt/second · GO · protected main")).toBeVisible();
});
