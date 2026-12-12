import { defineConfig } from "@playwright/test";

// The webServer builds and runs the real Go server (go/cmd/vapulad) serving ./dist,
// seeded by go/cmd/vapula-uiseed. Scratch state lives under VAPULA_UI_TEST_ROOT
// (default /tmp/claude-<uid>/fm-<port>-<checkout hash>, so worktrees never share
// it) and it listens on VAPULA_UI_TEST_PORT (default 8899); see
// scripts/playwright-backend.py and scripts/scratch_root.py. Needs Go on PATH.
const port = Number(process.env.VAPULA_UI_TEST_PORT || 8899);
export default defineConfig({
  testDir: "./tests",
  // One worker: every spec file shares the one backend, and some change state (agent order) the others read.
  workers: 1,
  // Dark is the app's default look and what the specs assert; theme.spec.ts emulates light itself.
  use: { baseURL: `http://localhost:${port}`, colorScheme: "dark" },
  webServer: {
    command: "python3 scripts/playwright-backend.py",
    port,
    env: { VAPULA_UI_TEST_PORT: String(port) },
    reuseExistingServer: false,
    timeout: 180_000,  // the first run builds vapulad
  },
});
