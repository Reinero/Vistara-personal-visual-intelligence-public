import { defineConfig } from "@playwright/test";
export default defineConfig({
  testDir: "./resource-tests",
  workers: 1,
  timeout: 300000,
  use: {
    baseURL: "http://127.0.0.1:8890",
    viewport: { width: 1440, height: 900 },
  },
  webServer: {
    command: "uv run --no-sync python scripts/browse_resource_server.py",
    cwd: "../..",
    url: "http://127.0.0.1:8890/api/health",
    timeout: 120000,
    reuseExistingServer: false,
  },
});
