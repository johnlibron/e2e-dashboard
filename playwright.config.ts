import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './example/tests',
  reporter: [['list'], ['html', { open: 'never' }], ['./src/reporter.ts']],
  use: { ...devices['Desktop Chrome'], baseURL: 'http://demo.local', trace: 'retain-on-failure' },
  projects: [{ name: 'demo' }],
});
