import { defineConfig } from "@playwright/test";

// The webServer runs the real Python backend serving ./dist. Scratch state lives
// under /tmp/claude-1000/fm-task12 (see scripts/playwright-backend.py).
export default defineConfig({
  testDir: "./tests",
  use: { baseURL: "http://localhost:8899" },
  webServer: {
    command: "python3 scripts/playwright-backend.py",
    port: 8899,
    reuseExistingServer: false,
    timeout: 30_000,
  },
});
