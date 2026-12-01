import { expect, test } from "./fixtures";
import type { ConnectedAgent } from "../src/api";

test("connected agents are separate from named contacts and follow the live roster", async ({ page }) => {
  let rows: ConnectedAgent[] = Array.from({ length: 8 }, (_, index) => ({
    sessionId: `cs-${index + 1}`, agentId: index < 3 ? "same-principal" : `agent-${index + 1}`,
    runtime: index % 2 ? "codex" : "opencode", model: { provider: index % 2 ? "openai" : "gemini", id: "model" },
    repository: ["acme/repo-a", "acme/repo-b", "acme/repo-c", "acme/repo-d"][index % 4],
    status: index === 0 ? "working" : "idle", beadId: index === 0 ? "vap-123" : null,
    currentWorkVerified: false, capabilities: index === 0 ? { runtimeVersion: "2.0.32", supportsSafePause: false } : {},
    lastHeartbeatAt: 1000, expiresAt: 1030,
  }));
  await page.route("**/api/coordination/agents", (route) => route.fulfill({ json: rows }));
  const none = { inProgress: 0, ready: 0, readyByPriority: {} };
  await page.route("**/api/coordination/beads", (route) => route.fulfill({ json: { repositories: [
    { repository: "acme/repo-a", state: "ok", counts: { inProgress: 1, ready: 1, readyByPriority: { P1: 1 } },
      ready: [{ beadId: "repo-a-1", title: "Parse headers", status: "open", assignee: null, priority: 1 }],
      inProgress: [{ beadId: "repo-a-2", title: "Fix lexer", status: "in_progress", assignee: "alice", priority: 2 }] },
    { repository: "acme/repo-b", state: "unavailable", counts: none, ready: [], inProgress: [] },
    { repository: "acme/repo-c", state: "not-enrolled", counts: none, ready: [], inProgress: [] },
    { repository: "acme/repo-d", state: "conflict", counts: none, ready: [], inProgress: [], databases: ["one", "two"] },
  ] } }));
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: "Connected agents" })).toContainText("(8)");
  await page.getByRole("button", { name: "Connected agents" }).click();
  await expect(page.getByRole("heading", { name: "Connected agents" })).toBeVisible();
  await expect(page.locator("article")).toHaveCount(8);
  for (const repo of ["acme/repo-a", "acme/repo-b", "acme/repo-c", "acme/repo-d"]) {
    await expect(page.getByRole("region", { name: repo })).toBeVisible();
  }
  await expect(page.getByText("same-principal", { exact: true })).toHaveCount(3);
  const repoA = page.getByRole("region", { name: "acme/repo-a" });
  await expect(repoA.getByRole("button", { name: /In progress 1 · Ready 1/ })).toContainText("P1 1");
  await expect(repoA.getByText("Ready (1)")).toHaveCount(0);
  await repoA.getByRole("button", { name: /In progress 1 · Ready 1/ }).click();
  await expect(repoA.getByText("Ready (1)")).toBeVisible();
  await expect(repoA.getByText("In progress (1)")).toBeVisible();
  await expect(repoA.getByRole("listitem").filter({ hasText: "repo-a-2" })).toContainText("alice");
  await expect(repoA.getByRole("listitem").filter({ hasText: "repo-a-1" })).toContainText("P1");
  await expect(page.getByRole("region", { name: "acme/repo-b" })).toContainText("Could not read this repository's Beads.");
  await expect(page.getByRole("region", { name: "acme/repo-c" })).toContainText("No shared Beads database");
  await expect(page.getByRole("region", { name: "acme/repo-d" })).toContainText("different Beads databases: one, two");
  await expect(page.getByText("Working on: vap-123")).toContainText("reported");
  await expect(page.getByText("opencode 2.0.32 · gemini · model")).toBeVisible();
  await expect(page.locator("article").first().getByText("Capabilities")).toBeHidden();
  await page.locator("article").first().locator("summary").click();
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

test("a busy repository shows a summary, the top ready beads and a searchable full list", async ({ page }) => {
  const bead = (n: number, priority: number | null) => ({ beadId: `big-${n}`, title: `Task number ${n}`, status: "open", assignee: null, priority });
  const ready = Array.from({ length: 60 }, (_, n) => bead(n, n % 3));
  ready.sort((a, b) => (a.priority ?? 9) - (b.priority ?? 9));
  let claimed: string | null = null;
  await page.route("**/api/coordination/agents", (route) => route.fulfill({ json: [{
    sessionId: "cs-1", agentId: "worker", runtime: "claude-code", model: { provider: "anthropic", id: "opus" },
    repository: "acme/big", status: "idle", beadId: claimed, currentWorkVerified: false,
    capabilities: { supportsSafePause: true }, lastHeartbeatAt: 1000, expiresAt: 1030 }] }));
  await page.route("**/api/coordination/beads**", (route) => {
    const url = new URL(route.request().url());
    const all = url.searchParams.get("all") === "1" && url.searchParams.get("repo") === "acme/big";
    return route.fulfill({ json: { repositories: [{ repository: "acme/big", state: "ok",
      counts: { inProgress: 1, ready: 60, readyByPriority: { P0: 20, P1: 20, P2: 20 } },
      ready: all ? ready : ready.slice(0, 5),
      inProgress: [{ beadId: "big-ip", title: "Under way", status: "in_progress", assignee: "bob", priority: 1 }] }] } });
  });
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Connected agents" }).click();
  const repo = page.getByRole("region", { name: "acme/big" });
  const summary = repo.getByRole("button", { name: /In progress 1 · Ready 60/ });
  await expect(summary).toContainText("P0 20 · P1 20 · P2 20");
  await expect(summary).toHaveAttribute("aria-expanded", "false");
  await expect(repo.getByRole("listitem")).toHaveCount(0);
  await summary.click();
  await expect(repo.getByRole("listitem")).toHaveCount(6);
  await expect(repo.getByRole("listitem").first()).toContainText("big-ip");
  // The expanded group is remembered for this viewer.
  await page.reload();
  await page.getByRole("button", { name: "Connected agents" }).click();
  await expect(repo.getByRole("listitem")).toHaveCount(6);
  // A bead a session claims leaves Ready as soon as the roster says so, before the next Beads poll.
  claimed = "big-0";
  await expect(repo.locator("article")).toContainText("idle · claimed big-0", { timeout: 8000 });
  await expect(repo.getByRole("listitem").filter({ hasText: "big-0" })).toHaveCount(0);
  await expect(repo.getByRole("button", { name: /In progress 1 · Ready 59/ })).toContainText("P0 19");
  await repo.getByRole("button", { name: "Show all (59)" }).click();
  const list = repo.getByRole("list", { name: "acme/big all ready beads" });
  await expect(list.getByRole("listitem")).toHaveCount(59);
  await repo.getByLabel("Filter acme/big ready beads by priority").selectOption("P1");
  await expect(list.getByRole("listitem")).toHaveCount(20);
  await repo.getByLabel("Search acme/big ready beads").fill("number 4");
  await expect(list.getByRole("listitem")).toHaveCount(5);
  await repo.getByLabel("Search acme/big ready beads").fill("big-55");
  await expect(list.getByRole("listitem")).toHaveCount(1);
});
