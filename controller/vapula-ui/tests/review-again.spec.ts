import { expect, test } from "./fixtures";

// vap-iu4c: a job whose PR is open but whose review did not finish offers
// Review again, which reruns only the review, beside Retry, which reruns the
// whole job. A job with no PR does not offer it.
test("a job whose review failed offers Review again", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();

  await page.getByRole("button", { name: /Seeded review task/ }).click();
  await expect(page.getByTestId("state")).toHaveText("needs you");
  await expect(page.getByTestId("thread-reason")).toContainText("The reviewer did not finish");
  await expect(page.getByRole("link", { name: /PR #7/ })).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();

  // The real request would queue the job, and the test server's scheduler
  // would then start it; the server side is tested in Go (review_again_test.go).
  await page.route("**/api/threads/*/review-again", (route) => route.fulfill({ status: 200, json: { ok: true, state: "queued" } }));
  const asked = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/api/threads/d-seeded-review/review-again"));
  await page.getByRole("button", { name: "Review again" }).click();
  await asked;
});

test("a job with no pull request offers no Review again", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();

  await page.getByRole("button", { name: /Seeded blocked task/ }).click();
  await expect(page.getByTestId("state")).toHaveText("blocked");
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Review again" })).toHaveCount(0);
});
