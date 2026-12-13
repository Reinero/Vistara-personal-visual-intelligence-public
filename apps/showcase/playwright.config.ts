const internal = process.env.SHOWCASE_MODE === "internal";
import { defineConfig } from "@playwright/test";
export default defineConfig({
  testMatch: "**/*.spec.ts",
  workers: 1,
  timeout: 45000,
  use: {
    baseURL:
      "http://127.0.0.1:4187/Vistara-personal-visual-intelligence-public/",
    launchOptions: { channel: "chrome" },
    reducedMotion: "reduce",
  },
  webServer: {
    command:
      "node node_modules/vite/bin/vite.js preview --mode " +
      (internal ? "internal" : "public") +
      " --port 4187 --host 127.0.0.1 --strictPort --base=/Vistara-personal-visual-intelligence-public/",
    port: 4187,
  },
  outputDir: "test-results/run",
  reporter: [
    ["list"],
    [
      "json",
      {
        outputFile:
          "test-results/" + (internal ? "internal" : "public") + ".json",
      },
    ],
  ],
});
