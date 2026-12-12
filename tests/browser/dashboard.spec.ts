import { test, expect, HOME, ADMIN } from './fixtures';

test('settings persist, cancellation discards edits, conflicts preserve the newer configuration', async ({ page, request, runtime }) => {
  await page.goto(HOME);
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'System', exact: true }).click();
  await page.getByLabel('Title', { exact: true }).fill('Saved kiosk');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Saved kiosk' })).toBeVisible();
  await runtime.restart();
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Saved kiosk' })).toBeVisible();
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'System', exact: true }).click();
  await page.getByLabel('Title', { exact: true }).fill('Discarded title');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Saved kiosk' })).toBeVisible();
  await page.getByRole('button', { name: 'Edit dashboard' }).click();
  const config = await (await request.get(HOME + 'api/config')).json();
  const result = await request.put(HOME + 'api/config', { data: { ...config, title: 'Other editor' }, headers: { Origin: HOME.slice(0, -1) } });
  expect(result.ok()).toBeTruthy();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Settings changed in another window');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Other editor' })).toBeVisible();
});

test('widget dialog validates collisions and closes through both cancel and save', async ({ page }) => {
  await page.goto(HOME);
  await page.getByRole('button', { name: 'Edit dashboard' }).click();
  await page.getByRole('button', { name: 'Add widget', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await dialog.getByLabel('Title', { exact: true }).fill('Test widget');
  await dialog.getByLabel('Column', { exact: true }).fill('1');
  await dialog.getByLabel('Row', { exact: true }).fill('1');
  await dialog.getByRole('button', { name: 'Done' }).click();
  await expect(dialog.getByRole('alert')).toContainText('overlaps');
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(dialog).not.toBeVisible();
  await page.getByRole('button', { name: 'Add widget', exact: true }).click();
  await expect(dialog).toBeVisible();
  await dialog.getByLabel('Title', { exact: true }).fill('Kept widget');
  await dialog.getByRole('button', { name: 'Done' }).click();
  await expect(dialog).not.toBeVisible();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.reload();
  await expect(page.getByText('Kept widget', { exact: true })).toBeVisible();
});

test('remote login rejects bad credentials, hides local secrets and revokes access on logout', async ({ page }) => {
  await page.goto(ADMIN);
  await page.getByLabel('Administrator password').fill('incorrect-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await page.getByLabel('Administrator password').fill('browser-test-password-only');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  await page.getByRole('button', { name: 'System', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Show connection token' })).toHaveCount(0);
  expect(await page.evaluate(async () => (await fetch('/api/pair', { method: 'POST' })).status)).toBe(404);
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(page.getByLabel('Administrator password')).toBeVisible();
  expect(await page.evaluate(async () => (await fetch('/api/config')).status)).toBe(401);
});
