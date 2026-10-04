import { expect, test, type Page } from "@playwright/test";

// A real-shaped OpenCode run (see fleet/opencode_harness.py part_activity): every text
// part and tool part is re-sent as it grows, so one run is thousands of snapshots.
const STEPS = 100;
const STEERING_EVERY = 20;
const base = Date.parse("2026-10-01T10:00:00Z");
const iso = (n: number) => new Date(base + n * 1000).toISOString();

type Item = { seq: number; series: number; bead_seq: number; event: Record<string, unknown> };

function longRun() {
  const items: Item[] = [];
  const messages: { text: string; created_at: string; delivered: boolean }[] = [];
  let t = 0;
  const push = (event: Record<string, unknown>) =>
    items.push({ seq: items.length + 1, series: 0, bead_seq: 0, event: { id: `ev-${items.length + 1}`, timestamp: iso(t++), ...event } });
  const words = "the agent reads the repository then edits a file and runs the tests again".split(" ");
  const text = (part: string, snapshots: number, step: number) => {
    for (let i = 1; i <= snapshots; i++)
      push({ type: "token", messageId: `turn-${step}`, partId: part,
        content: `step-${step}-${part} ` + Array.from({ length: i * 6 }, (_, w) => words[w % words.length]).join(" ") });
  };
  const tool = (tool: string, callId: string, states: string[], step: number) => {
    for (const status of states)
      push({ type: "tool_call", tool, callId, status, messageId: `turn-${step}`,
        args: { command: `${tool} step ${step}` },
        output: status === "completed" ? `tool-output-${callId}\n` + "line of output\n".repeat(80) : "" });
  };
  for (let step = 0; step < STEPS; step++) {
    push({ type: "step_start", messageId: `turn-${step}`, stepId: `s-${step}` });
    text(`a-${step}`, 12, step);
    tool(step % 3 ? "bash" : "read", `call-${step}-1`, ["running", "running", "completed"], step);
    tool("edit", `call-${step}-2`, ["running", "completed"], step);
    text(`b-${step}`, 5, step);
    push({ type: "step_finish", messageId: `turn-${step}`, stepId: `s-${step}`, tokens: { input: 1000, output: 200 }, cost: 0 });
    if (step % STEERING_EVERY === STEERING_EVERY - 1)
      messages.push({ text: `steer-${step}`, created_at: iso(t++), delivered: true });
  }
  return { items, messages };
}

async function openLongThread(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Seeded direct task/ })).toBeVisible();
  const threads = await page.evaluate(async () => (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) => item.instruction === "Seeded direct task");
  const { items, messages } = longRun();
  await page.route(`**/api/threads/${thread.id}`, async (route) => {
    const real = await (await route.fetch()).json();
    return route.fulfill({ json: { ...real, state: "done", reason: "", messages } });
  });
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    const page = items.filter((item) => item.seq > after).slice(0, 500);
    return route.fulfill({ json: { items: page, next: page.at(-1)?.seq ?? after } });
  });
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  const started = Date.now();
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText(`step-${STEPS - 1}-b-${STEPS - 1}`)).toBeVisible({ timeout: 30_000 });
  const renderMs = Date.now() - started;
  return { items, messages, renderMs };
}

const scroller = (page: Page) => page.locator("main .overflow-y-auto").first();

test("a long OpenCode run stays small in the DOM, ordered, and navigable", async ({ page }) => {
  const { items, messages, renderMs } = await openLongThread(page);
  const metrics = await page.evaluate(async () => {
    const box = document.querySelector("main .overflow-y-auto") as HTMLElement;
    const t0 = performance.now();
    box.scrollTop = box.scrollHeight;
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    return {
      domNodes: document.querySelectorAll("*").length,
      timelineNodes: box.querySelectorAll("*").length,
      scrollToBottomMs: Math.round(performance.now() - t0),
      heapMB: Math.round(((performance as unknown as { memory?: { usedJSHeapSize: number } }).memory?.usedJSHeapSize ?? 0) / 1e5) / 10,
      activityGroups: box.querySelectorAll(".activity-group").length,
      bubbles: box.querySelectorAll("[data-testid=opencode-token]").length,
    };
  });
  if (process.env.LONG_THREAD_SCREENSHOT) await page.screenshot({ path: process.env.LONG_THREAD_SCREENSHOT });
  // Expanding every activity group is the worst case a reader can reach.
  const t0 = Date.now();
  await page.evaluate(() => document.querySelectorAll<HTMLDetailsElement>(".activity-group").forEach((d) => { d.open = true; }));
  await expect(page.getByText(`tool-output-call-${STEPS - 1}-2`)).toBeAttached();
  const expanded = { expandAllMs: Date.now() - t0, timelineNodesExpanded: await scroller(page).locator("*").count(),
    toolRowsExpanded: await page.locator(".activity-group pre").count() };
  const summaries = await page.locator(".activity-group > summary").allInnerTexts();
  console.log("LONG-THREAD", JSON.stringify({ events: items.length, renderMs, ...metrics, ...expanded, sampleSummaries: summaries.slice(0, 3) }));

  // Every steering message is reachable, in order, between the right steps.
  await expect(page.getByTestId("owner-message")).toHaveCount(messages.length);
  expect(await page.getByTestId("owner-message").locator(".whitespace-pre-wrap").allInnerTexts()).toEqual(messages.map((m) => m.text));
  // The latest snapshot of every text part shows exactly once, in step order, with the
  // steering messages between the steps they followed; separate parts stay separate paragraphs.
  const timelineText = await scroller(page).innerText();
  const parts = Array.from({ length: STEPS }, (_, step) => [`step-${step}-a-${step} `, `step-${step}-b-${step} `]).flat();
  const at = parts.map((part) => timelineText.indexOf(part));
  parts.forEach((part, i) => {
    expect(timelineText.split(part).length, part).toBe(2);
    expect(at[i], part).toBeGreaterThan(i ? at[i - 1] : -1);
  });
  for (const { text } of messages) {
    const step = Number(text.split("-")[1]);
    expect(timelineText.indexOf(text)).toBeGreaterThan(timelineText.indexOf(`step-${step}-b-${step} `));
    if (step + 1 < STEPS) expect(timelineText.indexOf(text)).toBeLessThan(timelineText.indexOf(`step-${step + 1}-a-${step + 1} `));
  }
  expect(timelineText).toContain(" again the agent\n\nstep-1-a-1 ");
  // Each tool call shows once, as its latest snapshot (its own event ID), in stored order;
  // step markers no longer split the run into rows of their own.
  const latest = new Map<string, string>();
  for (const { event } of items) if (event.type === "tool_call") { latest.delete(String(event.callId)); latest.set(String(event.callId), String(event.id)); }
  expect(await page.locator(".activity-group [data-event-id]").evaluateAll((rows) => rows.map((row) => row.getAttribute("data-event-id")))).toEqual([...latest.values()]);
  expect(metrics.activityGroups).toBe(STEPS);
  expect(summaries.every((summary) => /Agent activity · 2 updates\n(read|bash), edit/.test(summary))).toBe(true);
  // Bound the DOM: before this change the collapsed run was 2656 nodes, 4961 fully expanded.
  expect(metrics.timelineNodes).toBeLessThan(2000);
  expect(expanded.timelineNodesExpanded).toBeLessThan(3000);
});

test("a Claude Code tool result keeps its call's tool name and replaces the running snapshot", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Seeded direct task/ })).toBeVisible();
  const threads = await page.evaluate(async () => (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) => item.instruction === "Seeded direct task");
  const items = [
    { type: "tool_call", tool: "Bash", args: { command: "ls" }, callId: "toolu_1", status: "running", output: "" },
    { type: "token", content: "while it runs", messageId: "s", partId: "m1:0" },
    { type: "tool_call", tool: "", args: {}, callId: "toolu_1", status: "completed", output: "claude-tool-output" },
  ].map((event, i) => ({ seq: i + 1, series: 0, bead_seq: 0, event: { id: `cc-${i + 1}`, timestamp: iso(i), messageId: "s", ...event } }));
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    const rest = items.filter((item) => item.seq > after);
    return route.fulfill({ json: { items: rest, next: rest.at(-1)?.seq ?? after } });
  });
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("while it runs")).toBeVisible();
  const group = page.locator("details.activity-group").filter({ hasText: "Bash" });
  await expect(group).toContainText("Agent activity · 1 update");
  await group.locator("summary").click();
  await expect(group.locator("[data-event-id]")).toHaveAttribute("data-event-id", "cc-3");
  await expect(group).toContainText("Bash · completed");
  await expect(group).toContainText("claude-tool-output");
});
