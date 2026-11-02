import { expect, test } from "./fixtures";

async function stoppedChat(page: import("@playwright/test").Page, instruction: string) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill(instruction);
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByRole("button", { name: "Release chat" })).toHaveCount(0);  // only once it waits on the owner
  await page.getByRole("button", { name: "Stop chat" }).click();
  await expect(page.getByTestId("state")).toHaveText("stopped");
}

test("release a stopped chat and see its branch", async ({ page }) => {
  await stoppedChat(page, "Release UI check");
  await page.route("**/api/threads/*/release", async (route) => {
    const id = route.request().url().split("/").at(-2);
    const thread = await (await page.request.get(`/api/threads/${id}`)).json();
    await route.fulfill({ json: { ...thread, reason: "Released to branch vapula/released/x-1234abcd",
      released_branch: "vapula/released/x-1234abcd" } });
  });
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Release chat" }).click();
  await expect(page.getByTestId("released-branch")).toContainText("vapula/released/x-1234abcd");
  await expect(page.getByRole("button", { name: "Release chat" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Hand off chat" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0);
  // Released is terminal for the bot: no composer, and the note names the branch to pull.
  await expect(page.getByLabel("Message")).toHaveCount(0);
  await expect(page.getByTestId("released-note")).toContainText("vapula/released/x-1234abcd");
});

test("hand a stopped chat to another agent", async ({ page }) => {
  await stoppedChat(page, "Hand off UI check");
  let sent: unknown = null;
  await page.route("**/api/threads/*/handoff", async (route) => {
    sent = route.request().postDataJSON();
    const id = route.request().url().split("/").at(-2);
    const thread = await (await page.request.get(`/api/threads/${id}`)).json();
    await route.fulfill({ json: { ...thread, contact: "claude", state: "queued", reason: "retry requested" } });
  });
  await page.getByRole("button", { name: "Hand off chat" }).click();
  const dialog = page.getByRole("dialog", { name: "Hand off chat" });
  await expect(dialog.getByRole("option", { name: /Forge/ })).toHaveCount(0);  // not the chat's own agent
  await dialog.getByLabel("Continue on").selectOption({ label: "Clio (claude)" });
  page.once("dialog", (confirm) => confirm.accept());
  await dialog.getByRole("button", { name: "Hand off", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(sent).toEqual({ contact: "claude" });
  await expect(page.getByTestId("state")).not.toHaveText("stopped");
});
