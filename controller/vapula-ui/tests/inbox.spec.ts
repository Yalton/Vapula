import { expect, test } from "./fixtures";
import type { ApprovalItem, Approvals } from "../src/api";

async function signIn(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("img", { name: "Forge avatar" }).first()).toBeVisible();
}

test("the inbox lists the threads waiting on the owner and opens one", async ({ page }) => {
  await signIn(page);
  // The seeded backend has team jobs that need the owner; the nav shows how many.
  await expect(page.getByTestId("inbox-count")).toBeVisible();
  await page.getByRole("button", { name: "Inbox" }).click();
  const inbox = page.getByRole("region", { name: "Inbox" });
  // Each entry leads with a plain summary, not the raw report (vap-xw46).
  const coop = inbox.getByTestId("inbox-item").filter({ hasText: /Team job · acme\/agent-integration-lab · needs-you/ }).first();
  await expect(coop).toBeVisible();
  await expect(coop.getByTestId("inbox-summary")).not.toContainText("25 runs");
  await expect(coop.getByText(/Team job · acme\/agent-integration-lab · needs-you/)).toBeVisible();
  await coop.click();
  await expect(page.getByText(/Add co-op mode/).first()).toBeVisible();
});

test("a bead whose agent asked the owner shows its question in the inbox", async ({ page }) => {
  await page.route("**/api/inbox", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const thread = { id: "t-seeded", kind: "ticket", repo: "acme/agent-integration-lab", title: "w-1.1 Store",
      state: "finished", readonly: true, contact: null, instruction: null };
    await route.fulfill({ response, json: { items: [{ thread, why: "1. Postgres or SQLite?", bead: "w-1.1",
      updated_at: "2099-01-01T00:00:00Z" }, ...body.items] } });
  });
  await signIn(page);
  await page.getByRole("button", { name: "Inbox" }).click();
  const first = page.getByTestId("inbox-item").first();
  await expect(first).toContainText("w-1.1 Store");
  await expect(first).toContainText("Bead · acme/agent-integration-lab");
  await expect(first).toContainText("1. Postgres or SQLite?");
});

test("the inbox counts unanswered questions per project and lists the newest projects first", async ({ page }) => {
  const batch = (id: string, repo: string, created_at: number, answers: string[]): Approvals["open"][number] => ({
    id, repo, created_at, session_label: id,
    items: answers.map((answer, index): ApprovalItem => ({
      id: `${id}-${index}`, batch_id: id, title: "What should we do?", body: [], hands: false, options: [], images: [],
      answer, note: "", answered_at: answer ? created_at : null, dismissed: false, acted: null,
    })),
  });
  await page.route("**/api/inbox", async (route) => {
    await route.fulfill({ json: { items: [], approvals: { open: [
      batch("first", "acme/ExampleApp", 1, ["", "keep"]),
      batch("unassigned", "", 3, [""]),
      batch("second", "agents/Vapula", 4, ["", ""]),
      batch("third", "acme/ExampleApp", 2, [""]),
    ], answered: [] } } });
  });

  await signIn(page);
  await expect(page.getByTestId("inbox-count")).toHaveText("5");
  await page.getByRole("button", { name: "Inbox" }).click();
  const rows = page.getByTestId(/^inbox-approvals-/);
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0)).toHaveAccessibleName("agents/Vapula 2 questions");
  await expect(rows.nth(1)).toHaveAccessibleName("No project 1 question");
  await expect(rows.nth(2)).toHaveAccessibleName("acme/ExampleApp 2 questions");
  await expect(page.getByRole("main", { name: "Approvals" })).toHaveCount(0);
});
