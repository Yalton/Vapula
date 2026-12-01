import { expect, test } from "./fixtures";

// 1x1 PNG, served for every approval image.
const PIXEL = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==", "base64");

type Item = { id: string; batch_id: string; title: string; body: string[]; hands: boolean;
  options: { key: string; label: string; rec: boolean }[]; images: { id: string; alt: string }[];
  answer: string; note: string; answered_at: number | null; dismissed: boolean; acted: string | null };

const item = (id: string, batch: string, title: string, extra: Partial<Item> = {}): Item => ({
  id, batch_id: batch, title, body: [], hands: false, images: [], answer: "", note: "", answered_at: null, dismissed: false, acted: null,
  options: [{ key: "keep", label: "Keep", rec: true }, { key: "tone", label: "Tone down", rec: false }], ...extra });

/** A stand-in for the approval routes with the server's rules: a batch stays open while a question
 * of it is unanswered (a dismissed one counts as answered), and its questions move to the answered
 * list once all are. */
async function approvals(page: import("@playwright/test").Page, batches: { id: string; repo: string; session_label: string; items: Item[] }[]) {
  const posts: { id: string; body: Record<string, string | boolean> }[] = [];
  const done = (i: Item) => !!i.answer || !!i.note || i.dismissed;
  await page.route("**/api/inbox", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const open = batches.filter((b) => !b.items.every(done)).map((b) => ({ ...b, created_at: 1 }));
    const answered = batches.filter((b) => b.items.every(done))
      .flatMap((b) => b.items.map((i) => ({ ...i, repo: b.repo, session_label: b.session_label })));
    await route.fulfill({ response, json: { items: body.items, approvals: { open, answered } } });
  });
  await page.route("**/api/approvals/items/*/answer", async (route) => {
    const id = new URL(route.request().url()).pathname.split("/")[4];
    const body = route.request().postDataJSON();
    posts.push({ id, body });
    const found = batches.flatMap((b) => b.items).find((i) => i.id === id)!;
    if (found.acted !== null) return route.fulfill({ status: 409, json: { error: "the agent has already acted on this answer" } });
    Object.assign(found, body, { answered_at: 2 });
    if (body.dismissed) Object.assign(found, { answer: "", note: "" });
    else if (body.answer || body.note) found.dismissed = false;
    await route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/approvals/images/*", (route) => route.fulfill({ contentType: "image/png", body: PIXEL }));
  return posts;
}

async function openProject(page: import("@playwright/test").Page, repo: string) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Inbox", exact: true }).click();
  await page.getByTestId(`inbox-approvals-${repo || "none"}`).click();
  return page.getByRole("main", { name: "Approvals" });
}

test("the owner answers queued questions with buttons and notes in one sitting", async ({ page }) => {
  const posts = await approvals(page, [
    { id: "ab-1", repo: "acme/ExampleApp", session_label: "combat-pass", items: [
      item("ai-1", "ab-1", "Keep the red hit flash?", { body: ["It reads well.", "But it is loud."], hands: true,
        images: [{ id: "am-1", alt: "the hit flash" }] }),
      item("ai-2", "ab-1", "What should the boss be called?", { options: [] })] },
    { id: "ab-2", repo: "agents/Vapula", session_label: "codex-3fa2", items: [item("ai-3", "ab-2", "Ship the new badge?")] },
  ]);
  const main = await openProject(page, "acme/ExampleApp");
  const exampleapp = page.getByTestId("inbox-approvals-acme/ExampleApp");
  await expect(exampleapp).toContainText("2 questions");
  const badge = page.getByTestId("inbox-count");
  const initialCount = Number(await badge.textContent());
  await expect(main.getByRole("heading", { level: 1 })).toHaveText("acme/ExampleApp");
  await expect(main.getByTestId("approvals-summary")).toContainText("2 questions need an answer");
  await expect(main.getByTestId("approval-batch")).toContainText("combat-pass · 2 of 2 left");
  await expect(main.getByRole("article", { name: "Ship the new badge?" })).toHaveCount(0);

  const flash = main.getByRole("article", { name: "Keep the red hit flash?" });
  await expect(flash).toContainText("Needs you hands-on");
  await expect(flash).toContainText("But it is loud.");
  await expect(flash.getByRole("button", { name: /Keep/ })).toContainText("Recommended");
  await flash.getByRole("button", { name: "Enlarge: the hit flash" }).click();
  await page.getByRole("dialog", { name: "the hit flash" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // A click on an option is the answer: saved at once, shown as picked.
  await flash.getByRole("button", { name: /Tone down/ }).click();
  await expect(flash.getByRole("button", { name: /Tone down/ })).toHaveAttribute("aria-pressed", "true");
  await expect(flash.getByRole("button", { name: /Keep/ })).toHaveAttribute("aria-pressed", "false");
  expect(posts).toEqual([{ id: "ai-1", body: { answer: "tone" } }]);
  await expect(main.getByTestId("approvals-summary")).toContainText("1 question needs an answer");
  await flash.getByLabel("Note: Keep the red hit flash?").fill("half as bright");
  await flash.getByRole("button", { name: "Save note" }).click();
  await expect(flash.getByRole("status")).toHaveText("Saved");
  expect(posts[1]).toEqual({ id: "ai-1", body: { note: "half as bright" } });
  await flash.getByRole("button", { name: "Clear my answer" }).click();
  await expect(flash.getByRole("button", { name: /Tone down/ })).toHaveAttribute("aria-pressed", "false");
  expect(posts[2]).toEqual({ id: "ai-1", body: { answer: "" } });

  // A question with no options is answered by its note.
  const boss = main.getByRole("article", { name: "What should the boss be called?" });
  await expect(boss.getByRole("button", { name: "Save note" })).toBeDisabled();
  await boss.getByLabel("Note: What should the boss be called?").fill("The Sundered King");
  await boss.getByRole("button", { name: "Save note" }).click();
  await expect(exampleapp).toHaveCount(0);
  await expect(main).toHaveCount(0);
  expect(posts[3]).toEqual({ id: "ai-2", body: { note: "The Sundered King" } });
  await expect(badge).toHaveText(String(initialCount - 2));
  await page.getByTestId("inbox-approvals-agents/Vapula").click();
  await expect(main.getByRole("article", { name: "Ship the new badge?" })).toBeVisible();
  await expect(main.getByTestId("approvals-answered")).toHaveCount(0);
});

test("answered questions fold away, reopen with Change, and lock once the agent acted", async ({ page }) => {
  const posts = await approvals(page, [
    { id: "ab-1", repo: "acme/ExampleApp", session_label: "combat-pass", items: [
      item("ai-1", "ab-1", "Keep the red hit flash?", { answer: "keep", note: "yes", answered_at: 1 }),
      item("ai-2", "ab-1", "Rename the boss?", { answer: "tone", answered_at: 1, acted: "renamed it" })] },
    { id: "ab-2", repo: "acme/ExampleApp", session_label: "second-pass", items: [item("ai-3", "ab-2", "Keep the new music?")] },
    { id: "ab-3", repo: "agents/Vapula", session_label: "badge", items: [
      item("ai-4", "ab-3", "Ship the new badge?", { answer: "keep", answered_at: 1 })] },
  ]);
  const main = await openProject(page, "acme/ExampleApp");
  await expect(page.getByTestId("inbox-approvals-agents/Vapula")).toHaveCount(0);
  await expect(main.getByTestId("approval-card")).toHaveCount(1);
  const answered = main.getByTestId("approvals-answered");
  await answered.getByText("Answered (2)").click();
  await expect(answered).toContainText("Keep the red hit flash? — Keep — yes");
  await expect(answered).toContainText("combat-pass did: renamed it");
  await expect(answered.getByRole("button", { name: "Change answer: Rename the boss?" })).toHaveCount(0);
  await answered.getByRole("button", { name: "Change answer: Keep the red hit flash?" }).click();
  const flash = main.getByRole("article", { name: "Keep the red hit flash?" });
  await expect(flash.getByRole("button", { name: /Keep/ })).toHaveAttribute("aria-pressed", "true");
  await flash.getByRole("button", { name: /Tone down/ }).click();
  await expect(flash.getByRole("button", { name: /Tone down/ })).toHaveAttribute("aria-pressed", "true");
  expect(posts).toEqual([{ id: "ai-1", body: { answer: "tone" } }]);
  await expect(answered).toContainText("Answered (1)");
});

test("a note being typed survives the inbox refreshing", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.clock.install();
  await approvals(page, [{ id: "ab-1", repo: "", session_label: "claude-9c1d",
    items: [item("ai-1", "ab-1", "Keep the red hit flash?")] }]);
  const main = await openProject(page, "");
  await expect(main.getByRole("heading", { name: "No project" })).toBeVisible();
  const note = main.getByLabel("Note: Keep the red hit flash?");
  await note.fill("still thinking");
  const refreshed = page.waitForResponse("**/api/inbox");
  await page.clock.fastForward(11_000);
  await refreshed;
  await expect(note).toHaveValue("still thinking");
  await main.getByRole("button", { name: "Back to Inbox" }).click();
  await expect(page.getByTestId("inbox-approvals-none")).toBeVisible();
});

test("a dismissal can be undone, and dismissing the last question returns to the inbox", async ({ page }) => {
  const posts = await approvals(page, [
    { id: "ab-1", repo: "acme/ExampleApp", session_label: "combat-pass", items: [
      item("ai-1", "ab-1", "Keep the red hit flash?"), item("ai-2", "ab-1", "Rename the boss?")] },
  ]);
  const main = await openProject(page, "acme/ExampleApp");
  await expect(main.getByTestId("approvals-summary")).toContainText("Questions left unanswered for a day expire");
  const flash = main.getByRole("article", { name: "Keep the red hit flash?" });
  await flash.getByRole("button", { name: "Dismiss", exact: true }).click();
  expect(posts).toEqual([{ id: "ai-1", body: { dismissed: true } }]);
  await expect(flash.getByRole("status")).toHaveText("Dismissed. The agent will be told it needs no answer.");
  await expect(main.getByTestId("approvals-summary")).toContainText("1 question needs an answer");
  await expect(flash.getByRole("button", { name: "Dismiss", exact: true })).toHaveCount(0);
  await flash.getByRole("button", { name: "Undo dismiss" }).click();
  expect(posts[1]).toEqual({ id: "ai-1", body: { dismissed: false } });
  await expect(main.getByTestId("approvals-summary")).toContainText("2 questions need an answer");
  // Picking an answer after dismissing also takes the dismissal back.
  await flash.getByRole("button", { name: "Dismiss", exact: true }).click();
  await flash.getByRole("button", { name: /Keep/ }).click();
  await expect(flash.getByRole("status")).toHaveText("Saved");
  await flash.getByRole("button", { name: "Clear my answer" }).click();
  await flash.getByRole("button", { name: "Dismiss", exact: true }).click();
  await main.getByRole("article", { name: "Rename the boss?" }).getByRole("button", { name: "Dismiss", exact: true }).click();
  await expect(main).toHaveCount(0);
  await expect(page.getByTestId("inbox-approvals-acme/ExampleApp")).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Inbox" })).toBeVisible();
});

test("PR URLs in approval body text render as clickable external links", async ({ page }) => {
  await approvals(page, [
    { id: "ab-pr", repo: "example-owner/example-app", session_label: "merge-review", items: [
      item("ai-pr", "ab-pr", "Please review/merge example-owner/example-app#34", {
        hands: true,
        options: [],
        body: [
          "Please review and merge https://gitea.example/example-owner/example-app/pulls/34 (review flagged unverified mechanism(s) for owner check).",
          "Vapula left this pull request open for the owner.",
        ],
      }),
    ] },
  ]);
  const main = await openProject(page, "example-owner/example-app");
  const card = main.getByRole("article", { name: "Please review/merge example-owner/example-app#34" });
  const link = card.getByRole("link", { name: "https://gitea.example/example-owner/example-app/pulls/34" });
  await expect(link).toBeVisible();
  await expect(link).toHaveAttribute("href", "https://gitea.example/example-owner/example-app/pulls/34");
  await expect(link).toHaveAttribute("target", "_blank");
  await expect(link).toHaveAttribute("rel", "noopener noreferrer");
});
