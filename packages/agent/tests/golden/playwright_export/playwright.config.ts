import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: "./tests",
  // Flaky tests quarantined by the Argus flake filter stay on disk but never run.
  testIgnore: '**/quarantine/**',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 2 : undefined,
  reporter: process.env.CI
    ? [['blob'], ['list']]
    : [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL: process.env.BASE_URL || "http://localhost:3101",
    ignoreHTTPSErrors: process.env.ARGUS_IGNORE_HTTPS_ERRORS === '1',
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
