import { expect, fetchFromNode, test, type Page } from "./fixtures";

// The app follows prefers-color-scheme: dark keeps its tokens, light swaps them (src/index.css).

type Rgb = [number, number, number];
const rgb = (css: string): Rgb => {
  const parts = css.match(/[\d.]+/g)!.map(Number);
  return [parts[0], parts[1], parts[2]];
};
// WCAG relative luminance and contrast ratio.
const luminance = ([r, g, b]: Rgb) => {
  const lin = (c: number) => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
};
const contrast = (a: string, b: string) => {
  const [hi, lo] = [luminance(rgb(a)), luminance(rgb(b))].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

/** Computed colours of the shell, a muted sidebar line, a state pill and a piece box, on a team job. */
async function look(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Projects" }).click();
  await page.getByRole("tab", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Add co-op mode/ }).click();
  await expect(page.getByTestId("task-map")).toBeVisible();
  return page.evaluate(() => {
    // Tailwind's own palette computes as oklch(); a canvas pixel turns any colour into sRGB.
    const pixel = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
    const srgb = (css: string) => {
      pixel.clearRect(0, 0, 1, 1); pixel.fillStyle = css; pixel.fillRect(0, 0, 1, 1);
      const [r, g, b] = pixel.getImageData(0, 0, 1, 1).data;
      return `rgb(${r}, ${g}, ${b})`;
    };
    const computed = (el: Element | null) => getComputedStyle(el!);
    const style = (el: Element | null) => ({ backgroundColor: srgb(computed(el).backgroundColor), color: srgb(computed(el).color) });
    const muted = document.querySelector("nav .text-slate-400, .text-slate-400");
    const pill = document.querySelector("[data-testid=state]");
    const box = document.querySelector(".piece-box");
    const title = box?.querySelector(".piece-title") ?? null;
    return {
      body: style(document.body).backgroundColor, ink: style(document.body).color,
      shell: style(document.querySelector(".messenger-shell")).backgroundColor,
      main: style(document.querySelector("main")).backgroundColor, muted: style(muted).color,
      pill: style(pill).backgroundColor, pillInk: style(pill).color,
      box: style(box).backgroundColor, boxInk: style(title).color,
    };
  });
}

test("light colour scheme swaps the shell, timeline and piece graph tokens, and stays readable", async ({ browser }) => {
  const dark = await browser.newPage({ colorScheme: "dark" });
  const light = await browser.newPage({ colorScheme: "light" });
  for (const page of [dark, light]) await fetchFromNode(page.context());
  const [d, l] = [await look(dark), await look(light)];
  // Dark is the app as it always was.
  expect(d.body).toBe("rgb(11, 16, 32)");
  expect(d.ink).toBe("rgb(232, 237, 248)");
  for (const key of Object.keys(d) as (keyof typeof d)[]) expect(l[key], key).not.toBe(d[key]);
  // Light surfaces are light, and text on them meets WCAG AA (4.5:1) or better.
  expect(luminance(rgb(l.body))).toBeGreaterThan(0.8);
  expect(luminance(rgb(l.main))).toBeGreaterThan(0.8);
  for (const theme of [d, l]) {
    expect(contrast(theme.ink, theme.body)).toBeGreaterThan(7);
    expect(contrast(theme.muted, theme.shell)).toBeGreaterThan(4.5);
    expect(contrast(theme.pillInk, theme.pill)).toBeGreaterThan(4.5);
    expect(contrast(theme.boxInk, theme.box)).toBeGreaterThan(4.5);
  }
  await dark.close();
  await light.close();
});
