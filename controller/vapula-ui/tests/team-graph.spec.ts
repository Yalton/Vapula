import { expect, test, type Locator, type Page } from "./fixtures";
import type { Contact } from "../src/api";
import { contactFor } from "../src/timeline";

// The seeded "Ship the launcher" job (scripts/playwright-backend.py): two chains,
// Asset loader -> Save system -> Level select..., and Input mapping -> Controller support.
const LONG_TITLE = "Level select screen with keyboard and gamepad navigation for every world";
const TEAM = { lead: "frontier", builders: ["local"], piece_reviewer: "local", final_reviewer: "frontier", max_parallel: 1 };

/** Signs in on the first call of a test; later calls stay on the page and only switch jobs. */
async function openJob(page: Page, name: RegExp) {
  const projectsBtn = page.getByRole("button", { name: "Projects" });
  if (!page.url().startsWith("http")) {
    await page.goto("/");
    await page.getByLabel("Password").fill("pw");
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(projectsBtn).toBeVisible();
    expect(await page.evaluate(async (team) => {
      const { settings } = await (await fetch("/api/settings")).json();
      return (await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ settings: { ...settings, team }, version: settings.version }) })).status;
    }, TEAM)).toBe(200);
  }
  await projectsBtn.click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
  return page.getByRole("group", { name: "Pieces" });
}

async function agentNames(page: Page): Promise<Record<string, string>> {
  return page.evaluate(async () => Object.fromEntries(
    ((await (await fetch("/api/contacts")).json()) as { id: string; name: string }[]).map((c) => [c.id, c.name])));
}

const piece = (graph: Locator, id: string) => graph.locator(`[data-piece-id="${id}"]`);
async function edgePairs(graph: Locator) {
  return (await graph.getByTestId("piece-edge").evaluateAll((paths) =>
    paths.map((p) => `${p.getAttribute("data-from")}->${p.getAttribute("data-to")}`))).sort();
}
async function highlights(graph: Locator) {
  return Object.fromEntries(await graph.getByTestId("piece-edge").evaluateAll((paths) =>
    paths.map((p) => [`${p.getAttribute("data-from")}->${p.getAttribute("data-to")}`, p.getAttribute("data-highlight")])));
}

test("every piece names its agent with their picture, never the provider tier", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  const name = await agentNames(page);
  // Builders by piece; Save system is in review, so its recorded reviewer (local) is on it. Asset loader's
  // builder id is a deleted agent's, so it names the agent its builder attempt recorded (local).
  for (const [id, agent] of [["l1", "local"], ["l2", "local"], ["l3", "local"], ["l4", "codex"], ["l5", "local"]]) {
    const box = piece(graph, id);
    await expect(box, id).toContainText(name[agent]);
    await expect(box.getByRole("img", { name: `${name[agent]} avatar` }), id).toBeVisible();
    await expect(box, id).not.toContainText(/\b(local|codex|frontier|retired)\b/);
  }
  await expect(piece(graph, "l2")).toContainText("reviewer");
  await expect(piece(graph, "l4")).toContainText("builder");
  const final = graph.getByTestId("final-review-node");
  await expect(final.getByRole("img", { name: `${name.frontier} avatar` })).toBeVisible();
});

test("an agent id resolves to that agent, and a missing one only to the one live agent on its tier", () => {
  const forge = { id: "local", name: "Forge", tier: "local", provider: null, modes: [] } as Contact;
  const atlas = { id: "atlas", name: "Atlas", tier: "local", provider: null, modes: [] } as Contact;
  const gone = { id: "old", name: "Old", tier: "frontier", provider: "claude", modes: [], archived: true } as Contact;
  const clio = { id: "clio", name: "Clio", tier: "frontier", provider: "claude", modes: [] } as Contact;
  expect(contactFor([atlas, forge], "local")).toBe(forge);  // a real id wins over any tier match
  expect(contactFor([atlas, { ...forge, id: "forge" }], "local")).toBe("local");  // two on the tier: say which is unknown
  expect(contactFor([atlas], "local")).toBe(atlas);  // the one live agent on that tier
  expect(contactFor([gone], "frontier")).toBe("frontier");  // never an archived agent
  expect(contactFor([gone, clio], "claude")).toBe("claude");  // a provider is not a tier
  expect(contactFor([forge], "ghost")).toBe("ghost");
  expect(contactFor([forge], "")).toBe("");
});

test("a long title wraps to three lines and the tooltip has all of it", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  const title = piece(graph, "l3").locator(".piece-title");
  await expect(title).toHaveAttribute("title", LONG_TITLE);
  const lines = await title.evaluate((t) => t.getBoundingClientRect().height / parseFloat(getComputedStyle(t).lineHeight));
  expect(Math.round(lines)).toBe(3);
});

test("dependency arrows join the pieces they connect", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  expect(await edgePairs(graph)).toEqual([
    "@lead->l1", "@lead->l4", "l1->l2", "l2->l3", "l3->@final", "l4->l5", "l5->@final"]);
  await expect(piece(graph, "l2")).toContainText("after: Asset loader");
  await expect(piece(graph, "l3")).toContainText("after: Save system");
  await expect(piece(graph, "l5")).toContainText("after: Input mapping");
  // The two chains start side by side.
  await expect(piece(graph, "l1")).toContainText("in parallel");
  await expect(piece(graph, "l4")).toContainText("in parallel");
  await expect(piece(graph, "l1")).not.toContainText("after:");
});

test("arrows go around the boxes they do not connect", async ({ page }) => {
  for (const job of [/Ship the launcher/, /Build the whole game/, /Untangle the loop/, /Wire every system/, /Join the three roots/]) {
    const graph = await openJob(page, job);
    const crossings = await graph.evaluate((g) => {
      const origin = g.querySelector("svg")!.getBoundingClientRect();
      const boxes = [...g.querySelectorAll<HTMLElement>("[data-piece-id], [data-testid=final-review-node], .piece-lead")]
        .map((b) => { const r = b.getBoundingClientRect();
          return { id: b.dataset.pieceId ?? (b.classList.contains("piece-lead") ? "lead" : "final"),
                   x0: r.left - origin.left + 2, y0: r.top - origin.top + 2, x1: r.right - origin.left - 2, y1: r.bottom - origin.top - 2 }; });
      type Point = [number, number];
      type Curve = [Point, Point, Point];
      // Every piece of a path as a quadratic Bezier (a straight piece gets its control point halfway along), so one
      // exact test covers both. Each coordinate is a quadratic in t, so the times the piece meets the four sides of a
      // box split it into spans lying wholly inside or wholly outside the box, and each span's middle says which.
      const curves = (p: SVGPathElement): Curve[] => {
        const d = p.getAttribute("d")!;
        const result: Curve[] = [];
        let at: Point | null = null;
        for (const [, command, args] of d.matchAll(/([A-Za-z])([^A-Za-z]*)/g)) {
          const n = [...args.matchAll(/-?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?/gi)].map((m) => Number(m[0]));
          const want = ({ M: 2, L: 2, Q: 4 } as Record<string, number>)[command];
          // Any other command would slip past this check, so it fails loudly instead.
          if (want !== n.length || (command !== "M" && !at)) throw new Error(`unexpected "${command}${args}" in ${d}`);
          const end: Point = [n[want - 2], n[want - 1]];
          if (command === "L") result.push([at!, [(at![0] + end[0]) / 2, (at![1] + end[1]) / 2], end]);
          if (command === "Q") result.push([at!, [n[0], n[1]], end]);
          at = end;
        }
        // The parsed path ends where the browser's does, so nothing in d was misread.
        const last = p.getPointAtLength(p.getTotalLength());
        if (!at || Math.hypot(last.x - at[0], last.y - at[1]) > 0.5) throw new Error(`misread ${d}`);
        return result;
      };
      const crosses = ([p0, p1, p2]: Curve, b: (typeof boxes)[number]) => {
        const along = (t: number, k: 0 | 1) => (1 - t) ** 2 * p0[k] + 2 * (1 - t) * t * p1[k] + t * t * p2[k];
        const times = [0, 1];
        for (const [k, side] of [[0, b.x0], [0, b.x1], [1, b.y0], [1, b.y1]] as [0 | 1, number][]) {
          const qa = p0[k] - 2 * p1[k] + p2[k], qb = 2 * (p1[k] - p0[k]), qc = p0[k] - side;
          if (Math.abs(qa) < 1e-9) { if (Math.abs(qb) > 1e-9) times.push(-qc / qb); continue; }
          const disc = qb * qb - 4 * qa * qc;
          if (disc >= 0) times.push((-qb - Math.sqrt(disc)) / (2 * qa), (-qb + Math.sqrt(disc)) / (2 * qa));
        }
        const sorted = times.filter((t) => t >= 0 && t <= 1).sort((s, t) => s - t);
        for (let i = 0; i + 1 < sorted.length; i++) {
          const mid = (sorted[i] + sorted[i + 1]) / 2, x = along(mid, 0), y = along(mid, 1);
          if (x > b.x0 && x < b.x1 && y > b.y0 && y < b.y1) return true;
        }
        return false;
      };
      const hits: string[] = [];
      for (const p of g.querySelectorAll<SVGPathElement>("[data-testid=piece-edge]"))
        for (const curve of curves(p)) for (const b of boxes) if (crosses(curve, b))
          hits.push(`${p.dataset.from}->${p.dataset.to} through ${b.id}`);
      return [...new Set(hits)];
    });
    expect(crossings, String(job)).toEqual([]);
  }
});

test("no two arrows run along the same line", async ({ page }) => {
  for (const job of [/Ship the launcher/, /Build the whole game/, /Untangle the loop/, /Wire every system/, /Join the three roots/]) {
    const graph = await openJob(page, job);
    const shared = await graph.evaluate((g) => {
      const paths = [...g.querySelectorAll<SVGPathElement>("[data-testid=piece-edge]")];
      type Segment = { axis: "h" | "v"; fixed: number; lo: number; hi: number };
      const straight = (path: SVGPathElement): Segment[] => {
        const result: Segment[] = [];
        let previous: [number, number] | null = null;
        for (const command of path.getAttribute("d")!.matchAll(/([MLQ])([^MLQ]+)/g)) {
          const values = [...command[2].matchAll(/-?\d+(?:\.\d+)?/g)].map((m) => Number(m[0]));
          const next: [number, number] = [values.at(-2)!, values.at(-1)!];
          if (command[1] === "L" && previous) {
            if (previous[0] === next[0]) result.push({ axis: "v", fixed: next[0], lo: Math.min(previous[1], next[1]), hi: Math.max(previous[1], next[1]) });
            if (previous[1] === next[1]) result.push({ axis: "h", fixed: next[1], lo: Math.min(previous[0], next[0]), hi: Math.max(previous[0], next[0]) });
          }
          previous = next;
        }
        return result;
      };
      const routes = paths.map((p) => straight(p));
      const found: string[] = [];
      for (let i = 0; i < paths.length; i++) for (let j = i + 1; j < paths.length; j++)
        for (const a of routes[i]) for (const b of routes[j]) {
          if (a.axis !== b.axis || Math.abs(a.fixed - b.fixed) >= 1.5) continue;
          const overlap = Math.min(a.hi, b.hi) - Math.max(a.lo, b.lo);
          if (overlap >= 6) found.push(`${paths[i].dataset.from}->${paths[i].dataset.to} on ${paths[j].dataset.from}->${paths[j].dataset.to} for ${overlap}px`);
        }
      return found;
    });
    expect(shared, String(job)).toEqual([]);
  }
});

test("dense valid dependencies keep adjacent arrow strokes separate", async ({ page }) => {
  const graph = await openJob(page, /Wire every system/);
  await expect(graph.getByTestId("piece-edge")).toHaveCount(68);
  const longest = await graph.evaluate((g) => {
    const edge = (from: string, to: string) => g.querySelector<SVGPathElement>(
      `[data-testid="piece-edge"][data-from="${from}"][data-to="${to}"]`)!;
    const a = edge("p4", "p7"), b = edge("p4", "p8");
    let run = 0, longest = 0;
    for (let at = 0, len = a.getTotalLength(); at <= len; at += 1) {
      const { x, y } = a.getPointAtLength(at);
      run = b.isPointInStroke(new DOMPoint(x, y)) ? run + 1 : 0;
      longest = Math.max(longest, run);
    }
    return longest;
  });
  expect(longest).toBeLessThan(6);
});

test("a cycle in the plan still draws both arrows between its pieces", async ({ page }) => {
  const graph = await openJob(page, /Untangle the loop/);
  expect(await edgePairs(graph)).toEqual(["@lead->c1", "c1->@final", "c2->c3", "c3->c2"]);
});

test("a piece's button tells assistive tech who is on it and what it waits for", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  const name = await agentNames(page);
  await expect(graph.locator('[data-piece-id="l2"] [role="button"]'))
    .toHaveAccessibleName(new RegExp(`Save system, reviewing.*${name.local} reviewer.*after: Asset loader`));
  await expect(graph.locator('[data-piece-id="l4"] [role="button"]'))
    .toHaveAccessibleName(new RegExp(`Input mapping, building.*${name.codex} builder.*in parallel`));
});

test("the keyboard-focused piece stays lit when the pointer passes over another and leaves", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  await graph.getByRole("button", { name: "Save system, reviewing" }).focus();
  await piece(graph, "l4").hover();
  expect((await highlights(graph))["l4->l5"]).toBe("on");  // the pointer wins while it is there
  await page.mouse.move(0, 0);
  expect(await highlights(graph)).toMatchObject({ "l1->l2": "on", "l2->l3": "on", "l4->l5": "dim" });
});

test("hovering or choosing a piece lights its own arrows and dims the rest", async ({ page }) => {
  const graph = await openJob(page, /Ship the launcher/);
  await page.mouse.move(0, 0);  // opening the job can leave the pointer over a piece
  expect(Object.values(await highlights(graph)).every((h) => h === "none")).toBe(true);
  await piece(graph, "l2").hover();
  expect(await highlights(graph)).toEqual({ "l1->l2": "on", "l2->l3": "on", "l3->@final": "dim", "l4->l5": "dim",
    "l5->@final": "dim", "@lead->l1": "dim", "@lead->l4": "dim" });
  await expect(piece(graph, "l4")).toHaveAttribute("data-dim", "true");
  await expect(piece(graph, "l1")).toHaveAttribute("data-dim", "false");
  await expect(piece(graph, "l3")).toHaveAttribute("data-dim", "false");

  await graph.getByRole("button", { name: /^Input mapping/ }).click();
  await page.mouse.move(0, 0);  // the choice holds once the pointer leaves
  expect(await highlights(graph)).toEqual({ "l1->l2": "dim", "l2->l3": "dim", "l3->@final": "dim", "l4->l5": "on",
    "l5->@final": "dim", "@lead->l1": "dim", "@lead->l4": "on" });
  await expect(piece(graph, "l2")).toHaveAttribute("data-dim", "true");
  await page.keyboard.press("Escape");
  // Unchosen, but the clicked piece still has the keyboard focus, so its arrows stay lit until it loses it.
  expect((await highlights(graph))["l4->l5"]).toBe("on");
  await graph.getByRole("button", { name: /^Input mapping/ }).blur();
  expect(Object.values(await highlights(graph)).every((h) => h === "none")).toBe(true);
});

test("one piece, and twelve, lay out without overlapping", async ({ page }) => {
  let graph = await openJob(page, /Fix the one bug/);
  await expect(graph.locator("[data-piece-id]")).toHaveCount(1);
  // Its piece's id is "final": it still joins the lead and the final review, as its own node.
  expect(await edgePairs(graph)).toEqual(["@lead->final", "final->@final"]);
  await expect(piece(graph, "final")).not.toContainText("in parallel");
  // No builder: say so rather than leave the name blank.
  await expect(piece(graph, "final")).toContainText("unassigned");
  await expect(piece(graph, "final").getByRole("img")).toHaveCount(0);

  graph = await openJob(page, /Build the whole game/);
  await expect(graph.locator("[data-piece-id]")).toHaveCount(12);
  // Six roots from the lead, eight piece-to-piece arrows, five leaves into the final review.
  await expect(graph.getByTestId("piece-edge")).toHaveCount(19);
  const rects = await graph.locator("[data-piece-id]").evaluateAll((els) => els.map((e) => {
    const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; }));
  for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++) {
    const [a, b] = [rects[i], rects[j]];
    expect(a[2] <= b[0] || b[2] <= a[0] || a[3] <= b[1] || b[3] <= a[1], `${i} and ${j} overlap`).toBe(true);
  }
});

test("the graph fills most of the available height at tall and short viewports", async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 1200 });
  let graph = await openJob(page, /Build the whole game/);
  expect((await graph.boundingBox())!.height).toBeGreaterThan(1200 * 0.55);
  await page.setViewportSize({ width: 1600, height: 600 });
  graph = await openJob(page, /Build the whole game/);
  expect((await graph.boundingBox())!.height).toBeGreaterThan(600 * 0.55);
});
