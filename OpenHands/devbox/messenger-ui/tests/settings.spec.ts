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
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toHaveCount(0);
  await expect(page.getByText("Archived (1)")).toBeVisible();
});
