import { defineConfig } from "@playwright/test";
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  use: {
    baseURL: "http://127.0.0.1:8877",
    viewport: { width: 1440, height: 900 },
  },
  webServer: [
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --selection --confirmed --layered --port 8885",
      cwd: "../..",
      url: "http://127.0.0.1:8885/api/health",
      reuseExistingServer: false,
      timeout: 120000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --confirmed --port 8884",
      cwd: "../..",
      url: "http://127.0.0.1:8884/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --confirmed --port 8883",
      cwd: "../..",
      url: "http://127.0.0.1:8883/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --selection --port 8882",
      cwd: "../..",
      url: "http://127.0.0.1:8882/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --tagger --port 8881",
      cwd: "../..",
      url: "http://127.0.0.1:8881/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --tagger --port 8880",
      cwd: "../..",
      url: "http://127.0.0.1:8880/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --vision --sealed-execution --port 8879",
      cwd: "../..",
      url: "http://127.0.0.1:8879/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command: "uv run --no-sync python scripts/e2e_server.py",
      cwd: "../..",
      url: "http://127.0.0.1:8877/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
    {
      command:
        "uv run --no-sync python scripts/e2e_server.py --vision --port 8878",
      cwd: "../..",
      url: "http://127.0.0.1:8878/api/health",
      reuseExistingServer: false,
      timeout: 30000,
    },
  ],
});
