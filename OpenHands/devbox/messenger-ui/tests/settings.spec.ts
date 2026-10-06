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
  await page.getByLabel("Model", { exact: true }).fill("qwen3-coder:30b");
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
  await page.getByLabel("Model", { exact: true }).fill("gpt-6");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByTestId("warning")).toContainText("claude-opus-*");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await page.getByLabel("Model", { exact: true }).fill("qwen3-coder:30b");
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
  await expect(page.locator("#models-local-small option[value='tiny:1b']")).toHaveCount(1);
  expect(asked).toContain("local-small");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("qwen3.6-35b-a3b");
  await expect(page.locator("#models-local option[value='qwen3.6-35b-a3b']")).toHaveCount(1);
  await expect(page.locator("#models-local option[value='tiny:1b']")).toHaveCount(0);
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
