import { expect, test } from "./fixtures";

// Enrollment is hidden until vap-ygek.2 makes maintenance real; turn these back on with it.
test.skip("maintained repos show pilot outcomes and allow enrollment through a review PR", async ({ page }) => {
  let enrolled = false;
  let stopped = false;
  let submitted: Record<string, unknown> | null = null;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/preview")) return route.fulfill({ json: {
      repo: "acme/another", default_branch: "main", ecosystem: "go", ecosystems_available: ["go"],
      verify_command: "", upstream: "", enrolled: false,
    } });
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [
      { number: 2, title: "Assess x/net", url: "https://gitea.test/acme/watchtower/issues/2",
        state: "not-applicable", summary: "Not applicable proposed; human review remains" },
      { number: 11, title: "Assess protobuf", url: "https://gitea.test/acme/watchtower/issues/11",
        state: "pending-default", summary: "Fix merged to integration; waiting for default-branch review" },
    ] } });
    if (route.request().method() === "POST") {
      submitted = route.request().postDataJSON();
      enrolled = true;
      return route.fulfill({ status: 201, json: { repo: "acme/another", pr_number: 7,
        pr_url: "https://gitea.test/acme/another/pulls/7" } });
    }
    if (route.request().method() === "DELETE") {
      stopped = true;
      return route.fulfill({ json: { repo: "acme/watchtower", pr_number: 8,
        pr_url: "https://gitea.test/acme/watchtower/pulls/8" } });
    }
    return route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {
      "acme/watchtower": { status: stopped ? "unenroll-pending" : "maintained", ecosystem: "go", modules: 145, deferred: 98,
        ...(stopped ? { unenroll_pr_number: 8, unenroll_pr_url: "https://gitea.test/acme/watchtower/pulls/8" } : {}),
        last_scan: "2026-10-15T12:00:00Z", events: [] },
      ...(enrolled ? { "acme/another": { status: "pending", pr_number: 7,
        pr_url: "https://gitea.test/acme/another/pulls/7", events: [] } } : {}),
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

  await page.getByRole("button", { name: "Add repository" }).click();
  const dialog = page.getByRole("dialog", { name: "Add maintained repository" });
  await dialog.getByLabel("Repository").fill("acme/another");
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect(dialog.getByText("protected main")).toBeVisible();
  await expect(dialog.getByLabel("Verify command")).toHaveCount(0);
  await dialog.getByLabel("Security scan").selectOption("weekly");
  await dialog.getByLabel("Maximum new issues per scan (1–20)").fill("3");
  await dialog.getByRole("button", { name: "Propose enrollment" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "acme/another" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Review enrollment PR #7/ })).toBeVisible();
  expect(submitted).toMatchObject({ repo: "acme/another", settings: { security_scan: "weekly", max_new_issues: 3, ecosystem: "go" } });
  expect((submitted as unknown as { settings: Record<string, unknown> }).settings).not.toHaveProperty("verify_command");
});

// Enrollment is hidden until vap-ygek.2 makes maintenance real; turn these back on with it.
test.skip("a Python repository is labelled by its ecosystem and enrolls with a verify command", async ({ page }) => {
  let submitted: { repo: string; settings: Record<string, unknown> } | null = null;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/preview")) return route.fulfill({ json: {
      repo: "acme/mixed", default_branch: "main", ecosystem: null, ecosystems_available: ["go", "python"],
      verify_command: "python -m compileall -q .", upstream: "", enrolled: false,
    } });
    if (url.pathname.endsWith("/issues")) return route.fulfill({ json: { issues: [] } });
    if (route.request().method() === "POST") {
      submitted = route.request().postDataJSON();
      return route.fulfill({ status: 201, json: { repo: "acme/mixed", pr_number: 3,
        pr_url: "https://gitea.test/acme/mixed/pulls/3" } });
    }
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

  await page.getByRole("button", { name: "Add repository" }).click();
  const dialog = page.getByRole("dialog", { name: "Add maintained repository" });
  await dialog.getByLabel("Repository").fill("acme/mixed");
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect(dialog.getByText("acme/mixed · GO + PYTHON · protected main")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Propose enrollment" })).toBeDisabled();
  await expect(dialog.getByText("Choose an ecosystem to propose enrollment.")).toBeVisible();
  await dialog.getByLabel("Ecosystem").selectOption("python");
  await expect(dialog.getByText("Choose an ecosystem to propose enrollment.")).toHaveCount(0);
  const verify = dialog.getByLabel("Verify command", { exact: true });
  await expect(verify).toHaveValue("python -m compileall -q .");
  await expect(verify).toHaveAccessibleDescription("The fleet runs this to check each dependency fix.");
  await verify.fill("");
  await expect(dialog.getByText("Enter a verify command to propose enrollment.")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Propose enrollment" })).toBeDisabled();
  await dialog.getByLabel("Verify command").fill("python -m compileall -q main.py modules");
  await dialog.getByRole("button", { name: "Propose enrollment" }).click();
  await expect(dialog).toHaveCount(0);
  expect(submitted).toMatchObject({ repo: "acme/mixed", settings: {
    ecosystem: "python", verify_command: "python -m compileall -q main.py modules" } });
});

// Enrollment is hidden until vap-ygek.2 makes maintenance real; turn these back on with it.
test.skip("late issue and preview responses cannot change the selected repository", async ({ page }) => {
  let releaseIssues: (() => Promise<void>) | undefined;
  let releasePreview: (() => Promise<void>) | undefined;
  await page.route("**/api/maintenance/repos**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/preview")) {
      const repo = url.searchParams.get("repo");
      if (repo === "acme/first") return new Promise<void>((resolve) => {
        releasePreview = async () => { await route.fulfill({ json: {
          repo, default_branch: "main", ecosystem: "go", ecosystems_available: ["go"], verify_command: "",
          upstream: "", enrolled: false,
        } }); resolve(); };
      });
      return route.fulfill({ json: { repo: "acme/second", default_branch: "main",
        ecosystem: "go", ecosystems_available: ["go"], verify_command: "", upstream: "", enrolled: false } });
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

  await page.getByRole("button", { name: "Add repository" }).click();
  const dialog = page.getByRole("dialog", { name: "Add maintained repository" });
  await dialog.getByLabel("Repository").fill("acme/first");
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect.poll(() => Boolean(releasePreview)).toBe(true);
  await dialog.getByLabel("Repository").fill("acme/second");
  await releasePreview!();
  await expect(dialog.getByText("acme/first · GO · protected main")).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Propose enrollment" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Check repository" }).click();
  await expect(dialog.getByText("acme/second · GO · protected main")).toBeVisible();
});

test("adding a maintained repository is hidden until maintenance scans for real", async ({ page }) => {
  await page.route("**/api/maintenance/repos**", (route) => route.fulfill({ json: { gitea_url: "https://gitea.test", repos: {} } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Maintained repos" }).click();
  await expect(page.getByText("Adding repositories is turned off for now", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "Add repository" })).toHaveCount(0);
});
