import { expect, test, type Page } from '@playwright/test';

const smokePassword = process.env.DSA_WEB_SMOKE_PASSWORD;

if (!smokePassword) {
  test.skip(true, 'Set DSA_WEB_SMOKE_PASSWORD to run report markdown smoke tests.');
}

test.use({ locale: 'zh-CN' });

const UI_LANGUAGE_STORAGE_KEY = 'dsa.uiLanguage';

async function login(page: Page) {
  test.skip(!smokePassword, 'Set DSA_WEB_SMOKE_PASSWORD to run report markdown tests.');

  await page.addInitScript((storageKey) => {
    window.localStorage.setItem(storageKey, 'zh');
  }, UI_LANGUAGE_STORAGE_KEY);

  // Navigate to login page
  await page.goto('/login');
  await page.waitForLoadState('domcontentloaded');

  // Wait for password input to be visible
  await expect(page.locator('#password')).toBeVisible({ timeout: 10_000 });

  // Fill password and submit
  await page.locator('#password').fill(smokePassword!);

  // Wait for and click the submit button
  const submitButton = page.getByRole('button', { name: /授权进入工作台|完成设置并登录/ });
  await expect(submitButton).toBeVisible();

  await Promise.all([
    page.waitForResponse(
      (response) => response.url().includes('/api/v1/auth/login') && response.status() === 200,
      { timeout: 15_000 }
    ),
    submitButton.click(),
  ]);

  // Wait for navigation to home page after login
  await page.waitForURL('/', { timeout: 15_000 });
  await page.waitForLoadState('domcontentloaded');
  // Wait for page to stabilize by checking for stock input
  const stockInput = page.getByPlaceholder('输入股票代码或名称，如 600519、贵州茅台、AAPL');
  await expect(stockInput).toBeVisible({ timeout: 10_000 });
}

async function openSavedReport(page: Page) {
  const history = page.getByRole('button', { name: '历史', exact: true });
  await expect(history).toBeVisible();
  const fixtureDate = process.env.DSA_WEB_SMOKE_REPORT_DATE;
  if (fixtureDate) {
    await page.getByLabel('数据日期').filter({ visible: true }).fill(fixtureDate);
  }
  await page.getByRole('button', { name: /.+ 历史记录$/ }).first().click();
  await page.getByRole('button', { name: '完整分析报告' }).click();
}

test.describe('ReportMarkdown component', () => {
  test('copy markdown source code', async ({ page, context }) => {
    // Grant clipboard permissions
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);

    await login(page);

    await openSavedReport(page);

    // Verify drawer content is visible
    await expect(page.getByRole('dialog').getByText('完整分析报告')).toBeVisible();

    // Click copy markdown button
    const copyMarkdownButton = page.getByRole('button', { name: '复制 Markdown 源码' });
    await expect(copyMarkdownButton).toBeVisible({ timeout: 5000 });
    await copyMarkdownButton.click();

    // Verify clipboard contains markdown content
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).not.toBe('');
    const clipboardText = await page.evaluate(() => navigator.clipboard.readText());
    expect(clipboardText).toBeTruthy();
    expect(clipboardText.length).toBeGreaterThan(0);

    await expect(page.getByRole('button', { name: '已复制' })).toBeVisible();
    await expect(page.getByRole('button', { name: '复制 Markdown 源码' })).toBeVisible({ timeout: 5000 });
  });

  test('copy plain text', async ({ page, context }) => {
    // Grant clipboard permissions
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);

    await login(page);

    await openSavedReport(page);

    // Verify drawer content is visible
    await expect(page.getByRole('dialog').getByText('完整分析报告')).toBeVisible();

    // Click copy plain text button
    const copyPlainTextButton = page.getByRole('button', { name: '复制纯文本' });
    await expect(copyPlainTextButton).toBeVisible({ timeout: 5000 });
    await copyPlainTextButton.click();

    // Verify clipboard contains text without markdown symbols
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).not.toBe('');
    const clipboardText = await page.evaluate(() => navigator.clipboard.readText());
    expect(clipboardText).toBeTruthy();
    expect(clipboardText.length).toBeGreaterThan(0);

    // Verify it's plain text (no markdown symbols like #, **, >, etc.)
    expect(clipboardText).not.toMatch(/^#{1,6}\s+/m); // No headers
    expect(clipboardText).not.toMatch(/\*\*[^*]+\*\*/); // No bold
    // Verify table syntax is removed (no standalone pipe separators)
    const lines = clipboardText.split('\n');
    const hasTableSeparators = lines.some(line =>
      line.match(/^\|[\s|:-]+\|$/) || line.match(/^[\s|:-]+$/)
    );
    expect(hasTableSeparators).toBeFalsy();

    await expect(page.getByRole('button', { name: '已复制' })).toBeVisible();
    await expect(page.getByRole('button', { name: '复制纯文本' })).toBeVisible({ timeout: 5000 });
  });

  test('mobile responsive layout', async ({ page }) => {
    // Set mobile viewport
    await page.setViewportSize({ width: 390, height: 844 });

    await login(page);
    await page.getByRole('button', { name: '历史记录', exact: true }).click();

    await openSavedReport(page);

    // Verify drawer content is visible (this ensures drawer is fully open)
    await expect(page.getByRole('dialog').getByText('完整分析报告')).toBeVisible({ timeout: 10000 });

    // Verify toolbar buttons are visible and clickable on mobile
    const copyMarkdownButton = page.getByRole('button', { name: '复制 Markdown 源码' });
    const copyPlainTextButton = page.getByRole('button', { name: '复制纯文本' });

    await expect(copyMarkdownButton).toBeVisible({ timeout: 5000 });
    await expect(copyPlainTextButton).toBeVisible();

    // Verify buttons are clickable (not checking icon animation on mobile due to timing issues)
    await expect(copyMarkdownButton).toBeEnabled();
    await expect(copyPlainTextButton).toBeEnabled();
  });

  test('copy actions enable when the Markdown response arrives', async ({ page }) => {
    let finishRequest!: () => void;
    const holdResponse = new Promise<void>((resolve) => { finishRequest = resolve; });
    await page.route('**/api/v1/history/*/markdown', async (route) => {
      const response = await route.fetch();
      await holdResponse;
      await route.fulfill({ response });
    });
    try {
      await login(page);
      await openSavedReport(page);
      await expect(page.getByRole('button', { name: '复制 Markdown 源码' })).toBeDisabled();
      await expect(page.getByRole('button', { name: '复制纯文本' })).toBeDisabled();
    } finally {
      finishRequest();
    }
    await expect(page.getByRole('button', { name: '复制 Markdown 源码' })).toBeEnabled();
    await expect(page.getByRole('button', { name: '复制纯文本' })).toBeEnabled();
  });
});
