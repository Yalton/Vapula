import { test as base, type BrowserContext } from "@playwright/test";

export * from "@playwright/test";

/**
 * Send the browser's requests to the backend from Playwright's Node side instead of Chromium's network stack.
 *
 * Chromium on Linux watches the host's network interfaces, and when an address appears (each Docker
 * container start adds a veth with an IPv6 link-local address) it fails every request still connecting
 * with net::ERR_NETWORK_CHANGED, even to localhost. On a host where other work starts containers all
 * the time, that dropped a random page's script, or one API call the app quietly ignores, in about one
 * full run in three: a different test failed each time. Node's fetch does not watch interfaces.
 *
 * Event streams stay in the browser: a fetched response must end before it can be handed back, and
 * EventSource reconnects by itself anyway. A page's own page.route handlers still run first.
 */
export async function fetchFromNode(context: BrowserContext) {
  await context.route("**/*", async (route) => {
    if (new URL(route.request().url()).pathname.endsWith("/stream")) return route.fallback();
    let response;
    try {
      // A redirect goes back to the browser, which asks again for the new URL.
      response = await route.fetch({ maxRedirects: 0 });
    } catch {
      return route.abort().catch(() => {});  // backend gone or page closed: the browser sees a failure as before
    }
    await route.fulfill({ response }).catch(() => {});  // the page closed meanwhile
  });
}

/** Every spec's page and context fetch from Node; a page from browser.newPage() needs fetchFromNode itself. */
export const test = base.extend({
  context: async ({ context }, run) => {
    await fetchFromNode(context);
    await run(context);
  },
});
