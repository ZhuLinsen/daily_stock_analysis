import { expect, test, type Locator } from '@playwright/test';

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
  const curveSpan = () => overview.locator('path.recharts-area-curve').evaluate((node) => {
    const path = node as SVGPathElement;
    // Recharts' monotone path begins with M and ends each cubic C segment
    // at one session's original vertex. Read those actual rendered coordinates,
    // not the entire path's bounding box (which includes off-scale extremes).
    const points = (path.getAttribute('d')!.match(/[MLC][^MLC]+/g) ?? []).map(command => {
      const nums = command.slice(1).match(/-?\d+(?:\.\d+)?(?:e[+-]?\d+)?/gi)!.map(Number);
      return { x: nums[nums.length - 2], y: nums[nums.length - 1] };
    });
    const ys = points.slice(2).map(point => point.y);
    const start = points[0], end = points[points.length - 1];
    const grid = [...path.closest('svg')!.querySelectorAll('.recharts-cartesian-grid-horizontal line')];
    const ticks = grid.map(line => Number(line.getAttribute('y1')));
    return { sessions: points.length, span: Math.max(...ys) - Math.min(...ys), gridHeight: Math.max(...ticks) - Math.min(...ticks), xSpan: end.x - start.x };
  });
  const fullAxis = card.getByRole('button', { name: 'Show full price range', exact: true });
  const adaptiveAxis = card.getByRole('button', { name: 'Focus price range', exact: true });
  await expect(fullAxis).toBeVisible();
  const markers = overview.getByTestId('price-offscale-marker');
  await expect(markers).toHaveCount(2);
  const offscale = card.getByTestId('price-offscale-key');
  await expect(offscale).toContainText('190');
  await expect(offscale).toContainText('189');
  await expect(offscale).toContainText('53.83');
  await expect(offscale).toContainText('54.83');
  const focused = await curveSpan();
  expect(focused.sessions).toBe(234);
  expect(focused.span / focused.gridHeight).toBeGreaterThan(0.45);
  await fullAxis.click();
  await expect(markers).toHaveCount(0);
  await expect(offscale).toHaveCount(0);
  await expect(adaptiveAxis).toBeVisible();
  const full = await curveSpan();
  expect(full.sessions).toBe(234);
  expect(full.span).toBeLessThan(focused.span / 5);
  expect(full.xSpan).toBeCloseTo(focused.xSpan, 2);
  await expect(card.getByText('(234D)', { exact: false })).toBeVisible();
  console.log('234D actual inlier curve span:', { focused, full });
  await testInfo.attach('234D curve geometry', { body: JSON.stringify({ focused, full }), contentType: 'application/json' });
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
  const gridBounds = (chart: Locator) => chart.locator('.recharts-cartesian-grid-horizontal line').first().evaluate(line => ({
    x1: Number(line.getAttribute('x1')), x2: Number(line.getAttribute('x2')),
  }));
  for (const width of [1280, 390, 1280]) {
    await page.setViewportSize({ width, height: 1000 });
    await expect(async () => {
      const [upper, lower] = await Promise.all([gridBounds(overview), gridBounds(rsiPanel)]);
      expect(upper.x1).toBeCloseTo(lower.x1, 2);
      expect(upper.x2).toBeCloseTo(lower.x2, 2);
    }).toPass({ timeout: 2500 });
  }
  await card.getByRole('button', { name: 'Off', exact: true }).click();
  await expect(rsiPanel).toHaveCount(0);
  await page.setViewportSize({ width: 1280, height: 1400 });
  await card.evaluate((element) => element.scrollIntoView({ block: 'center' }));
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  await card.screenshot({ path: allScreenshot, animations: 'disabled' });
  await testInfo.attach('Full chart and price detail', { path: allScreenshot, contentType: 'image/png' });
  await adaptiveAxis.click();
  await expect(fullAxis).toBeVisible();
  await expect(markers).toHaveCount(2);
  await expect(async () => {
    const restored = await curveSpan();
    expect(restored.span / restored.gridHeight).toBeGreaterThan(0.45);
  }).toPass({ timeout: 2500 });
  const focusedScreenshot = testInfo.outputPath('report-price-levels-234D-focused.png');
  await card.screenshot({ path: focusedScreenshot, animations: 'disabled' });
  await testInfo.attach('Focused upper chart and price detail', { path: focusedScreenshot, contentType: 'image/png' });
  await page.setViewportSize({ width: 390, height: 900 });
  await expect(markers).toHaveCount(2);
  await expect(offscale).toBeVisible();
  await page.setViewportSize({ width: 1280, height: 1400 });
  await fullAxis.click();
  await expect(markers).toHaveCount(0);
  await page.setViewportSize({ width: 900, height: 900 });
  await expect(assertLabelsClear).toPass({ timeout: 2500 });
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  await page.setViewportSize({ width: 390, height: 900 });
  const key = card.getByTestId('price-detail-legend');
  await expect(key.locator('li')).toHaveCount(5);
  await expect(key.getByText('Close 85.85', { exact: true })).toBeVisible();
  for (const [index, price] of [90.3, 85.85, 85, 83.5, 82.9].entries()) {
    await expect(detail.getByTestId(`level-label-${price}`).locator('text')).toHaveText(String(index + 1));
  }
  await card.getByRole('button', { name: 'Full range only', exact: true }).click();
  await expect(key).toHaveCount(0);
  await card.getByRole('button', { name: 'Show price detail', exact: true }).click();
  await expect(key.locator('li')).toHaveCount(5);
  const narrow234Screenshot = testInfo.outputPath('price-detail-234D-narrow.png');
  await detail.locator('xpath=../..').screenshot({ path: narrow234Screenshot, animations: 'disabled' });
  await testInfo.attach('234D narrow price detail', { path: narrow234Screenshot, contentType: 'image/png' });
  await page.setViewportSize({ width: 900, height: 900 });
  await expect(key).toHaveCount(0);
  await expect(assertDetailLines).toPass({ timeout: 2500 });
  await card.getByRole('button', { name: '60D', exact: true }).click();
  await expect(card.getByText('(60D)', { exact: false })).toBeVisible();
  await expect(detail).toHaveCount(0);
  await expect(fullAxis).toHaveCount(0);
  await expect(adaptiveAxis).toHaveCount(0);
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

for (const language of ['en', 'ko'] as const) {
  test(`price detail keeps distinct sub-cent ticks and identifies narrow lines (${language})`, async ({ page }, testInfo) => {
    const korean = language === 'ko';
    const latest = 0.0057;
    const report = {
      id: 1, stock_code: 'MICRO', stock_name: 'Micro', query_id: 'micro',
      report_type: 'detailed', report_language: language, created_at: '2026-11-20T10:00:00Z', current_price: latest,
    };
    const bars = Array.from({ length: 234 }, (_, i) => {
      const close = i === 0 ? 0.02 : i === 1 ? 0.001 : latest;
      return {
        date: new Date(Date.UTC(2026, 0, 5 + Math.floor(i / 5) * 7 + i % 5)).toISOString().slice(0, 10),
        open: close, high: close, low: close, close,
      };
    });
    await page.addInitScript((locale) => {
      localStorage.setItem('dsa.uiLanguage', locale);
      localStorage.setItem('theme', 'light');
    }, language);
    await page.route('**/api/v1/**', async (route) => {
      const url = new URL(route.request().url());
      switch (url.pathname) {
        case '/api/v1/auth/status':
          return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'no_password' } });
        case '/api/v1/system/config/setup/status':
          return route.fulfill({ json: { ready: true, checks: [] } });
        case '/api/v1/history':
          return route.fulfill({ json: { items: url.searchParams.get('report_type') === 'market_review' ? [] : [report], total: 1, page: 1, limit: 20 } });
        case '/api/v1/history/1':
          return route.fulfill({ json: { meta: report, summary: { sentiment_score: 50 },
            strategy: { ideal_buy: '$0.0056', secondary_buy: korean ? '$0.0056' : '$0.0058', take_profit: '$0.0058', ...(korean ? { stop_loss: '$0.0057' } : {}) } } });
        case '/api/v1/stocks/MICRO/history':
          return route.fulfill({ json: { stock_code: 'MICRO', period: 'daily', data: bars } });
        default:
          return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0 } });
      }
    });
    await page.goto('/');
    const toggle = page.getByRole('button', { name: korean ? '가격대 차트' : 'Levels Chart' });
    const card = page.locator('.terminal-card').filter({ has: toggle }).last();
    await toggle.click();
    await card.getByRole('button', { name: korean ? '전체' : 'All', exact: true }).click();
    const detail = card.getByTestId('price-level-detail');
    await expect(detail).toBeVisible();
    const ticks = detail.locator('.recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value');
    await expect(async () => {
      const labels = await ticks.allTextContents();
      expect(labels.length).toBeGreaterThan(2);
    }).toPass({ timeout: 2500 });
    const tickLabels = await ticks.allTextContents();
    expect.soft(new Set(tickLabels).size, JSON.stringify(tickLabels)).toBe(tickLabels.length);
    expect.soft(tickLabels.map(Number).every((n) => n >= 0.0055 && n <= 0.0059)).toBe(true);
    await page.setViewportSize({ width: 390, height: 900 });
    await expect(async () => {
      expect((await detail.boundingBox())!.width).toBeLessThan(348);
      const markerRows = card.getByTestId('price-detail-legend').locator('li');
      await expect(markerRows).toHaveCount(3);
      const merged = korean ? '매수/추가 매수 0.0056' : 'Buy 0.0056';
      await expect(markerRows.filter({ hasText: merged })).toHaveCount(1);
      await expect(markerRows.filter({ hasText: korean ? '최근 종가/손절 0.0057' : 'Close 0.0057' })).toHaveCount(1);
      if (korean) {
        const overview = card.getByTestId('price-level-overview');
        await expect(overview.getByTestId('level-label-0.0056')).toHaveCount(0);
        for (const chip of ['이상적 매수가:', '추가 매수가:']) {
          await expect(card.getByText(chip, { exact: true }).locator('..').locator('strong')).toHaveText('0.0056');
        }
      }
      for (const price of [0.0058, 0.0057, 0.0056]) {
        const label = detail.getByTestId(`level-label-${price}`);
        const number = await label.locator('text').textContent();
        expect(number).toMatch(/^[1-3]$/);
        await expect(markerRows.filter({ hasText: price.toString() }).locator('[data-testid="detail-marker-number"]')).toHaveText(number!);
        const geometry = await label.locator('path').evaluate((path) => {
          const start = (path as SVGPathElement).getPointAtLength(0);
          const end = (path as SVGPathElement).getPointAtLength((path as SVGPathElement).getTotalLength());
          const stroke = path.getAttribute('stroke');
          const lines = [...path.closest('svg')!.querySelectorAll(`line.recharts-reference-line-line[stroke="${stroke}"]`)];
          return { start: start.y, matches: lines.some((line) => Math.abs(Number(line.getAttribute('y2')) - start.y) < 0.01), end: end.x };
        });
        expect(geometry.matches).toBe(true);
        const markerBox = await label.locator('text').boundingBox();
        const plotBox = await detail.locator('svg.recharts-surface').boundingBox();
        expect(markerBox!.x + markerBox!.width).toBeLessThanOrEqual(plotBox!.x + plotBox!.width);
      }
      const narrowTicks = await ticks.allTextContents();
      expect(narrowTicks.length).toBeGreaterThan(2);
      expect(new Set(narrowTicks).size).toBe(narrowTicks.length);
    }).toPass({ timeout: 4000 });
    const narrowScreenshot = testInfo.outputPath('price-detail-narrow.png');
    await detail.locator('xpath=../..').screenshot({ path: narrowScreenshot, animations: 'disabled' });
    await testInfo.attach('Narrow price detail', { path: narrowScreenshot, contentType: 'image/png' });
    if (korean) {
      await page.setViewportSize({ width: 1600, height: 1000 });
      await expect(card.getByTestId('price-detail-legend')).toHaveCount(0);
      await expect(detail.getByTestId('level-label-0.0056')).toHaveText('매수/추가 매수 0.0056');
      await expect(card.getByTestId('price-level-overview').getByTestId('level-label-0.0056')).toHaveText('매수/추가 매수 0.0056');
      await expect(detail.getByTestId('level-label-0.0057')).toHaveText('최근 종가/손절 0.0057');
      await expect(detail.locator('.recharts-reference-line-line')).toHaveCount(3);
    }
  });
}

async function expectEachStrokeVisible(chart: Locator, expected: number) {
  const visible = await chart.locator('line.recharts-reference-line-line').evaluateAll((elements) => {
    const lines = (elements as SVGLineElement[]).filter(line => line.y1.baseVal.value === line.y2.baseVal.value);
    return lines.map((line) => {
      const left = Math.min(line.x1.baseVal.value, line.x2.baseVal.value);
      const right = Math.max(line.x1.baseVal.value, line.x2.baseVal.value);
      const y = line.y1.baseVal.value;
      const exclusive = [];
      for (let x = left + 1; x < right - 1; x += 0.5) {
        const point = new DOMPoint(x, y);
        if (line.isPointInStroke(point) && lines.every(other => other === line || !other.isPointInStroke(point))) {
          exclusive.push(x);
        }
      }
      return { color: line.getAttribute('stroke'), samples: exclusive.length };
    });
  });
  expect(visible).toHaveLength(expected);
  expect(visible.every(line => line.samples >= 4), JSON.stringify(visible)).toBe(true);
}

const clusteredPrices = [
  { name: 'micro with TP', low: 0.001, high: 0.02, close: '0.005601', buy: '0.0056008', stop: '0.0056000', tp: '0.005602', showDetail: true },
  { name: 'micro without TP', low: 0.001, high: 0.02, close: '0.005601', buy: '0.0056008', stop: '0.0056000', tp: null, showDetail: true },
  { name: 'high price with cent gaps', low: 2800, high: 3200, close: '3000.02', buy: '3000.01', stop: '3000.00', tp: null, showDetail: true },
  { name: 'small price with tight relative gaps', low: 0.000000001, high: 0.00000002, close: '0.0000000100000004', buy: '0.0000000100000002', stop: '0.0000000100000000', tp: null, showDetail: true },
  { name: 'unequal gaps with outlying TP', low: 2800, high: 3200, close: '3000.02', buy: '3000.01', stop: '3000.00', tp: '3005', showDetail: true },
  { name: 'close far from nearly equal strategies', low: 0.001, high: 0.02, close: '0.02', buy: '0.0056008', stop: '0.0056000', tp: null, showDetail: false },
] as const;

for (const sample of clusteredPrices) {
  test(`price detail preserves actual line separation: ${sample.name}`, async ({ page }, testInfo) => {
    const latest = Number(sample.close);
    const report = {
      id: 1, stock_code: 'MICRO', stock_name: 'Micro', query_id: 'micro',
      report_type: 'detailed', report_language: 'en', created_at: '2026-11-20T10:00:00Z', current_price: latest,
    };
    const bars = Array.from({ length: 234 }, (_, i) => {
      const close = i === 0 ? sample.high : i === 1 ? sample.low : latest;
      return {
        date: new Date(Date.UTC(2026, 0, 5 + Math.floor(i / 5) * 7 + i % 5)).toISOString().slice(0, 10),
        open: close, high: close, low: close, close,
      };
    });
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
        case '/api/v1/history':
          return route.fulfill({ json: { items: url.searchParams.get('report_type') === 'market_review' ? [] : [report], total: 1, page: 1, limit: 20 } });
        case '/api/v1/history/1':
          return route.fulfill({ json: { meta: report, summary: { sentiment_score: 50 },
            strategy: { ideal_buy: '$' + sample.buy, stop_loss: '$' + sample.stop, ...(sample.tp ? { take_profit: '$' + sample.tp } : {}) } } });
        case '/api/v1/stocks/MICRO/history':
          return route.fulfill({ json: { stock_code: 'MICRO', period: 'daily', data: bars } });
        default:
          return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0 } });
      }
    });
    await page.setViewportSize({ width: 1600, height: 1000 });
    await page.goto('/');
    const toggle = page.getByRole('button', { name: 'Levels Chart' });
    const card = page.locator('.terminal-card').filter({ has: toggle }).last();
    await toggle.click();
    await card.getByRole('button', { name: 'All', exact: true }).click();
    const detail = card.getByTestId('price-level-detail');
    const key = card.getByTestId('price-detail-legend');
    const levels = [
      ...(sample.tp ? [{ price: Number(sample.tp), label: `TP ${Number(sample.tp)}` }] : []),
      { price: latest, label: `Close ${latest}` },
      { price: Number(sample.buy), label: `Buy ${Number(sample.buy)}` },
      { price: Number(sample.stop), label: `SL ${Number(sample.stop)}` },
    ];
    const checkGeometry = async () => {
      const positions = [];
      for (const { price } of levels) {
        const leader = detail.getByTestId(`level-label-${price}`);
        const point = await leader.locator('path').evaluate((path) => {
          const anchor = (path as SVGPathElement).getPointAtLength(0).y;
          const stroke = path.getAttribute('stroke');
          const line = path.closest('svg')!.querySelector(`line.recharts-reference-line-line[stroke="${stroke}"]`)!;
          return { anchor, line: Number(line.getAttribute('y2')) };
        });
        expect(point.anchor).toBeCloseTo(point.line, 3);
        positions.push(point.line);
      }
      const gaps = positions.slice(1).map((position, index) => position - positions[index]!);
      // A linear axis must preserve subpixel gaps, but each line should still
      // paint an exclusive visible segment rather than disappear under another.
      // Use the browser's SVG stroke hit test, not just the line coordinates.
      if (sample.name === 'unequal gaps with outlying TP') {
        expect(Math.min(...gaps)).toBeGreaterThan(0);
        expect(Math.min(...gaps)).toBeLessThan(1);
        await expectEachStrokeVisible(detail, levels.length);
      } else {
        expect(Math.min(...gaps)).toBeGreaterThan(2);
      }
      const labels = await Promise.all(levels.map(({ price }) => detail.getByTestId(`level-label-${price}`).locator('text').boundingBox()));
      const plot = await detail.locator('svg.recharts-surface').boundingBox();
      for (const [index, label] of labels.entries()) {
        expect(label!.x + label!.width).toBeLessThanOrEqual(plot!.x + plot!.width);
        if (index > 0) expect(label!.y).toBeGreaterThanOrEqual(labels[index - 1]!.y + labels[index - 1]!.height);
      }
      console.log(sample.name, 'minimum line gap:', Math.min(...gaps));
      const last = positions.length - 1;
      const ratio = (levels[last - 1]!.price - levels[last]!.price) / (levels[last - 2]!.price - levels[last - 1]!.price);
      expect((positions[last]! - positions[last - 1]!) / (positions[last - 1]! - positions[last - 2]!)).toBeCloseTo(ratio, 1);
      const ticks = await detail.locator('.recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value').allTextContents();
      expect(ticks.length).toBeGreaterThan(2);
      expect(new Set(ticks).size, JSON.stringify(ticks)).toBe(ticks.length);
      await expect(detail.locator('.recharts-reference-line-line')).toHaveCount(levels.length);
    };
    const overview = card.getByTestId('price-level-overview');
    if (!sample.showDetail) {
      // No detail view to rescue a mislabeled overview line when close is far away.
      await expect(detail).toHaveCount(0);
      for (const { price, label } of levels.filter(level => level.price !== latest)) {
        await expect(overview.getByTestId(`level-label-${price}`)).toHaveText(label);
      }
      await expectEachStrokeVisible(overview, 2);
      await page.mouse.move(0, 0);
      await overview.screenshot({ path: testInfo.outputPath('overview-exact-prices.png'), animations: 'disabled' });
      await page.setViewportSize({ width: 390, height: 900 });
      await expect(overview.getByTestId(`level-label-${Number(sample.buy)}`)).toHaveCount(0);
      await expect(card.getByText('Ideal Buy:', { exact: true }).locator('..').locator('strong')).toHaveText(String(Number(sample.buy)));
      await expect(card.getByText('Stop Loss:', { exact: true }).locator('..').locator('strong')).toHaveText(String(Number(sample.stop)));
      await expectEachStrokeVisible(overview, 2);
      return;
    }
    await expect(detail).toBeVisible({ timeout: 2500 });
    await expect(key).toHaveCount(0);
    for (const { price, label } of levels) {
      await expect(detail.getByTestId(`level-label-${price}`)).toHaveText(label);
    }
    await checkGeometry();
    const widePath = testInfo.outputPath('near-levels-wide.png');
    await detail.locator('xpath=../..').screenshot({ path: widePath, animations: 'disabled' });
    await page.setViewportSize({ width: 390, height: 900 });
    await expect(key.locator('li')).toHaveCount(levels.length);
    for (const [index, { price, label }] of levels.entries()) {
      await expect(detail.getByTestId(`level-label-${price}`)).toHaveText(String(index + 1));
      await expect(key.locator('li').nth(index)).toHaveText(`${index + 1}${label}`);
    }
    await checkGeometry();
    const narrowPath = testInfo.outputPath('near-levels-narrow.png');
    await detail.locator('xpath=../..').screenshot({ path: narrowPath, animations: 'disabled' });
    if (sample.name === 'small price with tight relative gaps' || sample.name === 'unequal gaps with outlying TP') {
      await page.setViewportSize({ width: 320, height: 900 });
      await expect(async () => {
        await expect(key.locator('li')).toHaveCount(levels.length);
        await checkGeometry();
      }).toPass({ timeout: 4000 });
    }
    await page.setViewportSize({ width: 1600, height: 1000 });
    await expect(key).toHaveCount(0);
    for (const { price, label } of levels) {
      await expect(detail.getByTestId(`level-label-${price}`)).toHaveText(label);
    }
    await checkGeometry();
  });
}

test('focus preserves selected overlay paths and recovers across window and range toggles', async ({ page }, testInfo) => {
  const report = { id: 1, stock_code: 'OVERLAY', stock_name: 'Overlay', query_id: 'overlay',
    report_type: 'detailed', report_language: 'en', created_at: '2026-11-20T10:00:00Z', current_price: 100 };
  // One extreme at the first visible session affects every MA60 in the 60D window.
  const bars = Array.from({ length: 119 }, (_, i) => {
    const close = i === 59 ? 400 : i === 118 ? 100 : 100 + ((i % 5) - 2) / 10;
    return { date: new Date(Date.UTC(2026, 0, 5 + i)).toISOString().slice(0, 10),
      open: close, high: close + 0.1, low: close - 0.1, close };
  });
  await page.addInitScript(() => {
    localStorage.setItem('dsa.uiLanguage', 'en');
    localStorage.setItem('theme', 'light');
  });
  await page.route('**/api/v1/**', async route => {
    const url = new URL(route.request().url());
    switch (url.pathname) {
      case '/api/v1/auth/status':
        return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'no_password' } });
      case '/api/v1/system/config/setup/status':
        return route.fulfill({ json: { ready: true, checks: [] } });
      case '/api/v1/history':
        return route.fulfill({ json: { items: url.searchParams.get('report_type') === 'market_review' ? [] : [report], total: 1, page: 1, limit: 20 } });
      case '/api/v1/history/1':
        return route.fulfill({ json: { meta: report, summary: {sentiment_score:50}, strategy: {ideal_buy:'$99',stop_loss:'$101'} } });
      case '/api/v1/stocks/OVERLAY/history':
        return route.fulfill({ json: { stock_code:'OVERLAY', period:'daily', data:bars } });
      default:
        return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0 } });
    }
  });
  await page.goto('/');
  const toggle = page.getByRole('button', { name: 'Levels Chart' });
  const card = page.locator('.terminal-card').filter({ has: toggle }).last();
  await toggle.click();
  const overview = card.getByTestId('price-level-overview');
  const ma60 = card.getByRole('button', { name: 'MA60', exact: true });
  const boll = card.getByRole('button', { name: 'BOLL', exact: true });
  const full = card.getByRole('button', { name: 'Show full price range', exact: true });
  const focus = card.getByRole('button', { name: 'Focus price range', exact: true });
  await expect(full).toBeVisible();
  const assertOverlayPath = async (stroke: string, count: number) => {
    await expect(async () => {
      const geometry = await overview.locator(`path.recharts-line-curve[stroke="${stroke}"]`).evaluateAll(nodes =>
        nodes.map(node => {
          const path = node as SVGPathElement;
          const box = path.getBBox();
          const clip = path.closest('svg')!.querySelector('clipPath rect') as SVGRectElement;
          return { top:box.y,bottom:box.y+box.height, plotTop:clip.y.baseVal.value,plotBottom:clip.y.baseVal.value+clip.height.baseVal.value };
        }));
      expect(geometry).toHaveLength(count);
      for (const g of geometry) {
        expect(g.top, JSON.stringify(g)).toBeGreaterThanOrEqual(g.plotTop - 0.1);
        expect(g.bottom, JSON.stringify(g)).toBeLessThanOrEqual(g.plotBottom + 0.1);
      }
    }).toPass({timeout: 2500});
  };
  await assertOverlayPath('#f59e0b', 1);
  await assertOverlayPath('#a78bfa', 1);
  await ma60.click();
  await expect(ma60).toHaveAttribute('aria-pressed','true');
  await assertOverlayPath('#f472b6', 1);
  await boll.click();
  await expect(boll).toHaveAttribute('aria-pressed','true');
  await assertOverlayPath('#22d3ee', 2);
  await assertOverlayPath('#f472b6', 1);
  await page.setViewportSize({width:390,height:900});
  await assertOverlayPath('#22d3ee', 2);
  await assertOverlayPath('#f472b6', 1);
  await boll.click();
  await assertOverlayPath('#f472b6', 1);
  await expect(full).toBeVisible();
  await full.click();
  await expect(focus).toBeVisible();
  await assertOverlayPath('#f472b6', 1);
  await focus.click();
  await assertOverlayPath('#f472b6', 1);
  // Recompute for every supported time window, not just the original 60D.
  await boll.click();
  for (const name of ['20D','40D','60D','All']) {
    await card.getByRole('button', { name, exact: true }).click();
    await assertOverlayPath('#f472b6', 1);
    await assertOverlayPath('#22d3ee', 2);
  }
  await boll.click();
  await ma60.click();
  await expect(overview.locator('path.recharts-line-curve[stroke="#f472b6"]')).toHaveCount(0);
  await page.setViewportSize({width:1280,height:900});
  await card.getByRole('button', { name: '60D', exact: true }).click();
  await ma60.click();
  await assertOverlayPath('#f472b6', 1);
  await card.screenshot({path:testInfo.outputPath('overlay-range.png'),animations:'disabled'});
});
