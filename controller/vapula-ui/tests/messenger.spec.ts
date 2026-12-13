import { expect, test } from "./fixtures";

test("login, open a contact, start a task, see it queued", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveCSS("background-color", "rgb(11, 16, 32)");
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Forge/ })).toBeVisible();
  await expect(page.getByText("Forge", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("acme/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Add a --version flag");
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByTestId("state")).toHaveText(/queued|starting|running/);
});

test("stop and delete a chat from its page", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("acme/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Stop and delete UI check");
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByRole("button", { name: "Stop chat" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Delete chat" })).toHaveCount(0);
  await page.getByRole("button", { name: "Stop chat" }).click();
  await expect(page.getByTestId("state")).toHaveText("stopped");
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Delete chat" }).click();
  await expect(page.getByRole("button", { name: /Stop and delete UI check/ })).toHaveCount(0);
});

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("img", { name: "Forge avatar" }).first()).toBeVisible();
}

test("each agent shows its settings name, handle, engine and avatar", async ({ page }) => {
  await signIn(page);
  for (const [name, id] of [["Forge", "local"], ["Clio", "claude"], ["Vector", "codex"], ["Nova", "frontier"]]) {
    const avatar = page.getByRole("navigation", { name: "Agents" }).getByRole("img", { name: `${name} avatar` });
    await expect(avatar).toBeVisible();
    await expect(avatar).toHaveAttribute("src", new RegExp(`^/avatars/${id}-[0-9a-f]{12}\\.webp$`));
    await expect(avatar).toHaveJSProperty("naturalWidth", 256);
  }
  const forge = page.getByRole("navigation", { name: "Agents" }).getByRole("button", { name: /Forge/ });
  await expect(forge).toContainText("@forge · OpenCode · local · test-local-model");
  await expect(page.getByRole("heading", { name: "Forge" })).toBeVisible();
  await expect(page.getByText("@forge · OpenCode · local · test-local-model").last()).toBeVisible();
});

test("an agent without a picture shows its initial", async ({ page }) => {
  await signIn(page);
  await page.route("**/api/contacts", (route) => route.fulfill({ json: [
    { id: "anvil", name: "Anvil", tier: "local", provider: null, modes: ["direct"], handle: "anvil", avatar: "",
      engine: "OpenCode · local · test-coder-model:30b" },
  ] }));
  await page.reload();
  const avatar = page.getByRole("navigation", { name: "Agents" }).getByRole("img", { name: "Anvil avatar" });
  await expect(avatar).toHaveText("A");
});

test("new task dialog supports keyboard focus, escape, and submission", async ({ page }) => {
  await signIn(page);
  const trigger = page.getByRole("button", { name: "New task" });
  await trigger.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", { name: "New task" });
  await expect(dialog).toBeVisible();
  await expect(page.getByLabel("Instruction")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator("dialog")).toHaveCount(0);
  await expect(trigger).toBeFocused();
  await page.keyboard.press("Enter");
  // An empty repository asks the server to create one, and the test backend has no forge.
  await page.getByLabel("Repository").fill("acme/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Keyboard task");
  await page.getByRole("button", { name: "Start task" }).focus();
  await page.keyboard.press("Enter");
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText("Keyboard task").first()).toBeVisible();
});

test("narrow layout can return from a conversation to the task list", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("seeded-agent-text")).toBeVisible();
  await page.getByRole("button", { name: "Back to conversations" }).click();
  await expect(page.getByRole("button", { name: /Seeded direct task/ })).toBeVisible();
});

test("planning shows activity before a bead plan is available", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) =>
    item.instruction === "Beaded progress task");
  await page.route(`**/api/threads/${thread.id}`, (route) =>
    route.fulfill({ json: { ...thread, state: "planning", beads: [], bead_plans: [], messages: [] } }));
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) =>
    route.fulfill({ json: { items: [], next: 0 } }));
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByRole("status", { name: "Planning in progress" })).toBeVisible();
  await expect(page.getByRole("progressbar", { name: "Planning in progress" })).toBeVisible();
});

test("known HTTPS fallback notice does not obscure a finished message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("Planner finished safely.")).toBeVisible();
  await expect(page.getByText(/Falling back from WebSockets/)).toHaveCount(0);
});

test("a captured screenshot is visible and can be enlarged", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) => item.instruction === "Seeded direct task");
  const picture = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL/nwAAAABJRU5ErkJggg==", "base64");
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    return route.fulfill({ json: { items: after ? [] : [{ seq: 1, series: 0, bead_seq: 0, event: {
      id: "screenshot-27", type: "fleet.screenshot", attempt_id: 27, width: 1, height: 1,
      timestamp: "2026-10-08T12:00:00Z",
    } }], next: after || 1 } });
  });
  await page.route(`**/api/threads/${thread.id}/screenshots/27`, (route) =>
    route.fulfill({ body: picture, contentType: "image/png" }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("thread-screenshot")).toBeVisible();
  await expect(page.getByTestId("thread-screenshot").locator("img")).toHaveJSProperty("naturalWidth", 1);
  await page.getByTestId("thread-screenshot").getByTestId("expand-image-button").click();
  await expect(page.getByTestId("image-lightbox")).toBeVisible();
});

test("OpenCode text snapshots stay one bubble during streaming and reload", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) =>
    item.instruction === "Seeded direct task");
  const first = { seq: 1, series: 0, bead_seq: 0, event: {
    id: "token-1", type: "token", content: "Hello", messageId: "turn-1", partId: "part-1",
  } };
  const second = { seq: 2, series: 0, bead_seq: 0, event: {
    id: "token-2", type: "token", content: "Hello world", messageId: "turn-1", partId: "part-1",
  } };
  let loaded = false;
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    const items = after ? [] : loaded ? [first, second] : [first];
    if (!after) loaded = true;
    return route.fulfill({ json: { items, next: items.at(-1)?.seq ?? after } });
  });
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream",
      body: `data: ${JSON.stringify({ type: "event", ...second })}\n\n` }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("opencode-token")).toHaveCount(1);
  await expect(page.getByTestId("opencode-token")).toContainText("Hello world");
  await page.reload();
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("opencode-token")).toHaveCount(1);
  await expect(page.getByTestId("opencode-token")).toContainText("Hello world");
});

test("Claude final token renders Markdown formatting", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) =>
    item.instruction === "Seeded direct task");
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => {
    const after = Number(new URL(route.request().url()).searchParams.get("after") ?? 0);
    return route.fulfill({ json: { items: after ? [] : [{ seq: 1, series: 0, bead_seq: 0, event: {
      id: "claude-final", type: "token", content: "I built **Kindling**.\n\n- **Accounts:** ready",
      messageId: "claude-turn", partId: "final-text",
    } }], next: after || 1 } });
  });
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: ": idle\n\n" }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  const message = page.getByTestId("opencode-token");
  await expect(message.locator("strong", { hasText: "Kindling" })).toBeVisible();
  await expect(message.getByRole("listitem")).toContainText("Accounts: ready");
});

test("seeded direct thread renders agent events, stalled reason, retry, and queues a message", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByText("seeded-agent-text")).toBeVisible();
  await expect(page.getByText("Error: seeded-opencode-error")).toBeVisible();
  await expect(page.getByText("Error: seeded-agent-error")).toBeVisible();
  await expect(page.getByText("seeded-streaming-text")).toBeVisible();
  await expect(page.getByText("seeded-image-caption")).toBeVisible();
  await expect(page.getByTestId("image-carousel")).toBeVisible();
  // A prompt the controller generated is not attributed to the owner.
  await expect(page.getByTestId("owner-event")).toHaveCount(0);
  const prompt = page.getByTestId("controller-prompt");
  await expect(prompt).toHaveCount(1);
  await expect(prompt.getByText("Instructions sent to agent")).toBeVisible();
  await expect(prompt.getByText("seeded-user-event")).toBeHidden();
  await prompt.getByText("Instructions sent to agent").click();
  await expect(prompt.getByText("seeded-user-event")).toBeVisible();
  await expect(prompt.getByRole("img", { name: "Forge avatar" })).toHaveCount(0);
  await expect(page.getByText(/^Planning · series/)).toHaveCount(0);
  await expect(page.getByText(/Bead \d+\/\d+:/)).toHaveCount(0);
  await expect(page.getByText(/Agent activity · 2 updates/)).toBeVisible();
  await expect(page.locator("details.activity-group")).not.toHaveAttribute("open");
  await page.getByText(/Agent activity · 2 updates/).click();
  await expect(page.locator("details.activity-group")).toHaveAttribute("open");
  await expect(page.getByText("echo seeded-command").first()).toBeVisible();
  await expect(page.getByText("seeded stall reason").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();

  await page.getByLabel("Message", { exact: true }).fill("please also add tests");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("queued — will be sent as a follow-up")).toBeVisible();
  const queued = page.getByTestId("owner-message").filter({ hasText: "please also add tests" });
  await expect(queued).toBeVisible();
  await expect(queued.getByText("queued", { exact: true })).toBeVisible();
});

test("the owner's delivered messages render in the thread without a queued mark", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  const delivered = page.getByTestId("owner-message").filter({ hasText: "seeded-delivered-message" });
  await expect(delivered).toBeVisible();
  await expect(delivered.getByText("queued", { exact: true })).toHaveCount(0);
  // The agent's echo of the same message does not show it a second time.
  await expect(page.getByText("seeded-delivered-message")).toHaveCount(1);
});

test("a finished ticket thread takes no message", async ({ page }) => {
  // A bead ticket takes messages only while its agent runs (handleThreadMessage steers it); once
  // done there is nothing to send to.
  await signIn(page);
  await page.getByRole("button", { name: /lab-7: Seeded ticket/ }).click();
  await expect(page.getByTestId("state")).toHaveText("done");
  await expect(page.getByLabel("Message", { exact: true })).toHaveCount(0);
});

test("a ticket thread whose bead waits on the owner shows the question and takes an answer", async ({ page }) => {
  // vap-kwlc: the backend sets owner_question only for a bead labelled human on the beads server.
  let answered = "";
  await page.route("**/api/threads/bead-lab-7", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ response, json: { ...body, owner_question: answered ? null
      : { bead: "w-1.1", question: "1. Postgres or SQLite?" } } });
  });
  // The live stream resends the thread as the seeded backend sees it (no bead waiting); keep it quiet.
  await page.route("**/api/threads/bead-lab-7/stream**", (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: "" }));
  await page.route("**/api/threads/bead-lab-7/messages", async (route) => {
    answered = JSON.parse(route.request().postData() || "{}").text;
    await route.fulfill({ status: 202, json: { ok: true, result: "answered" } });
  });
  await signIn(page);
  await page.getByRole("button", { name: /lab-7: Seeded ticket/ }).click();
  const box = page.getByTestId("owner-answer");
  await expect(box.getByText("w-1.1 is waiting on you")).toBeVisible();
  await expect(box.getByText("1. Postgres or SQLite?")).toBeVisible();
  await expect(page.getByText(/discuss on the Gitea issue/)).toHaveCount(0);
  await box.getByLabel("Answer", { exact: true }).fill("SQLite.");
  await box.getByRole("button", { name: "Send answer" }).click();
  await expect.poll(() => answered).toBe("SQLite.");
  // Answered: the bead no longer waits, so the question goes away.
  await expect(page.getByTestId("owner-answer")).toHaveCount(0);
});

test("a finished ticket thread can be deleted, a running one cannot", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /lab-8: Live usage ticket/ }).click();
  await expect(page.getByTestId("state")).toBeVisible();
  await expect(page.getByRole("button", { name: /^Delete/ })).toHaveCount(0);
  await page.getByRole("button", { name: /lab-11: Deletable finished ticket/ }).click();
  let message = "";
  page.once("dialog", (dialog) => { message = dialog.message(); dialog.accept(); });
  await page.getByRole("button", { name: "Delete ticket thread" }).click();
  await expect(page.getByRole("button", { name: /lab-11: Deletable finished ticket/ })).toHaveCount(0);
  expect(message).toContain("Gitea issue");
  await page.reload();
  await expect(page.getByRole("button", { name: /lab-7: Seeded ticket/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /lab-11: Deletable finished ticket/ })).toHaveCount(0);
});

test("seeded bead plan shows planner, active checklist, historical series dividers, and list progress", async ({ page }) => {
  await signIn(page);
  const row = page.getByRole("button", { name: /Beaded progress task/ });
  await expect(row.locator(".state-pill")).toHaveText("running");
  await expect(row.getByText("2/2 steps")).toBeVisible();
  await row.click();
  await expect(page.getByText("planned by Claude")).toBeVisible();
  await expect(page.getByTestId("bead-status-2")).toHaveText("▶");
  await expect(page.getByText("Current UI", { exact: true })).toBeVisible();
  await expect(page.getByText("Planning · series 1", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 1/2: Core · series 1", { exact: true })).toBeVisible();
  await expect(page.getByText("Planning · series 2", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 1/2: Current Core · series 2", { exact: true })).toBeVisible();
  await expect(page.getByText("Bead 2/2: Current UI · series 2", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Stalled bead task/ }).click();
  await expect(page.getByTestId("bead-status-2")).toHaveText("✗");
});

test("conversations, sections and messages show when they happened", async ({ page }) => {
  await signIn(page);
  const row = page.getByRole("button", { name: /Seeded direct task/ });
  await expect(row.getByTestId("thread-updated")).toHaveText(/ago|just now|Yesterday|^[A-Z][a-z]{2}( \d+)?/);
  await expect(row.getByTestId("thread-updated")).toHaveAttribute("title", /^Updated .*\d/);
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByTestId("thread-started")).toHaveText(/ · started .*\d:\d\d/);
  // Seeded events are a second apart on 2026-10-01: a finished section has a start and a duration.
  await expect(page.getByTestId("section-time").first()).toHaveText(/\d:\d\d.* · \d+ s$/);
  await expect(page.getByTestId("stamp").first()).toHaveAttribute("title", /2026/);
});

test("completed task progress stops at the plan length", async ({ page }) => {
  await signIn(page);
  const threads = await page.evaluate(async () =>
    (await fetch("/api/contacts/local/threads")).json());
  const task = threads.find((item: { instruction: string }) => item.instruction === "Beaded progress task");
  const completed = { ...task, state: "merged", bead_seq: task.beads.length + 1 };
  await page.route("**/api/contacts/local/threads", (route) => route.fulfill({ json: [completed] }));
  await page.route(`**/api/threads/${task.id}`, (route) => route.fulfill({ json: completed }));
  await page.reload();
  const row = page.getByRole("button", { name: /Beaded progress task/ });
  await expect(row.getByText("2/2 steps")).toBeVisible();
  await row.click();
  await expect(page.getByText("2/2 steps")).toHaveCount(2);
});

test("an empty repository field starts a new-repository thread", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Instruction").fill("Make a calculator in python");
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByText("new repository").first()).toBeVisible();
});

test("controller alerts show in the agent rail and can be dismissed", async ({ page }) => {
  await signIn(page);
  await expect(page.getByTestId("alert-count")).toHaveText("2");
  await page.getByRole("button", { name: /Controller alerts/ }).click();
  const panel = page.getByRole("dialog", { name: "Controller alerts" });
  await expect(panel.getByTestId("alert")).toHaveCount(2);
  await expect(panel.getByTestId("alert").first()).toContainText("seeded-alert");
  await page.screenshot({ path: "test-results/alerts-panel.png" });
  // An alert about a job opens the job (vap-wmv6).
  const jobAlert = panel.getByTestId("alert").filter({ hasText: "seeded-push-rejected" });
  await jobAlert.getByRole("button", { name: "Open lab-7: Seeded ticket" }).click();
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole("main").getByRole("region", { name: "Prompt sent to the agent" })).toContainText("Seeded ticket");
  await page.getByRole("button", { name: /Controller alerts/ }).click();
  await panel.getByTestId("alert").filter({ hasText: "seeded-alert" }).getByRole("button", { name: "Dismiss alert" }).click();
  await expect(panel.getByTestId("alert")).toHaveCount(1);
  await expect(page.getByTestId("alert-count")).toHaveText("1");
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await page.reload();
  await expect(page.getByTestId("alert-count")).toHaveText("1");
});

test("a running thread shows the worker's live broker usage and keeps it current", async ({ page }) => {
  await page.clock.install();
  await signIn(page);
  // A running thread whose worker has no grant shows no usage.
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByText("planned by Claude")).toBeVisible();
  await expect(page.getByTestId("live-usage")).toHaveCount(0);

  // The seeded running ticket's worker holds a grant at the test backend's stand-in broker.
  await page.getByRole("button", { name: /lab-8: Live usage ticket/ }).click();
  const usage = page.getByTestId("live-usage");
  await expect(usage).toContainText(/K \/ 500K tokens/);
  await expect(usage).toContainText(/in [\d,]+ · out 3,400 · 9 requests · 1 open/);
  await expect(page.getByRole("progressbar", { name: "Token budget used" })).toHaveAttribute("aria-valuemax", "500000");
  // Live usage is decoration: no error banner and the stream stays connected.
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByText(/object is not subscriptable/)).toHaveCount(0);
  await expect(page.getByText("Disconnected · reconnecting")).toHaveCount(0);
  await page.screenshot({ path: "test-results/live-usage.png" });

  // The stand-in broker reports more tokens on every call; the view polls while the worker runs.
  const before = await usage.textContent();
  await expect(async () => {
    await page.clock.fastForward(10_000);
    expect(await usage.textContent()).not.toEqual(before);
  }).toPass({ timeout: 20_000 });
  await expect(page.getByText("Disconnected · reconnecting")).toHaveCount(0);
});

test("Tailwind text-size classes on buttons win over the element defaults", async ({ page }) => {
  await signIn(page);
  const fontSize = (locator: import("@playwright/test").Locator) =>
    locator.evaluate((el) => getComputedStyle(el).fontSize);
  // text-sm rail button and text-xs panel button.
  const rail = page.getByRole("button", { name: /Controller alerts/ });
  expect(await fontSize(rail)).toBe("14px");
  await rail.click();
  const clear = page.getByRole("dialog", { name: "Controller alerts" }).getByRole("button", { name: "Clear all" });
  expect(await fontSize(clear)).toBe("12px");
  await page.keyboard.press("Escape");
  // text-xs Retry button in a stalled thread's header (earlier tests may retry the seeded direct task).
  await page.getByRole("button", { name: /Stalled bead task/ }).click();
  const retry = page.getByRole("button", { name: "Retry" });
  await expect(retry).toBeVisible();
  expect(await fontSize(retry)).toBe("12px");
  await page.screenshot({ path: "test-results/thread-header-buttons.png" });
});

test("the seeded running bead task survives engine ticks without an error banner", async ({ page }) => {
  await signIn(page);
  // A queued task waits on the running bead task's worker slot: once it says so, the engine
  // has stepped every open thread, the bead task included, since this test began.
  const created = await page.evaluate(async () => (await fetch("/api/contacts/local/threads", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repo: "acme/agent-integration-lab", instruction: "Tick probe task" }),
  })).json());
  await expect.poll(async () => (await page.evaluate(async (id) =>
    (await fetch(`/api/threads/${id}`)).json(), created.id)).reason, { timeout: 20_000 })
    .toMatch(/waiting: local has \d+ jobs? running \(limit 1\)/);
  await page.reload();
  const row = page.getByRole("button", { name: /Beaded progress task/ });
  await expect(row.locator(".state-pill")).toHaveText("running");
  await row.click();
  await expect(page.getByText("planned by Claude")).toBeVisible();
  await expect(page.getByTestId("thread-reason")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByText(/object is not subscriptable/)).toHaveCount(0);
});

test("a job API thread shows its client and opens from its job link", async ({ page }) => {
  await signIn(page);
  const item = page.getByRole("button", { name: /Seeded API job/ });
  await expect(item.getByText("via cibot")).toBeVisible();
  await expect(page.getByRole("button", { name: /Seeded direct task/ }).getByText(/^via /)).toHaveCount(0);
  const job = await page.evaluate(async () => {
    const threads: { instruction: string; id: string; api_client: string | null }[] =
      await (await fetch("/api/contacts/local/threads")).json();
    return threads.find((t) => t.instruction === "Seeded API job")!;
  });
  expect(job.api_client).toBe("cibot");
  await page.goto(`/?contact=local&thread=${job.id}`);
  await expect(page.getByText("seeded api stall")).toBeVisible();
  await expect(page).toHaveURL(/\/$/);
});

test("a thread header names the model its attempt runs", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByTestId("thread-model")).toHaveText(/seeded-model:7b/);
});

/** Serve *thread* (as the server would, with whatever current() returns) for both its GET and its stream. */
async function serveThread(page: import("@playwright/test").Page, instruction: string,
  current: (thread: Record<string, unknown>) => Record<string, unknown>) {
  const threads = await page.evaluate(async () => (await fetch("/api/contacts/local/threads")).json());
  const thread = threads.find((item: { instruction: string }) => item.instruction === instruction);
  await page.route(`**/api/threads/${thread.id}`, (route) => route.fulfill({ json: current(thread) }));
  await page.route(`**/api/threads/${thread.id}/events?*`, (route) => route.fulfill({ json: { items: [], next: 0 } }));
  // retry: the browser reconnects at once, so each reconnect carries the thread as it is now.
  await page.route(`**/api/threads/${thread.id}/stream?*`, (route) => route.fulfill({
    status: 200, contentType: "text/event-stream",
    body: `retry: 200\ndata: ${JSON.stringify({ type: "thread", thread: current(thread) })}\n\n` }));
}

test("a publishing thread says how far publishing got after the agent's last message", async ({ page }) => {
  await signIn(page);
  let stage = "launched";
  await serveThread(page, "Seeded direct task", (thread) => ({
    ...thread, state: "publishing", reason: "", stage, messages: [],
    verify_command: stage === "launched" ? "python3 -m pytest -q" : "" }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  const status = page.getByTestId("publishing-status");
  await expect(status).toHaveText("Checking the work: running python3 -m pytest -q…");
  await expect(status.locator("code")).toHaveText("python3 -m pytest -q");
  await expect(status.locator("svg.animate-spin")).toBeVisible();
  stage = "committed";
  await expect(status).toHaveText("Pushing…");
  stage = "pr";
  await expect(status).toHaveText("Opening the pull request…");
});

test("a publishing created repository opens a pull request like any job", async ({ page }) => {
  await signIn(page);
  await serveThread(page, "Seeded direct task", (thread) => ({
    ...thread, state: "publishing", reason: "", stage: "launched", verify_command: "", repo_created: true }));
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("publishing-status")).toHaveText("Checking the work…");
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await serveThread(page, "Seeded direct task", (thread) => ({
    ...thread, state: "publishing", reason: "", stage: "pushed", verify_command: "", repo_created: true }));
  await page.reload();
  await page.getByRole("button", { name: /Seeded direct task/ }).click();
  await expect(page.getByTestId("publishing-status")).toHaveText("Opening the pull request…");
});

test("a beaded thread names the bead whose work is being checked", async ({ page }) => {
  await signIn(page);
  await serveThread(page, "Beaded progress task", (thread) => ({
    ...thread, state: "publishing", stage: "launched", verify_command: "" }));
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByTestId("publishing-status")).toHaveText("Checking bead 2's work…");
});

test("a merged repository the fleet created links its final name", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Seeded created repository/ }).click();
  await expect(page.getByTestId("state")).toHaveText("merged");
  const line = page.getByTestId("created-repo");
  await expect(line).toHaveText("Merged into main in fleet/kindling-dating-app");
  await expect(line.getByRole("link", { name: "fleet/kindling-dating-app" }))
    .toHaveAttribute("href", "http://127.0.0.1:1/fleet/kindling-dating-app");
  await expect(page.getByTestId("publishing-status")).toHaveCount(0);
});
