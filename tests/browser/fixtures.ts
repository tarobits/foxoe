import { test as base, expect } from '@playwright/test';
import { spawn, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { resolve, join } from 'node:path';

export { expect };
export const HOME = 'http://127.0.0.1:8765/';
export const ADMIN = 'https://127.0.0.1:8767/';
export const test = base.extend<{ runtime: { directory: string; restart: () => Promise<void> } }>({
  runtime: [async ({}, use) => {
    const directory = await mkdtemp(join(tmpdir(), 'foxoe-browser-'));
    let child: ChildProcess | undefined;
    async function stop() {
      if (child && child.exitCode === null) {
        const exited = once(child, 'exit');
        child.kill('SIGTERM');
        const timeout = setTimeout(() => child?.kill('SIGKILL'), 10_000);
        try { await exited; } finally { clearTimeout(timeout); }
      }
    }
    async function start() {
      child = spawn(resolve('.venv/bin/python'), ['tests/browser_server.py'], {
        cwd: resolve('.'), env: { ...process.env, FOXOE_TEST_DATA_DIR: directory, PYTHONDONTWRITEBYTECODE: '1' },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      let output = '';
      child.stdout?.on('data', value => { output += value; });
      child.stderr?.on('data', value => { output += value; });
      await expect.poll(async () => {
        if (child?.exitCode !== null) throw new Error(output);
        // Verify this process, not an unrelated existing service on the port.
        return fetch(HOME + 'api/health').then(r => r.json()).then(v => v.pid === child?.pid).catch(() => false);
      }).toBe(true);
    }
    try { await start(); await use({ directory, restart: async () => { await stop(); await start(); } }); }
    finally { await stop(); await rm(directory, { recursive: true, force: true }); }
  }, { auto: true }],
  baseURL: HOME,
  ignoreHTTPSErrors: true,
});
