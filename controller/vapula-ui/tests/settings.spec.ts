import { expect, test, type Page } from "./fixtures";

// One agent, Anvil, carries this file from creation to archive, so the tests run in order.
// Other spec files share the backend and never touch Anvil.
test.describe.configure({ mode: "serial" });

const PNG_1x1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lAAAAABJRU5ErkJggg==", "base64");

async function openSettings(page: Page) {
  await page.goto("/");
  // The session cookie outlives a reload, so a second visit in one test is already signed in.
  const settings = page.getByRole("button", { name: "Settings", exact: true });
  await expect(page.getByLabel("Password").or(settings)).toBeVisible();
  if (await page.getByLabel("Password").isVisible()) {
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
  }
  await settings.click();
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.getByRole("heading", { name: "Fleet settings" })).toBeVisible();
}

async function editAnvil(page: Page) {
  await openSettings(page);
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
}

const nav = (page: Page) => page.getByRole("navigation", { name: "Agents" });

test("engine choices and model defaults follow the backend response", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/settings", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    body.engine_options.engines = body.engine_options.engines.filter(
      (choice: { value: string }) => choice.value !== "opencode/codex");
    body.engine_options.engines.find((choice: { value: string }) => choice.value === "claude-code/claude").label = "Backend Claude";
    body.engine_options.default_models.claude = "backend-claude-model";
    body.settings.agents = body.settings.agents.filter((agent: { engine: { provider: string } }) => agent.engine.provider !== "claude");
    await route.fulfill({ response, json: body });
  });
  await openSettings(page);
  await page.getByRole("main").getByRole("button", { name: /Forge[^@]* avatar/ }).click();
  const engine = page.getByLabel("Engine");
  await expect(engine.locator("option[value='opencode/codex']")).toHaveCount(0);
  await expect(engine.locator("option[value='claude-code/claude']")).toHaveText("Backend Claude");
  await engine.selectOption("claude-code/claude");
  await expect(page.getByLabel("Custom model ID")).toHaveValue("backend-claude-model");
});

test("agent editing waits for the backend engine contract", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/settings", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    delete body.engine_options;
    await route.fulfill({ response, json: body });
  });
  await openSettings(page);
  await expect(page.getByRole("alert")).toContainText("Engine choices unavailable");
  await expect(page.getByRole("button", { name: "Add agent" })).toBeDisabled();
  await expect(page.getByRole("main").getByRole("button", { name: /Forge[^@]* avatar/ })).toBeDisabled();
});

// Under --repeat-each the backend keeps each earlier run's archived Anvil: count them, and
// rename them out of the way so the /Anvil/ lookups below find only this run's.
const archivedLabel = () => `Archived (${test.info().repeatEachIndex + 1})`;
async function retireEarlierAnvils(page: Page) {
  const status = await page.evaluate(async () => {
    const { settings } = await (await fetch("/api/settings")).json();
    const old = settings.agents.filter((a: { name: string; archived: boolean }) => a.archived && a.name.startsWith("Anvil"));
    if (!old.length) return "none";
    old.forEach((a: { id: string; name: string }) => { a.name = `Retired ${a.id}`; });
    const res = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings, version: settings.version }) });
    return res.ok ? "renamed" : `${res.status} ${await res.text()}`;
  });
  expect(status).toMatch(/^(none|renamed)$/);
  if (status === "renamed") await page.reload();
}

test("add an agent with its own model and give it a task", async ({ page }) => {
  await openSettings(page);
  await retireEarlierAnvils(page);
  await page.getByRole("button", { name: "Add agent" }).click();
  await page.getByLabel("Name").fill("Anvil");
  await page.getByLabel("Handle").fill("anvil");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await page.getByLabel("Model", { exact: true }).selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID").fill("test-coder-model:30b");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil");
  const anvil = nav(page).getByRole("button", { name: /Anvil/ });
  await expect(anvil).toContainText("@anvil · OpenCode · local · test-coder-model:30b");
  await anvil.click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Anvil" })).toBeVisible();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("acme/agent-integration-lab");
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
  await page.getByLabel("Custom model ID").fill("test-coder-model:30b");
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

test("the local engine fills in the local model and lists the local server's models", async ({ page }) => {
  const asked: string[] = [];
  await page.route((url) => url.pathname === "/api/models", (route) => {
    asked.push(new URL(route.request().url()).searchParams.get("provider") ?? "");
    return route.fulfill({ json: { models: [{ id: "test-local-model", name: "test-local-model" }], error: "" } });
  });
  await editAnvil(page);
  // The local-small tier is retired: there is one local engine.
  await expect(page.getByLabel("Engine").locator("option[value='opencode/local-small']")).toHaveCount(0);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("test-local-model");
  await expect(page.locator("#agent-model option[value='test-local-model']")).toHaveCount(1);
  expect(asked).toContain("local");
  expect(asked).not.toContain("local-small");
});

test("pick a Claude model from the list, with the alias spelled out, and save it", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  const model = page.getByLabel("Model", { exact: true });
  await expect(model.locator("option").first()).toHaveText("Latest Opus (now Claude Opus 5.5)");
  await expect(model.locator("option:checked")).toHaveText(/Latest Opus \(now /);
  await model.selectOption("claude-sonnet-5-5");
  await expect(page.getByLabel("Custom model ID")).toHaveCount(0);
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: /Anvil[^@]* avatar/ }))
    .toContainText("claude-sonnet-5-5");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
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
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("__other__");
  await expect(page.getByLabel("Custom model ID")).toHaveValue("claude-opus-9-9");
});

test("a model list that fails opens the text field with the current value, and a custom id saves", async ({ page }) => {
  await page.route((url) => url.pathname === "/api/models", (route) =>
    route.fulfill({ json: { models: [], error: "could not list models: broker down" } }));
  await editAnvil(page);
  const model = page.getByLabel("Model", { exact: true });
  await expect(page.getByText("could not list models: broker down")).toBeVisible();
  // vap-xkla: the text field opens by itself; the select keeps the current value to go back to.
  const custom = page.getByLabel("Custom model ID");
  await expect(custom).toBeVisible();
  const current = await custom.inputValue();
  await expect(model).toHaveValue("__other__");
  await expect(model.locator("option")).toHaveText([current, "Other…"]);
  await expect(model).toHaveAttribute("aria-describedby", "agent-model-error");
  await custom.fill("claude-sonnet-9-1");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
  // The list still fails, so the saved id is back in the text field.
  await expect(page.getByLabel("Custom model ID")).toHaveValue("claude-sonnet-9-1");
});

test("the alias opus saves as the alias", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Model", { exact: true }).selectOption("opus");
  await expect(page.getByLabel("Custom model ID")).toHaveCount(0);
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("opus");
});

test("a pick made the moment the model list arrives is kept", async ({ page }) => {
  // The list arrives after the editor opens; picking from it straight away (before React's
  // effects flush) must not be undone by the editor switching to the typed input.
  await page.route((url) => url.pathname === "/api/models", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 500));
    return route.fulfill({ json: { models: [{ id: "pick-me", name: "pick-me" }, { id: "other-one", name: "other-one" }], error: "" } });
  });
  await openSettings(page);
  await page.evaluate(() => { new MutationObserver((_, observer) => {
    const select = document.querySelector<HTMLSelectElement>("#agent-model");
    if (!select?.querySelector("option[value='pick-me']")) return;
    observer.disconnect();
    select.value = "pick-me";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  }).observe(document.body, { childList: true, subtree: true }); });
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("pick-me");
  await expect(page.getByLabel("Custom model ID")).toHaveCount(0);
});

test("the auto engine saves each of its two models to its own provider", async ({ page }) => {
  // The live local server's model list changes; a fixed one keeps the fallback a custom ID.
  await page.route("**/api/models?provider=local*", (route) =>
    route.fulfill({ json: { models: [{ id: "listed-local", name: "listed-local" }], error: "" } }));
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("auto/frontier");
  await page.getByLabel("Claude model").selectOption("claude-haiku-4-5-20251001");
  await page.getByLabel("Codex model").selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID (codex)").fill("gpt-5.6-custom");
  await page.getByLabel("Use local fallback when frontier usage is full").check();
  await page.getByLabel("Local fallback model").selectOption({ label: "Other…" });
  await page.getByLabel("Custom model ID (local fallback)").fill("test-alt-model");
  await expect(page.getByLabel("Custom model ID (claude)")).toHaveCount(0);
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  const stored = await page.evaluate(async () => {
    const { settings } = await (await fetch("/api/settings")).json();
    return settings.agents.find((a: { name: string }) => a.name === "Anvil Prime").engine;
  });
  expect(stored.models).toEqual({ claude: "claude-haiku-4-5-20251001", codex: "gpt-5.6-custom" });
  expect(stored.fallback_model).toBe("test-alt-model");
  await page.reload();
  await page.getByRole("main").getByRole("button", { name: /Anvil[^@]* avatar/ }).click();
  await expect(page.getByLabel("Claude model")).toHaveValue("claude-haiku-4-5-20251001");
  await expect(page.getByLabel("Custom model ID (codex)")).toHaveValue("gpt-5.6-custom");
  await expect(page.getByLabel("Use local fallback when frontier usage is full")).toBeChecked();
  await expect(page.getByLabel("Local fallback model")).toHaveValue("__other__");
  await expect(page.getByLabel("Custom model ID (local fallback)")).toHaveValue("test-alt-model");
});

// Local jobs use the endpoint vapulad runs with, so the page shows that one
// and refuses to save another (vap-ygek.7).
test("the fleet tab shows the one local endpoint and refuses a different one", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByLabel("Local endpoint", { exact: true })).toHaveValue("http://model-host.test:8080/v1");
  await expect(page.getByLabel("Small local endpoint")).toHaveCount(0);
  await page.getByLabel("Local endpoint", { exact: true }).fill("http://other-host.test:8080/v1");
  // The Reviews card has the same button; this is the one at the bottom of the page.
  await page.getByRole("button", { name: "Save fleet settings" }).last().click();
  await expect(page.getByTestId("error-local_endpoint")).toContainText("VAPULA_MODEL_BASE_URL");
});

// The lines of Vapula's own jobs: weekly and five-hour, per provider (vap-3m4zc).
test("the fleet tab saves each provider's usage lines", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByLabel("Claude weekly line (%)")).toHaveValue("90");
  await expect(page.getByLabel("Codex weekly line (%)")).toHaveValue("");
  for (const name of ["Claude", "Codex", "Gemini"]) await expect(page.getByLabel(`${name} five-hour line (%)`)).toHaveValue("70");
  await page.getByLabel("Codex weekly line (%)").fill("60");
  await page.getByRole("button", { name: "Save fleet settings" }).last().click();
  await page.reload();
  await openSettings(page);
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByLabel("Codex weekly line (%)")).toHaveValue("60");
  await page.getByLabel("Codex weekly line (%)").fill("");
  await page.getByRole("button", { name: "Save fleet settings" }).last().click();
  await expect(page.getByLabel("Codex weekly line (%)")).toHaveValue("");
});

test("settings explains which changes save now and which need a deploy or restart", async ({ page }) => {
  await openSettings(page);
  await expect(page.getByText("Agent, fleet and default team changes save here for later work.", { exact: false })).toBeVisible();
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByText("Later worker launches and capacity decisions", { exact: false })).toBeVisible();
  await page.getByRole("tab", { name: "Other configuration" }).click();
  const other = page.getByRole("region", { name: "Other configuration" });
  await expect(other.getByText("How Vapula is set up on its host, in plain words.", { exact: false })).toBeVisible();
  await expect(other.getByText("Not changed from this page yet", { exact: false }).first()).toBeVisible();
  await other.getByText("Repository owners and bot access", { exact: true }).click();
  await expect(other.getByLabel("Organisation owners")).toBeVisible();
  await expect(other.getByLabel("Trusted labelers")).toHaveCount(0);
  await expect(other.getByRole("button", { name: "Save repository rules" })).toBeVisible();
});

// Host and owner settings are read-only (owner's decision 2026-12-13, vap-dqju.6): the page
// shows what vapulad read, with no Save button, and secrets only as set or not set.
test("host and owner settings are shown as Vapula read them, with no Save button", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Other configuration" }).click();
  const other = page.getByRole("region", { name: "Other configuration" });
  await expect(other.getByRole("region", { name: "Connections" })).toContainText("Code forge");
  await other.getByText("Technical details", { exact: true }).click();
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("forge_url");
  await expect(other.getByLabel("Service values", { exact: true })).toContainText("model_base_url");
  await expect(other.getByRole("button", { name: /Save (host|owner) settings/ })).toHaveCount(0);
  await expect(other.getByRole("textbox", { name: /Repositories offered|API clients/ })).toHaveCount(0);
  const reply = await page.evaluate(async () => await (await fetch("/api/operator-config")).text());
  expect(reply).not.toContain("token_sha256");
  const put = await page.evaluate(async () => (await fetch("/api/operator-config", { method: "PUT", body: "{}" })).status);
  expect(put).toBeGreaterThanOrEqual(400);
});

test("repository owner and bot access rules save through the Settings API without replacing built-in exclusions", async ({ page }) => {
  await openSettings(page);
  const original = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  await page.getByRole("tab", { name: "Other configuration" }).click();
  await page.getByText("Repository owners and bot access", { exact: true }).click();
  await page.getByLabel("Organisation owners").fill("agents = repo-owner");
  await page.getByRole("button", { name: "Save repository rules" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved repository rules");
  const saved = await page.evaluate(async () => (await (await fetch("/api/settings")).json()).settings.fleet);
  expect(saved.org_owners).toEqual({ agents: "repo-owner" });
  expect(saved.bot_grant_skip).toEqual(original.bot_grant_skip);
  await page.evaluate(async (fleet) => {
    const current = await (await fetch("/api/settings")).json();
    const response = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version: current.version, settings: { ...current.settings, fleet } }) });
    if (!response.ok) throw new Error(`restore failed: ${response.status}`);
  }, original);
});

test("the owner creates an API client token in Settings, shown once, after typing the current password", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Other configuration" }).click();
  await page.getByText("Passwords and sign-ins", { exact: true }).click();
  const creds = page.getByRole("region", { name: "Passwords and sign-ins" });
  await expect(creds.getByText("Owner password")).toBeVisible();
  await creds.getByText("Add a program").click();
  await creds.getByLabel("Name").first().fill("e2e-desk");
  await creds.getByLabel("Repositories (owner/name, comma separated)").fill("acme/agent-integration-lab");
  await creds.getByRole("button", { name: "Add program" }).click();
  await expect(creds.getByRole("alert")).toHaveText("Type your current password first.");
  await creds.getByLabel("Current password (needed for every change)").fill("not the password");
  await creds.getByRole("button", { name: "Add program" }).click();
  await expect(creds.getByRole("alert")).toHaveText("the current password is wrong");
  await creds.getByLabel("Current password (needed for every change)").fill("pw");
  await creds.getByRole("button", { name: "Add program" }).click();
  await expect(creds.getByRole("status")).toContainText("Created e2e-desk. Restart Vapula to apply.");
  const token = await creds.getByTestId("revealed-token").textContent();
  expect(token).toMatch(/^vap_[0-9a-f]{64}$/);
  await expect(creds.getByLabel("Current password (needed for every change)")).toBeEmpty();
  if (process.env.CREDENTIALS_SCREENSHOT) {
    await page.setViewportSize({ width: 1440, height: 2200 });
    await creds.screenshot({ path: process.env.CREDENTIALS_SCREENSHOT });
  }
  const status = await page.evaluate(async () => await (await fetch("/api/operator-credentials")).text());
  expect(status).not.toContain(token!);
  expect(status).not.toContain("token_sha256");
  expect(status).not.toContain("password_scrypt");
  await page.reload();
  await page.getByRole("tab", { name: "Other configuration" }).click();
  await expect(page.getByTestId("revealed-token")).toHaveCount(0);
  await page.getByText("Passwords and sign-ins", { exact: true }).click();
  await expect(page.getByRole("region", { name: "Passwords and sign-ins" })).toContainText("e2e-desk");
  await expect(page.getByRole("region", { name: "Passwords and sign-ins" })).toContainText("restart Vapula to apply them");
  // Replacing a token asks twice, and the new one differs.
  const again = page.getByRole("region", { name: "Passwords and sign-ins" });
  await again.getByLabel("Current password (needed for every change)").fill("pw");
  await again.getByRole("button", { name: "New token" }).click();
  await expect(again.getByTestId("revealed-token")).toHaveCount(0);
  await again.getByRole("button", { name: "Confirm: replace token" }).click();
  await expect(again.getByRole("status")).toContainText("New token for e2e-desk");
  await expect(again.getByTestId("revealed-token")).not.toHaveText(token!);
});

test("the ticket hint names both ticket tiers", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await expect(page.getByText("only the local and frontier ticket tiers exist today")).toBeVisible();
});

test("an agent can run on Gemini (Google Antigravity), starting on the default model, under the same ticket hint", async ({ page }) => {
  await editAnvil(page);
  await expect(page.getByLabel("Engine").locator("option[value='antigravity/antigravity']")).toHaveText("Gemini (Google Antigravity)");
  await page.getByLabel("Engine").selectOption("antigravity/antigravity");
  await expect(page.getByText("only the local and frontier ticket tiers exist today")).toBeVisible();
  // The test backend has no Antigravity sign-in, so no Gemini model is listed and the default is typed in.
  await expect(page.getByLabel("Custom model ID")).toHaveValue("gemini-4-neon-medium");
});

test("upload a picture, cropped to a 256 pixel square", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Picture").setInputFiles({ name: "anvil.png", mimeType: "image/png", buffer: PNG_1x1 });
  await expect(page.getByRole("img", { name: "Picture preview" })).toBeVisible();
  await page.getByRole("button", { name: "Use picture" }).click();
  await expect(page.getByRole("status")).toHaveText("Picture updated");
  const avatar = nav(page).getByRole("img", { name: "Anvil Prime avatar" });
  await expect(avatar).toHaveAttribute("src", /^\/avatars\/anvil(-\d+)?-[0-9a-f]{12}\.(webp|png)$/);
  await expect(avatar).toHaveJSProperty("naturalWidth", 256);
});

test("a refused field shows its error beside the field", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Handle").fill("forge");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByTestId("error-handle")).toHaveText("@forge is taken by Forge");
  await page.getByLabel("Handle").fill("anvil");
  await page.getByLabel("Concurrent job limit").fill("0");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByTestId("error-max_concurrent")).toHaveText("Concurrent job limit must be an integer between 1 and 16.");
  await page.getByLabel("Concurrent job limit").fill("4");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await editAnvil(page);
  await expect(page.getByLabel("Concurrent job limit")).toHaveValue("4");
});

test("an agent sets when its quiet jobs are stopped, and there is no time limit", async ({ page }) => {
  const clio = () => page.getByRole("main").getByRole("button", { name: /^Clio avatar/ }).click();
  const quiet = () => page.getByLabel("Stop when quiet for (minutes)");
  const save = async () => {
    await page.getByRole("button", { name: "Save agent" }).click();
    await expect(page.getByRole("status")).toHaveText("Saved Clio");
    await clio();
  };
  await openSettings(page);
  await clio();
  // Quiet for 30 minutes stops any agent; nothing stops a working agent.
  await expect(quiet()).toHaveValue("30");
  await expect(page.getByLabel("Time limit (minutes)")).toHaveCount(0);
  await quiet().fill("2000");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByTestId("error-idle_minutes")).toContainText("0 to 1440");
  await quiet().fill("45");
  await save();
  await expect(quiet()).toHaveValue("45");
  await quiet().fill("30");
  await save();
});

test("an unsaved change keeps Save agent in view on a small window", async ({ page }) => {
  // A model chosen at the top of a long form is not saved until Save agent is pressed,
  // and on a small window that button sat below the edge, out of sight.
  await page.setViewportSize({ width: 1280, height: 640 });
  await openSettings(page);
  await page.getByRole("main").getByRole("button", { name: /^Clio avatar/ }).click();
  const save = page.getByRole("button", { name: "Save agent" });
  const status = page.getByTestId("agent-save-status");
  await expect(status).toHaveCount(0);
  await page.getByLabel("Stop when quiet for (minutes)").fill("31");
  await expect(status).toHaveText("Unsaved changes");
  await expect(save).toBeInViewport();
  await page.getByLabel("Stop when quiet for (minutes)").fill("30");
  await expect(status).toHaveCount(0);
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
  await expect(page.getByRole("region", { name: "Agent list" }).getByText(archivedLabel())).toBeVisible();
  await expect(nav(page).getByText(archivedLabel())).toBeVisible();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
});

test("an archived agent's thread still opens, without New task", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("button", { name: "Back to conversations" }).click();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
  await nav(page).getByText(archivedLabel()).click();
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
  await nav(page).getByText(archivedLabel()).click();
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toBeHidden();
});

test("the Archived label stays on one line at a narrow width", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 });
  await anvilLink(page);
  const summary = nav(page).locator("summary");
  await expect(summary).toBeVisible();
  await expect(summary).toHaveAccessibleName(archivedLabel());
  const box = await summary.evaluate((el) => ({
    scroll: el.scrollWidth, client: el.clientWidth, height: el.getBoundingClientRect().height,
    line: parseFloat(getComputedStyle(el).lineHeight) || 20 }));
  expect(box.scroll).toBeLessThanOrEqual(box.client);
  expect(box.height).toBeLessThan(box.line * 2);
});

type Row = { id: string; name: string; archived: boolean };
const rows = (page: Page): Promise<Row[]> => page.evaluate(async () =>
  (await (await fetch("/api/settings")).json()).settings.agents);
const listed = (page: Page) => page.getByRole("region", { name: "Agent list" }).locator("[draggable]")
  .evaluateAll((els) => els.map((el) => el.getAttribute("aria-label") ?? ""));
const sidebar = (page: Page) => nav(page).locator("button img").evaluateAll((imgs) =>
  imgs.map((img) => (img.getAttribute("alt") ?? "").replace(/ avatar$/, "")));

// Puts every agent (archived ones too) in the given id order, asserting the save went through.
async function putOrder(page: Page, ids: string[]) {
  const status = await page.evaluate(async (wanted) => {
    const { settings } = await (await fetch("/api/settings")).json();
    settings.agents = wanted.map((id) => settings.agents.find((a: { id: string }) => a.id === id));
    const res = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings, version: settings.version }) });
    return res.ok ? "ok" : `${res.status} ${await res.text()}`;
  }, ids);
  expect(status).toBe("ok");
}

// These tests share the backend's agent order, so they run one after another (playwright.config.ts
// also runs one worker) and each puts the original order back.
test.describe.serial("reordering agents", () => {
  let original: string[] = [];
  test.beforeEach(async ({ page }) => { original = (await openSettingsIds(page)); });
  test.afterEach(async ({ page }) => { await putOrder(page, original); });

  async function openSettingsIds(page: Page) {
    await openSettings(page);
    return (await rows(page)).map((r) => r.id);
  }

  test("Move down reorders the agents, survives a reload, and the sidebar follows", async ({ page }) => {
    await expect(page.getByRole("region", { name: "Agent list" }).locator("[draggable]").first()).toBeVisible();
    const before = await listed(page);
    expect(before.length).toBeGreaterThan(3);
    const [a, b] = [before[1], before[2]];
    const side = await sidebar(page);
    expect(side.indexOf(a)).toBeLessThan(side.indexOf(b));
    const list = page.getByRole("region", { name: "Agent list" });
    await list.getByRole("button", { name: `Move ${a} down`, exact: true }).click();
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    const after = [before[0], b, a, ...before.slice(3)];
    expect(await listed(page)).toEqual(after);
    await page.reload();
    await expect(list.locator("[draggable]")).toHaveCount(before.length);
    expect(await listed(page)).toEqual(after);
    await expect(list.getByRole("button", { name: `Move ${after[0]} up`, exact: true })).toHaveAttribute("aria-disabled", "true");
    await page.getByRole("button", { name: "Back to conversations" }).click();
    await expect(nav(page).getByRole("img", { name: `${a} avatar`, exact: true })).toBeVisible();
    const swapped = await sidebar(page);
    expect(swapped.indexOf(b)).toBeLessThan(swapped.indexOf(a));
  });

  test("dragging an agent to a new place reorders and saves", async ({ page }) => {
    const list = page.getByRole("region", { name: "Agent list" });
    await expect(list.locator("[draggable]").first()).toBeVisible();
    const before = await listed(page);
    const last = before[before.length - 1];
    const expected = [before[0], last, ...before.slice(1, -1)];
    await list.getByRole("group", { name: last, exact: true }).getByTitle("Drag to reorder")
      .dragTo(list.getByRole("group", { name: before[1], exact: true }));
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    expect(await listed(page)).toEqual(expected);
    await page.reload();
    await expect(list.locator("[draggable]")).toHaveCount(before.length);
    expect(await listed(page)).toEqual(expected);
  });

  test("focus follows the moved agent's button, or the other one at the end of the list", async ({ page }) => {
    const list = page.getByRole("region", { name: "Agent list" });
    await expect(list.locator("[draggable]").first()).toBeVisible();
    const before = await listed(page);
    const mover = before[1];
    const down = list.getByRole("button", { name: `Move ${mover} down`, exact: true });
    await down.focus();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    await expect(list.locator("[draggable]").nth(2).getByRole("button", { name: `Move ${mover} down`, exact: true })).toBeFocused();
    expect(await page.evaluate(() => document.activeElement?.getAttribute("aria-label"))).toBe(`Move ${mover} down`);
    // Walk it to the end: its Move down is then unavailable, so Move up takes the focus.
    for (let i = 3; i < before.length; i++) {
      await page.keyboard.press("Enter");
      await expect(list.locator("[draggable]").nth(i).getByRole("button", { name: `Move ${mover} up` })).toBeVisible();
    }
    await expect(list.locator("[draggable]").nth(before.length - 1).getByRole("button", { name: `Move ${mover} up`, exact: true })).toBeFocused();
  });

  test("with archived agents in between, a move keeps their slots", async ({ page }) => {
    const all = await rows(page);
    const archived = all.find((r) => r.archived);
    expect(archived).toBeTruthy();
    const active = all.filter((r) => !r.archived).map((r) => r.id);
    // Archived agent in slot 2, between active ones (earlier repeats' archived agents go last).
    const rest = all.filter((r) => r.archived && r.id !== archived!.id).map((r) => r.id);
    await putOrder(page, [active[0], active[1], archived!.id, ...active.slice(2), ...rest]);
    await page.reload();
    await expect(page.getByRole("region", { name: "Agent list" }).locator("[draggable]")).toHaveCount(active.length);
    const names = await listed(page);
    await page.getByRole("region", { name: "Agent list" }).getByRole("button", { name: `Move ${names[1]} down`, exact: true }).click();
    await expect(page.getByRole("status")).toHaveText("Saved agent order");
    const now = await rows(page);
    expect(now[2].id).toBe(archived!.id);
    expect(now.filter((r) => !r.archived).map((r) => r.id)).toEqual([active[0], active[2], active[1], ...active.slice(3)]);
    expect(await listed(page)).toEqual([names[0], names[2], names[1], ...names.slice(3)]);
  });
});
