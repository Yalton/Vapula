import type { Locator } from "@playwright/test";

// contrastWithPage is the WCAG contrast ratio between the element's text colour
// and the first opaque background behind it.
export async function contrastWithPage(el: Locator): Promise<number> {
  return el.evaluate((node) => {
    // Computed colours may be oklch(); a canvas pixel turns any CSS colour into RGBA.
    const ctx = document.createElement("canvas").getContext("2d")!;
    const rgb = (c: string) => {
      ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = c; ctx.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b, a / 255];
    };
    const lum = ([r, g, b]: number[]) => {
      const f = (v: number) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    let bg = [255, 255, 255];
    for (let n: Element | null = node as Element; n; n = n.parentElement) {
      const c = rgb(getComputedStyle(n).backgroundColor);
      if (c[3] > 0.9) { bg = c.slice(0, 3); break; }
    }
    const a = lum(rgb(getComputedStyle(node as Element).color)), b = lum(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  });
}
