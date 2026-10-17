import { defineConfig } from "@playwright/test";

// The webServer runs the real Python backend serving ./dist. Scratch state lives
// under MESSENGER_UI_TEST_ROOT (default /tmp/claude-<uid>/fm-<port>-<checkout hash>,
// so worktrees never share it) and it listens on MESSENGER_UI_TEST_PORT (default
// 8899); see scripts/playwright-backend.py and scripts/scratch_root.py.
const port = Number(process.env.MESSENGER_UI_TEST_PORT || 8899);
export default defineConfig({
  testDir: "./tests",
  // One worker: every spec file shares the one backend, and some change state (agent order) the others read.
  workers: 1,
  // Dark is the app's default look and what the specs assert; theme.spec.ts emulates light itself.
  use: { baseURL: `http://localhost:${port}`, colorScheme: "dark" },
  webServer: {
    command: "python3 scripts/playwright-backend.py",
    port,
    env: { MESSENGER_UI_TEST_PORT: String(port) },
    reuseExistingServer: false,
    timeout: 30_000,
  },
});
