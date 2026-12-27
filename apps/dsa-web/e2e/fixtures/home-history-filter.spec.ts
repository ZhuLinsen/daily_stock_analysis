import { expect, test } from '@playwright/test';

test('home starts with all reports, filters by date and clears back to all history', async ({ page }, testInfo) => {
  const first = {
    id: 4, code: '600519', name: '贵州茅台', created_at: '2026-05-18T15:30:00+08:00',
    analysis_count: 1, is_latest: true, sentiment_score: 76, action: 'hold', action_label: '持有',
  };
  const reports = [
    first,
    { ...first, id: 3, is_latest: false, created_at: '2026-05-18T09:30:00+08:00' },
    { ...first, id: 2, code: '002460', name: '赣锋锂业', created_at: '2026-05-17T11:20:00+08:00' },
    { ...first, id: 1, code: '000001', name: '平安银行', created_at: '2026-05-16T15:12:00+08:00' },
  ];
  const dates: (string | null)[] = [];
  await page.addInitScript(() => localStorage.setItem('dsa.uiLanguage', 'zh'));
  await page.route('**/api/v1/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/v1/auth/status') {
      return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'disabled' } });
    }
    if (url.pathname === '/api/v1/history/daily') {
      const date = url.searchParams.get('date');
      dates.push(date);
      const items = date === null ? reports : date === '2026-05-18' ? [{ ...first, analysis_count: 2 }] : [];
      return route.fulfill({ json: { total: items.length, items, page: 1, limit: 100 } });
    }
    return route.fulfill({ json: { skills: [], ready: true, checks: [], items: [], tasks: [], total: 0, page: 1 } });
  });
  // Wait for the lazily loaded homepage to issue the first history request.
  const firstHistory = page.waitForResponse('**/api/v1/history/daily?*');
  await page.goto('/');
  await firstHistory;
  const panel = page.getByTestId('daily-history-panel').filter({ visible: true });
  const rows = panel.getByTestId(/^daily-history-row-/);
  const date = panel.getByTestId('daily-history-date-input');
  await expect(rows).toHaveCount(4);
  await expect(rows.first()).toContainText('2026-05-18 15:30');
  await expect(date).toHaveValue('');
  expect(dates.every(value => value === null)).toBe(true);
  await testInfo.attach('history-2789-all', { body: await panel.screenshot(), contentType: 'image/png' });

  await date.fill('2026-05-18');
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText('15:30');
  expect(dates.at(-1)).toBe('2026-05-18');
  await testInfo.attach('history-2789-date', { body: await panel.screenshot(), contentType: 'image/png' });

  await date.fill('2026-05-19');
  await expect(panel.getByTestId('daily-history-empty')).toBeVisible();
  await panel.getByTestId('daily-history-date-clear').click();
  await expect(rows).toHaveCount(4);
  await expect(date).toHaveValue('');
  expect(dates.at(-1)).toBeNull();
});
