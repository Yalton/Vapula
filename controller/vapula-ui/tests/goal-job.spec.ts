import { expect, test } from "./fixtures";

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
}

test("submit a goal job from the new task form", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Goal UI check: make the benchmark faster");
  await page.getByLabel("Goal job").check();
  await page.getByLabel("Stop when").selectOption("metric");
  await page.getByLabel("Metric command").fill("python bench.py");
  await page.getByLabel("Target").fill("120");
  await page.getByLabel("Iterations", { exact: true }).fill("4");
  await page.getByLabel("Iterations that make the metric worse").selectOption("best");
  await expect(page.locator("#new-task-usage-gate")).toHaveCount(0);  // a goal job always keeps the gate
  const request = page.waitForRequest((r) => r.method() === "POST" && /\/api\/contacts\/[^/]+\/threads$/.test(r.url()));
  await page.getByRole("button", { name: "Start goal job" }).click();
  const sent = (await request).postDataJSON();
  expect(sent).toMatchObject({ past_usage_gate: "off", goal: {
    metric_command: "python bench.py", target: 120, direction: "min", keep: "best", max_iterations: 4, max_minutes: 480 } });
  expect(sent.goal).not.toHaveProperty("token_budget");  // blank: no token limit
  const goal = page.getByRole("region", { name: "Goal" });
  await expect(goal).toContainText("Stops when python bench.py prints ≤ 120");
  await expect(page.getByTestId("goal-caps")).toContainText("0/4 iterations");
  await expect(page.getByTestId("goal-caps")).toContainText(/· 0 tokens$/);
  await expect(page.locator("#thread-usage-gate")).toHaveCount(0);
});

test("a goal job shows each iteration", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded goal job/ }).click();
  await expect(page.getByTestId("goal-caps")).toContainText("3/4 iterations");  // the baseline is not one
  await expect(page.getByTestId("goal-iteration-0")).toContainText("Baseline");
  await expect(page.getByTestId("goal-iteration-0")).toContainText("0f1e2d3c4b · check failed · metric 180");
  await expect(page.getByTestId("goal-iteration-1")).toContainText("a1b2c3d4e5 · check failed · metric 150");
  await expect(page.getByTestId("goal-iteration-2")).toContainText("not committed: the agent finished with no change");
  await expect(page.getByTestId("goal-iteration-3")).toContainText("discarded: metric 160, worse than the best");
  await expect(page.getByRole("region", { name: "Goal" })).toContainText("Iterations that make the metric worse are discarded.");
  await expect(page.getByTestId("goal-iteration-4")).toContainText("running");
});

test("a blank metric target is sent unset, not as 0", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Goal UI check: blank target");
  await page.getByLabel("Goal job").check();
  await page.getByLabel("Stop when").selectOption("metric");
  await page.getByLabel("Metric command").fill("python bench.py");
  const request = page.waitForRequest((r) => r.method() === "POST" && /\/api\/contacts\/[^/]+\/threads$/.test(r.url()));
  await page.getByRole("button", { name: "Start goal job" }).click();
  expect((await request).postDataJSON().goal).not.toHaveProperty("target");
  await expect(page.getByRole("alert")).toContainText("target");
});
