import { defineConfig } from "@playwright/test";

// The webServer runs the real Python backend serving ./dist. Scratch state lives
// under MESSENGER_UI_TEST_ROOT (default /tmp/claude-1000/fm-task12) and it listens
// on MESSENGER_UI_TEST_PORT (default 8899); see scripts/playwright-backend.py.
const port = Number(process.env.MESSENGER_UI_TEST_PORT || 8899);
export default defineConfig({
  testDir: "./tests",
  use: { baseURL: `http://localhost:${port}` },
  webServer: {
    command: "python3 scripts/playwright-backend.py",
    port,
    env: { MESSENGER_UI_TEST_PORT: String(port) },
    reuseExistingServer: false,
    timeout: 30_000,
  },
});
