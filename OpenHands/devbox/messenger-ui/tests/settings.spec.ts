import { expect, test, type Page } from "@playwright/test";

// One agent, Anvil, carries this file from creation to archive, so the tests run in order.
// Other spec files share the backend and never touch Anvil.
test.describe.configure({ mode: "serial" });

const PNG_1x1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lAAAAABJRU5ErkJggg==", "base64");

async function openSettings(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.getByRole("heading", { name: "Fleet settings" })).toBeVisible();
}

async function editAnvil(page: Page) {
  await openSettings(page);
  await page.getByRole("main").getByRole("button", { name: /Anvil/ }).click();
}

const nav = (page: Page) => page.getByRole("navigation", { name: "Agents" });

test("add an agent with its own model and give it a task", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("button", { name: "Add agent" }).click();
  await page.getByLabel("Name").fill("Anvil");
  await page.getByLabel("Handle").fill("anvil");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await page.getByLabel("Model", { exact: true }).selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID").fill("qwen3-coder:30b");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil");
  const anvil = nav(page).getByRole("button", { name: /Anvil/ });
  await expect(anvil).toContainText("@anvil · OpenCode · local · qwen3-coder:30b");
  await anvil.click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Anvil" })).toBeVisible();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Anvil's first task");
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByTestId("state")).toHaveText(/queued|starting|running/);
});

test("rename an agent and the agent list follows", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Name").fill("Anvil Prime");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(nav(page).getByRole("button", { name: /Anvil Prime/ })).toBeVisible();
});

test("a model the broker would refuse saves with a warning that clears once fixed", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await page.getByLabel("Model", { exact: true }).selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID").fill("gpt-6");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByTestId("warning")).toContainText("claude-opus-*");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await page.getByLabel("Model", { exact: true }).selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID").fill("qwen3-coder:30b");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByTestId("warning")).toHaveCount(0);
});

test("switching the engine prefills that provider's model", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("opus");
  await page.getByLabel("Engine").selectOption("auto/frontier");
  await expect(page.getByLabel("Claude model")).toHaveValue("opus");
  await expect(page.getByLabel("Codex model")).toHaveValue("gpt-5.6-terra");
});

test("the small engine fills in the small model and lists its own server's models", async ({ page }) => {
  const asked: string[] = [];
  await page.route((url) => url.pathname === "/api/models", (route) => {
    const provider = new URL(route.request().url()).searchParams.get("provider") ?? "";
    asked.push(provider);
    return route.fulfill({ json: provider === "local-small"
      ? { models: [{ id: "nemotron-lightning:128k", name: "nemotron-lightning:128k" }, { id: "tiny:1b", name: "tiny:1b" }], error: "" }
      : { models: [{ id: "qwen3.6-35b-a3b", name: "qwen3.6-35b-a3b" }], error: "" } });
  });
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("opencode/local-small");
  await expect(page.getByLabel("Engine").locator("option:checked")).toHaveText("OpenCode · local (small)");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("nemotron-lightning:128k");
  await expect(page.locator("#agent-model option[value='tiny:1b']")).toHaveCount(1);
  expect(asked).toContain("local-small");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("qwen3.6-35b-a3b");
  await expect(page.locator("#agent-model option[value='qwen3.6-35b-a3b']")).toHaveCount(1);
  await expect(page.locator("#agent-model option[value='tiny:1b']")).toHaveCount(0);
});

test("pick a Claude model from the list, with the alias spelled out, and save it", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  const model = page.getByLabel("Model", { exact: true });
  await expect(model.locator("option").first()).toHaveText("Latest Opus (now Claude Opus 5.5) (opus)");
  await expect(model.locator("option:checked")).toHaveText(/Latest Opus \(now /);
  await model.selectOption("claude-sonnet-5-5");
  await expect(page.getByLabel("Custom model ID")).toHaveCount(0);
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Anvil/ }))
    .toContainText("claude-sonnet-5-5");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil/ }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("claude-sonnet-5-5");
});

test("Other… reveals a text input and a custom model saves", async ({ page }) => {
  await editAnvil(page);
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("claude-sonnet-5-5");
  await page.getByLabel("Model", { exact: true }).selectOption({ label: "Other…" });
  const custom = page.getByLabel("Custom model ID");
  await expect(custom).toHaveValue("claude-sonnet-5-5");
  await custom.fill("claude-opus-9-9");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil/ }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("__other__");
  await expect(page.getByLabel("Custom model ID")).toHaveValue("claude-opus-9-9");
});

test("a model list that fails still leaves the current value and Other…, and saves", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models", (route) =>
    route.fulfill({ json: { models: [], error: "could not list models: broker down" } }));
  await editAnvil(page);
  const model = page.getByLabel("Model", { exact: true });
  await expect(page.getByText("could not list models: broker down")).toBeVisible();
  await expect(model.locator("option")).toHaveText(["claude-opus-9-9", "Other…"]);
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
});

test("the fleet tab edits both local endpoints, each with its own error", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByLabel("Local endpoint", { exact: true })).toHaveValue("http://192.168.1.174:8080/v1");
  await expect(page.getByLabel("Small local endpoint")).toHaveValue("http://172.17.0.1:8787/v1");
  await page.getByLabel("Small local endpoint").fill("ftp://mlbox/v1");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByTestId("error-local_small_endpoint")).toHaveText("must be an http(s) URL with a host");
  await expect(page.getByTestId("error-local_endpoint")).toHaveCount(0);
});

test("the ticket hint names all three tiers", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await expect(page.getByText("only the local (small), local and frontier ticket tiers exist today")).toBeVisible();
});

test("upload a picture, cropped to a 256 pixel square", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Picture").setInputFiles({ name: "anvil.png", mimeType: "image/png", buffer: PNG_1x1 });
  await expect(page.getByRole("img", { name: "Picture preview" })).toBeVisible();
  await page.getByRole("button", { name: "Use picture" }).click();
  await expect(page.getByRole("status")).toHaveText("Picture updated");
  const avatar = nav(page).getByRole("img", { name: "Anvil Prime avatar" });
  await expect(avatar).toHaveAttribute("src", /^\/avatars\/anvil-[0-9a-f]{12}\.(webp|png)$/);
  await expect(avatar).toHaveJSProperty("naturalWidth", 256);
});

test("a refused field shows its error beside the field", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Handle").fill("forge");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByTestId("error-handle")).toHaveText("@forge is taken by Forge");
  await page.getByRole("tab", { name: "Fleet" }).click();
  await page.getByLabel("Direct worker limit").fill("0");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByTestId("error-max_direct_workers")).toHaveText("must be an integer 1-16");
});

test("a save after another change elsewhere asks for a reload", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Name").fill("Anvil X");
  await page.evaluate(async () => {
    const current = await (await fetch("/api/settings")).json();
    await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify(current) });
  });
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("alert")).toContainText("settings changed elsewhere; reload and reapply");
  await page.getByRole("button", { name: "Reload" }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByLabel("Name")).toHaveValue("Anvil Prime");
});

test("archive an agent with threads; delete is refused", async ({ page }) => {
  await editAnvil(page);
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Delete" }).click();
  await expect(page.getByRole("alert")).toContainText("Anvil Prime has threads; archive it instead");
  await page.getByRole("button", { name: "Archive" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByRole("region", { name: "Agent list" }).getByText("Archived (1)")).toBeVisible();
  await expect(nav(page).getByText("Archived (1)")).toBeVisible();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
});

test("an archived agent's thread still opens, without New task", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("button", { name: "Back to conversations" }).click();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
  await nav(page).getByText("Archived (1)").click();
  await nav(page).getByRole("button", { name: /Anvil/ }).click();
  await expect(page.getByRole("heading", { name: "Anvil Prime" })).toBeVisible();
  await expect(page.getByRole("button", { name: "New task" })).toHaveCount(0);
  await page.getByText("Anvil's first task").first().click();
  await expect(page.getByTestId("state")).toBeVisible();
  await expect(page.getByRole("img", { name: "Anvil Prime avatar" }).first()).toBeVisible();
});

async function anvilLink(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(nav(page)).toBeVisible();
  return page.evaluate(async () => {
    const contacts: { id: string; name: string }[] = await (await fetch("/api/contacts")).json();
    const anvil = contacts.find((c) => c.name === "Anvil Prime")!;
    const threads: { id: string }[] = await (await fetch(`/api/contacts/${anvil.id}/threads`)).json();
    return `/?contact=${anvil.id}&thread=${threads[0].id}`;
  });
}

test("a link to an archived agent's thread opens the Archived group", async ({ page }) => {
  const link = await anvilLink(page);
  await page.goto(link);
  await expect(page.getByTestId("state")).toBeVisible();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeVisible();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toHaveAttribute("aria-current", "page");
  await nav(page).getByText("Archived (1)").click();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
});

test("the Archived label stays on one line at a narrow width", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 });
  await anvilLink(page);
  const summary = nav(page).locator("summary");
  await expect(summary).toBeVisible();
  await expect(summary).toHaveAccessibleName(/Archived \(1\)/);
  const box = await summary.evaluate((el) => ({
    scroll: el.scrollWidth, client: el.clientWidth, height: el.getBoundingClientRect().height,
    line: parseFloat(getComputedStyle(el).lineHeight) || 20 }));
  expect(box.scroll).toBeLessThanOrEqual(box.client);
  expect(box.height).toBeLessThan(box.line * 2);
});

const order = (page: Page) => page.getByRole("region", { name: "Agent list" }).locator("[draggable]")
  .evaluateAll((rows) => rows.map((row) => row.getAttribute("aria-label")));
const sidebar = (page: Page) => nav(page).getByRole("button").evaluateAll((buttons) =>
  buttons.map((b) => b.textContent ?? ""));

// The other spec files (running in parallel) open the first agent, so these tests leave it alone
// and each puts the original order back.
async function restoreOrder(page: Page, names: string[]) {
  await page.evaluate(async (wanted) => {
    const { settings: current } = await (await fetch("/api/settings")).json();
    const rank = (a: { name: string; archived: boolean }) => (a.archived ? -1 : wanted.indexOf(a.name));
    const active = current.agents.filter((a: { archived: boolean }) => !a.archived)
      .sort((a: { name: string; archived: boolean }, b: { name: string; archived: boolean }) => rank(a) - rank(b));
    let next = 0;
    current.agents = current.agents.map((a: { archived: boolean }) => (a.archived ? a : active[next++]));
    await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ settings: current, version: current.version }) });
  }, names);
}

test("Move down reorders the agents, survives a reload, and the sidebar follows", async ({ page }) => {
  await openSettings(page);
  const before = (await order(page)).filter((n): n is string => n !== null);
  try {
    expect(before.length).toBeGreaterThan(2);
    const list = page.getByRole("region", { name: "Agent list" });
    await list.getByRole("group", { name: before[1] }).getByRole("button", { name: "Move down" }).click();
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    const after = [before[0], before[2], before[1], ...before.slice(3)];
    expect(await order(page)).toEqual(after);
    await page.reload();
    await expect(list.locator("[draggable]")).toHaveCount(before.length);
    expect(await order(page)).toEqual(after);
    await expect(list.getByRole("group", { name: after[0] }).getByRole("button", { name: "Move up" })).toBeDisabled();
    await expect(list.getByRole("group", { name: after[1] }).getByRole("button", { name: "Move up" })).toBeEnabled();
    await page.getByRole("button", { name: "Back to conversations" }).click();
    await expect(nav(page).getByRole("button", { name: new RegExp(after[1]) }).first()).toBeVisible();
    const names = await sidebar(page);
    const index = (name: string) => names.findIndex((text) => text.includes(name));
    expect(index(after[0])).toBeLessThan(index(after[1]));
  } finally {
    await restoreOrder(page, before);
  }
});

test("dragging an agent to a new place reorders and saves", async ({ page }) => {
  await openSettings(page);
  const list = page.getByRole("region", { name: "Agent list" });
  const before = (await order(page)).filter((n): n is string => n !== null);
  try {
    const last = before[before.length - 1];
    const expected = [before[0], last, ...before.slice(1, -1)];
    await list.getByRole("group", { name: last }).getByLabel("Drag to reorder")
      .dragTo(list.getByRole("group", { name: before[1] }));
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    expect(await order(page)).toEqual(expected);
    await page.reload();
    await expect(list.locator("[draggable]")).toHaveCount(before.length);
    expect(await order(page)).toEqual(expected);
  } finally {
    await restoreOrder(page, before);
  }
});
