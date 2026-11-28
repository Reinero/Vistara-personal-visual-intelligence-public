import { defineConfig } from "@playwright/test";
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  testMatch: "layered-*.spec.ts",
  use: { viewport: { width: 1440, height: 900 } },
  webServer: {
    command:
      "uv run --no-sync python scripts/e2e_server.py --selection --confirmed --layered --port 8885",
    cwd: "../..",
    url: "http://127.0.0.1:8885/api/health",
    timeout: 120000,
    reuseExistingServer: false,
  },
});
