import { expect, test, type Page } from '@playwright/test';

async function mockScrollableSettings(page: Page) {
  const makeItem = (key: string, value: string, category: string, title: string, displayOrder: number) => ({
    key,
    value,
    rawValueExists: true,
    isMasked: false,
    schema: {
      key,
      title,
      category,
      dataType: 'string',
      uiControl: 'text',
      isSensitive: false,
      isRequired: false,
      isEditable: true,
      options: [],
      validation: {},
      displayOrder,
    },
  });

  const items = [
    ...Array.from({ length: 18 }, (_, index) =>
      makeItem(
        `FIXTURE_BASE_${index + 1}`,
        `value-${index + 1}`,
        'base',
        `Fixture base setting ${index + 1}`,
        index + 1,
      ),
    ),
    ...Array.from({ length: 12 }, (_, index) =>
      makeItem(
        `FIXTURE_SYSTEM_${index + 1}`,
        `sys-${index + 1}`,
        'system',
        `Fixture system setting ${index + 1}`,
        index + 1,
      ),
    ),
  ];

  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) {
      await route.continue();
      return;
    }

    const json = path === '/api/v1/auth/status'
      ? { authEnabled: false, loggedIn: true, passwordSet: true, setupState: 'enabled' }
      : path === '/api/v1/system/config'
        ? { configVersion: 'fixture-v1', maskToken: '******', items }
        : path === '/api/v1/system/config/setup/status'
          ? { ready: true, checks: [] }
          : path === '/api/v1/system/scheduler/status'
            ? { enabled: false, running: false, scheduleTimes: ['18:00'] }
            : path.includes('/generation-backends/')
              ? { primaryBackendId: 'litellm', primary: { backendId: 'litellm', available: true }, backends: [] }
              : { success: true, accounts: [], items: [], total: 0, page: 1, page_size: 20 };

    await route.fulfill({ json });
  });
}

for (const viewport of [
  { name: 'desktop', width: 1280, height: 720 },
  { name: 'mobile', width: 390, height: 844 },
] as const) {
  test(`Shift+Tab reveals search input scrolled behind sticky utility bar on SettingsPage (${viewport.name})`, async ({ page }, testInfo) => {
    await mockScrollableSettings(page);
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.goto('/settings');

    const utilityBar = page.getByTestId('shell-utility-bar');
    const searchInput = page.getByRole('searchbox');
    const firstModeButton = page.getByRole('button', { name: '全部设置', exact: true });

    await expect(searchInput).toBeVisible();
    await expect(searchInput).toHaveValue('');
    await expect(firstModeButton).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Fixture base setting 1', exact: true })).toBeVisible();

    const scrollMetrics = await page.evaluate(() => ({
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
      scrollPaddingTop: Number.parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop || '0'),
    }));
    const barBoxInitial = await utilityBar.boundingBox();
    const searchBoxInitial = await searchInput.boundingBox();
    expect(barBoxInitial).not.toBeNull();
    expect(searchBoxInitial).not.toBeNull();
    expect(scrollMetrics.scrollHeight).toBeGreaterThan(scrollMetrics.innerHeight + 300);
    expect(scrollMetrics.scrollPaddingTop).toBeGreaterThanOrEqual(barBoxInitial!.height);

    // Focus the first mode button immediately following the empty search input.
    await firstModeButton.focus();
    await expect(firstModeButton).toBeFocused();

    // Scroll so the search input sits completely inside [0, utilityBarBottom] behind the sticky bar.
    const desiredTopInBar = Math.max(4, Math.floor((barBoxInitial!.height - searchBoxInitial!.height) / 2));
    const scrollTarget = Math.round(searchBoxInitial!.y - desiredTopInBar);
    await page.evaluate((top) => window.scrollTo({ top, behavior: 'instant' }), scrollTarget);

    await expect(firstModeButton).toBeFocused();
    const barBoxOccluded = await utilityBar.boundingBox();
    const searchBoxOccluded = await searchInput.boundingBox();
    expect(barBoxOccluded).not.toBeNull();
    expect(searchBoxOccluded).not.toBeNull();
    expect(searchBoxOccluded!.y).toBeGreaterThanOrEqual(0);
    expect(searchBoxOccluded!.y + searchBoxOccluded!.height).toBeLessThanOrEqual(
      barBoxOccluded!.y + barBoxOccluded!.height + 1,
    );

    const occludedByUtilityBar = await page.evaluate(() => {
      const input = document.querySelector<HTMLInputElement>('input[type="search"]');
      const bar = document.querySelector<HTMLElement>('[data-testid="shell-utility-bar"]');
      if (!input || !bar) return false;
      const rect = input.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
      return hit !== null && bar.contains(hit);
    });
    expect(occludedByUtilityBar).toBe(true);

    // Reverse keyboard focus back to the search input; it must scroll clear of the sticky utility bar.
    await page.keyboard.press('Shift+Tab');
    await expect(searchInput).toBeFocused();

    const barBoxAfter = await utilityBar.boundingBox();
    const searchBoxAfter = await searchInput.boundingBox();
    expect(barBoxAfter).not.toBeNull();
    expect(searchBoxAfter).not.toBeNull();
    expect(searchBoxAfter!.y).toBeGreaterThanOrEqual(barBoxAfter!.y + barBoxAfter!.height);
    expect(searchBoxAfter!.y + searchBoxAfter!.height).toBeLessThanOrEqual(viewport.height);

    const searchInputUnobstructed = await page.evaluate(() => {
      const input = document.querySelector<HTMLInputElement>('input[type="search"]');
      if (!input) return false;
      const rect = input.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
      return hit === input;
    });
    expect(searchInputUnobstructed).toBe(true);

    const screenshotPath = testInfo.outputPath(`settings-shift-tab-revealed-${viewport.name}.png`);
    await page.screenshot({ path: screenshotPath, animations: 'disabled' });
    await testInfo.attach(`settings-shift-tab-revealed-${viewport.name}`, {
      path: screenshotPath,
      contentType: 'image/png',
    });
  });
}

test('desktop version anchor and sticky category sidebar clear the sticky utility bar on SettingsPage', async ({ page }, testInfo) => {
  await mockScrollableSettings(page);
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto('/settings?category=system#desktop-version-info');

  const utilityBar = page.getByTestId('shell-utility-bar');
  const versionAnchor = page.locator('#desktop-version-info');
  const categoryNav = page.getByRole('navigation', { name: '配置分类' });

  await expect(versionAnchor).toBeVisible();
  await expect(categoryNav).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Fixture system setting 1', exact: true })).toBeVisible();
  await page.waitForFunction(() => window.scrollY > 0);

  const barBox = await utilityBar.boundingBox();
  const versionBox = await versionAnchor.boundingBox();
  const categoryBox = await categoryNav.boundingBox();
  expect(barBox).not.toBeNull();
  expect(versionBox).not.toBeNull();
  expect(categoryBox).not.toBeNull();

  const barBottom = barBox!.y + barBox!.height;
  expect(versionBox!.y).toBeGreaterThanOrEqual(barBottom - 1);
  // Global html scroll-padding-top provides clearance without double-offsetting via per-anchor scroll-mt.
  expect(versionBox!.y).toBeLessThan(barBottom + 48);
  expect(categoryBox!.y).toBeGreaterThanOrEqual(barBottom - 1);

  const screenshotPath = testInfo.outputPath('settings-version-anchor-desktop.png');
  await page.screenshot({ path: screenshotPath, animations: 'disabled' });
  await testInfo.attach('settings-version-anchor-desktop', {
    path: screenshotPath,
    contentType: 'image/png',
  });
});
