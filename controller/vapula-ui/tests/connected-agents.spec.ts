import { expect, test } from "./fixtures";
import type { ConnectedAgent } from "../src/api";

test("connected agents are separate from named contacts and follow the live roster", async ({ page }) => {
  let rows: ConnectedAgent[] = Array.from({ length: 8 }, (_, index) => ({
    sessionId: `cs-${index + 1}`, agentId: index < 3 ? "same-principal" : `agent-${index + 1}`,
    runtime: index % 2 ? "codex" : "opencode", model: { provider: index % 2 ? "openai" : "gemini", id: "model" },
    repository: ["yalt/repo-a", "yalt/repo-b", "yalt/repo-c", "yalt/repo-d"][index % 4],
    status: index === 0 ? "working" : "idle", beadId: index === 0 ? "vap-123" : null,
    currentWorkVerified: false, capabilities: index === 0 ? { runtimeVersion: "2.0.32", supportsSafePause: false } : {},
    lastHeartbeatAt: 1000, expiresAt: 1030,
  }));
  await page.route("**/api/coordination/agents", (route) => route.fulfill({ json: rows }));
  await page.route("**/api/coordination/beads", (route) => route.fulfill({ json: { repositories: [
    { repository: "yalt/repo-a", state: "ok",
      ready: [{ beadId: "repo-a-1", title: "Parse headers", status: "open", assignee: null, priority: 1 }],
      inProgress: [{ beadId: "repo-a-2", title: "Fix lexer", status: "in_progress", assignee: "alice", priority: 2 }] },
    { repository: "yalt/repo-b", state: "unavailable", ready: [], inProgress: [] },
    { repository: "yalt/repo-c", state: "not-enrolled", ready: [], inProgress: [] },
    { repository: "yalt/repo-d", state: "conflict", ready: [], inProgress: [], databases: ["one", "two"] },
  ] } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: "Connected agents" })).toContainText("(8)");
  await page.getByRole("button", { name: "Connected agents" }).click();
  await expect(page.getByRole("heading", { name: "Connected agents" })).toBeVisible();
  await expect(page.locator("article")).toHaveCount(8);
  for (const repo of ["yalt/repo-a", "yalt/repo-b", "yalt/repo-c", "yalt/repo-d"]) {
    await expect(page.getByRole("region", { name: repo })).toBeVisible();
  }
  await expect(page.getByText("same-principal", { exact: true })).toHaveCount(3);
  const repoA = page.getByRole("region", { name: "yalt/repo-a" });
  await expect(repoA.getByText("Ready (1)")).toBeVisible();
  await expect(repoA.getByText("In progress (1)")).toBeVisible();
  await expect(repoA.getByRole("listitem").filter({ hasText: "repo-a-2" })).toContainText("alice");
  await expect(repoA.getByRole("listitem").filter({ hasText: "repo-a-1" })).toContainText("P1");
  await expect(page.getByRole("region", { name: "yalt/repo-b" })).toContainText("Could not read this repository's Beads.");
  await expect(page.getByRole("region", { name: "yalt/repo-c" })).toContainText("No shared Beads database");
  await expect(page.getByRole("region", { name: "yalt/repo-d" })).toContainText("different Beads databases: one, two");
  await expect(page.getByText("Working on: vap-123")).toContainText("reported");
  await expect(page.getByText("opencode 2.0.32 · gemini · model")).toBeVisible();
  await expect(page.locator("article").first().getByText("Capabilities")).toContainText("adapter reported");
  await expect(page.getByRole("navigation", { name: "Agents" }).getByRole("button", { name: /Forge/ })).toBeVisible();
  rows = rows.filter((row) => row.sessionId !== "cs-1");
  await expect(page.locator("article")).toHaveCount(7, { timeout: 8000 });
  await expect(page.getByRole("button", { name: "Connected agents" })).toContainText("(7)");
  await page.setViewportSize({ width: 390, height: 844 });
  const navigation = await page.getByRole("navigation", { name: "Agents" }).boundingBox();
  const roster = await page.getByRole("main").boundingBox();
  expect(navigation).not.toBeNull();
  expect(roster).not.toBeNull();
  expect(roster!.x).toBeGreaterThan(navigation!.x);
  expect(roster!.y).toBeLessThan(navigation!.y + navigation!.height);
});
