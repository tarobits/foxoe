import { chromium } from '@playwright/test';
import { cp, readFile, writeFile, appendFile, readdir, realpath } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { join, resolve } from 'node:path';
import { test, expect, HOME } from './fixtures';

test('real Chromium extension pairs, selects a kiosk tab, reconnects and reloads a matching update', async ({ runtime, request }) => {
  test.setTimeout(60_000);
  await cp(resolve('extension'), join(runtime.directory, 'extension'), { recursive: true });
  const extension = await realpath(join(runtime.directory, 'extension'));
  const context = await chromium.launchPersistentContext(join(runtime.directory, 'profile'), {
    channel: 'chromium', headless: true,
    ignoreDefaultArgs: ['--disable-extensions'],
    args: [`--load-extension=${extension}`],
  });
  try {
    let worker = context.serviceWorkers()[0] || await context.waitForEvent('serviceworker');
    const id = new URL(worker.url()).hostname;
    // Match the documented unpacked-extension installation, including Developer mode.
    const manager = await context.newPage();
    await manager.goto('chrome://extensions');
    const developerMode = manager.locator('#devMode');
    if (await developerMode.getAttribute('aria-pressed') !== 'true') await developerMode.click();
    await expect(developerMode).toHaveAttribute('aria-pressed', 'true');
    await manager.close();
    const home = await context.newPage();
    await home.goto(HOME);
    const options = await context.newPage();
    await options.goto(`chrome-extension://${id}/options.html`);
    const token = (await readFile(join(runtime.directory, 'bridge-token'), 'utf8')).trim();
    await options.locator('#token').fill(token);
    await options.locator('button[type=submit]').click();
    await expect.poll(async () => (await (await request.get(HOME + 'api/state')).json()).connected).toBe(true);
    await home.bringToFront();
    await expect.poll(async () => worker.evaluate(async () => {
      const api = (globalThis as any).chrome;
      const state = await api.storage.session.get('kioskTab');
      return state.kioskTab ? (await api.tabs.get(state.kioskTab)).url : null;
    })).toBe(HOME);
    const selected = await worker.evaluate(async () => (await (globalThis as any).chrome.storage.session.get('kioskTab')).kioskTab);
    await runtime.restart();
    await options.bringToFront();
    await options.locator('button[type=submit]').click();
    await expect.poll(async () => (await (await request.get(HOME + 'api/state')).json()).connected).toBe(true);

    // Emulate the updater publishing a complete new extension to its stable path.
    await appendFile(join(extension, 'options.css'), '\n/* next release fixture */\n');
    const digest = createHash('sha256');
    async function fingerprint(relative = '') {
      for (const entry of (await readdir(join(extension, relative), { withFileTypes: true })).sort((a, b) => a.name.localeCompare(b.name))) {
        const name = relative + entry.name;
        if (['build.js', 'build.json', 'build-content.js'].includes(name)) continue;
        if (entry.isDirectory()) await fingerprint(name + '/');
        else { digest.update(name + '\0'); digest.update(await readFile(join(extension, name))); }
      }
    }
    await fingerprint();
    const build = digest.digest('hex');
    await writeFile(join(extension, 'build.json'), JSON.stringify({ build }));
    await writeFile(join(extension, 'build.js'), `export const BUILD = "${build}";\n`);
    await writeFile(join(extension, 'build-content.js'), `globalThis.__foxoeBuild = "${build}";\n`);
    await writeFile(join(runtime.directory, 'advertised-build'), build);
    const reloaded = context.waitForEvent('serviceworker', { timeout: 15_000 });
    await options.locator('button[type=submit]').click();
    worker = await reloaded;
    await expect.poll(async () => worker.evaluate(async () => {
      const api = (globalThis as any).chrome;
      return (await fetch(api.runtime.getURL('build.json'))).json();
    })).toEqual({ build });
    await expect.poll(async () => worker.evaluate(async () => (await (globalThis as any).chrome.storage.session.get('kioskTab')).kioskTab)).toBe(selected);
    await expect.poll(async () => (await (await request.get(HOME + 'api/state')).json()).connected).toBe(true);
    expect(home.url()).toBe(HOME);
  } finally { await context.close(); }
});
