import { expect, test } from '@playwright/test';

test('saved report fetches price levels on demand and recovers from empty and failed history', async ({ page }, testInfo) => {
  const report = {
    id: 1, stock_code: 'EXAMPLE', stock_name: 'Example', query_id: 'example',
    report_type: 'detailed', report_language: 'en', created_at: '2026-11-20T10:00:00Z',
    current_price: 85.85,
  };
  // The reported 234-session window spans a wide range, with four clustered strategy levels.
  const bars = Array.from({ length: 234 }, (_, i) => {
    const close = i === 0 ? 189 : i === 1 ? 54.83 : i === 233 ? 85.85 : 84 + (i % 10) / 2;
    return {
      date: new Date(Date.UTC(2026, 0, 5 + Math.floor(i / 5) * 7 + i % 5)).toISOString().slice(0, 10),
      open: close - 0.5, high: close + 1, low: close - 1, close,
    };
  });
  let historyRequests = 0;

  await page.addInitScript(() => {
    localStorage.setItem('dsa.uiLanguage', 'en');
    localStorage.setItem('theme', 'light');
  });
  await page.route('**/api/v1/**', async (route) => {
    const url = new URL(route.request().url());
    switch (url.pathname) {
      case '/api/v1/auth/status':
        return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'no_password' } });
      case '/api/v1/system/config/setup/status':
        return route.fulfill({ json: { ready: true, checks: [] } });
      case '/api/v1/history': {
        const items = url.searchParams.get('report_type') === 'market_review' ? [] : [report];
        return route.fulfill({ json: { items, total: items.length, page: 1, limit: 20 } });
      }
      case '/api/v1/history/1':
        return route.fulfill({
          json: {
            meta: report,
            summary: { sentiment_score: 50 },
            strategy: { ideal_buy: '$85', secondary_buy: '$83.50', stop_loss: '$82.90', take_profit: '$90.30' },
          },
        });
      case '/api/v1/stocks/EXAMPLE/history': {
        historyRequests += 1;
        if (historyRequests === 2) {
          return route.fulfill({ status: 500, json: { detail: 'Example request error' } });
        }
        return route.fulfill({
          json: { stock_code: 'EXAMPLE', period: 'daily', data: historyRequests === 1 ? [] : bars },
        });
      }
      default:
        return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0 } });
    }
  });

  await page.goto('/');
  const toggle = page.getByRole('button', { name: 'Levels Chart' });
  const card = page.locator('.terminal-card').filter({ has: toggle }).last();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false', { timeout: 15000 });
  expect(historyRequests).toBe(0);
  const request = page.waitForRequest('**/api/v1/stocks/EXAMPLE/history?*');
  await toggle.click();
  expect(Object.fromEntries(new URL((await request).url()).searchParams)).toEqual({ period: 'daily', days: '180' });

  await expect(page.getByText('No daily K-line history available for price overlay.')).toBeVisible();
  const retry = page.getByRole('button', { name: 'Retry', exact: true });
  await retry.click();
  await expect(page.getByText('Could not load daily price history.')).toBeVisible();
  await retry.click();

  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(card.getByText('85.85', { exact: true })).toBeVisible();
  await expect(card.getByText('(60D)', { exact: false })).toBeVisible();
  for (const label of ['MA5', 'MA20', 'Buy 85', '2nd 83.5', 'SL 82.9', 'TP 90.3']) {
    await expect(card.getByText(label, { exact: true })).toBeVisible();
  }
  await expect(card.locator('path.recharts-line-curve')).toHaveCount(2);
  await card.getByRole('button', { name: 'MA60', exact: true }).click();
  await expect(card.locator('path.recharts-line-curve')).toHaveCount(3);
  await card.getByRole('button', { name: 'All', exact: true }).click();
  await expect(card.getByText('(234D)', { exact: false })).toBeVisible();
  const overview = card.getByTestId('price-level-overview');
  const detail = card.getByTestId('price-level-detail');
  await expect(detail).toBeVisible({ timeout: 2500 });
  const allScreenshot = testInfo.outputPath("report-price-levels-all.png");
  const assertLabelsClear = async () => {
    const labels = await Promise.all(['TP 90.3', 'Buy 85', '2nd 83.5', 'SL 82.9'].map(
      (label) => overview.getByText(label, { exact: true }).boundingBox(),
    ));
    const pricePath = await overview.locator('path.recharts-area-curve').boundingBox();
    const chart = await overview.locator('svg.recharts-surface:has(path.recharts-area-curve)').boundingBox();
    for (const [index, label] of labels.entries()) {
      expect(label!.y).toBeGreaterThanOrEqual(chart!.y);
      expect(label!.y + label!.height).toBeLessThanOrEqual(chart!.y + chart!.height);
      if (index > 0) {
        expect(label!.y).toBeGreaterThanOrEqual(labels[index - 1]!.y + labels[index - 1]!.height);
      }
      expect(label!.x).toBeGreaterThan(pricePath!.x + pricePath!.width);
      expect(label!.x + label!.width).toBeLessThanOrEqual(chart!.x + chart!.width);
    }
  };
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  const overviewPositions = new Map<number, number>();
  for (const price of [90.3, 85, 83.5, 82.9]) {
    const leader = await overview.getByTestId(`level-label-${price}`).locator('path').evaluate((path) => {
      const start = (path as SVGPathElement).getPointAtLength(0);
      const stroke = path.getAttribute('stroke');
      const line = path.closest('svg')!.querySelector(`line.recharts-reference-line-line[stroke="${stroke}"]`)!;
      return { start: start.y, priceLine: Number(line.getAttribute('y2')) };
    });
    expect(leader.start).toBeCloseTo(leader.priceLine, 3);
    overviewPositions.set(price, leader.priceLine);
  }
  const assertDetailLines = async () => {
    const positions = await Promise.all([90.3, 85.85, 85, 83.5, 82.9].map(async (price) => {
      return detail.getByTestId(`level-label-${price}`).locator('path').evaluate((path) => {
        const start = (path as SVGPathElement).getPointAtLength(0);
        const stroke = path.getAttribute('stroke');
        const line = path.closest('svg')!.querySelector(`line.recharts-reference-line-line[stroke="${stroke}"]`)!;
        return { anchor: start.y, line: Number(line.getAttribute('y2')) };
      });
    }));
    for (const position of positions) {
      expect(position.anchor).toBeCloseTo(position.line, 3);
    }
    const gap = positions[4].line - positions[3].line;
    // Check physical separation of the closest pair at true price positions,
    // not just separation of the displaced labels.
    expect(gap).toBeGreaterThan(6);
    expect((positions[3].line - positions[2].line) / gap).toBeCloseTo(1.5 / 0.6, 2);
    expect(positions[1].line).toBeGreaterThan(positions[0].line);
    expect(positions[1].line).toBeLessThan(positions[2].line);
    const labels = await Promise.all([90.3, 85.85, 85, 83.5, 82.9].map(
      (price) => detail.getByTestId(`level-label-${price}`).locator('text').boundingBox(),
    ));
    for (let i = 1; i < labels.length; i++) {
      expect(labels[i]!.y).toBeGreaterThanOrEqual(labels[i - 1]!.y + labels[i - 1]!.height);
    }
    return gap;
  };
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  const detailGap = await assertDetailLines();
  const overviewGap = overviewPositions.get(82.9)! - overviewPositions.get(83.5)!;
  expect(detailGap).toBeGreaterThan(overviewGap * 5);
  const geometry = { overviewGap, detailGap };
  console.log('234D line separation:', geometry);
  await testInfo.attach('234D line separation', { body: JSON.stringify(geometry), contentType: 'application/json' });
  await card.getByRole('button', { name: 'Full range only', exact: true }).click();
  await expect(detail).toHaveCount(0);
  await expect(card.getByText('(234D)', { exact: false })).toBeVisible();
  await card.getByRole('button', { name: 'Show price detail', exact: true }).click();
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  // Keep synchronized time-series panels adjacent; the detail scale has no time axis.
  await card.getByRole('button', { name: 'RSI(14)', exact: true }).click();
  const rsiPanel = card.getByTestId('quant-subpanel-rsi');
  await expect(rsiPanel).toBeVisible();
  expect((await rsiPanel.boundingBox())!.y).toBeLessThan((await detail.boundingBox())!.y);
  await card.getByRole('button', { name: 'Off', exact: true }).click();
  await expect(rsiPanel).toHaveCount(0);
  await page.setViewportSize({ width: 1280, height: 1400 });
  await card.evaluate((element) => element.scrollIntoView({ block: 'center' }));
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  await card.screenshot({ path: allScreenshot, animations: 'disabled' });
  await testInfo.attach('Full chart and price detail', { path: allScreenshot, contentType: 'image/png' });
  await page.setViewportSize({ width: 900, height: 900 });
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  await card.getByRole('button', { name: '60D', exact: true }).click();
  await expect(card.getByText('(60D)', { exact: false })).toBeVisible();
  await expect(detail).toHaveCount(0);
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  const screenshotPath = testInfo.outputPath('report-price-levels-expanded.png');
  await card.screenshot({ path: screenshotPath, animations: 'disabled' });
  await testInfo.attach('Expanded report price levels', { path: screenshotPath, contentType: 'image/png' });

  await toggle.click();
  await expect(card.getByText('(60D)', { exact: false })).toHaveCount(0);
  await toggle.click();
  await expect(card.getByText('(60D)', { exact: false })).toBeVisible();
  expect(historyRequests).toBe(3);
});
