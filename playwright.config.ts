/** Run isolated browser fixtures serially at kiosk dimensions, retaining traces for failed assertions. */
import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests/browser',
  workers: 1,
  retries: 0,
  timeout: 30_000,
  use: { trace: 'retain-on-failure', viewport: { width: 1024, height: 600 } },
});
