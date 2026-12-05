import { expect, test } from '@playwright/test';

for (const { language, scope, method } of [
  { language: 'en', scope: 'All signal samples', method: 'Each signal sample compounds separately' },
  { language: 'zh', scope: '全部信号样本', method: '按信号样本逐笔复利' },
]) {
  test(`backtest explains same-day sample compounding (${language})`, async ({ page }, testInfo) => {
    await page.addInitScript((value) => localStorage.setItem('dsa.uiLanguage', value), language);
    await page.route('**/api/v1/**', (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname === '/api/v1/auth/status') {
        return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'disabled' } });
      }
      if (pathname === '/api/v1/backtest/performance') {
        return route.fulfill({ json: {
          scope: 'overall', eval_window_days: 10, total_evaluations: 2, completed_count: 2,
          win_count: 2, win_rate_pct: 100, advice_breakdown: {},
          quant_metrics: {
            sample_count: 2, active_trade_count: 2, cumulative_return_pct: 21,
            equity_curve: [
              { index: 1, date: '2026-01-02', code: '600519', return_pct: 10, equity_pct: 10, outcome: 'win' },
              { index: 2, date: '2026-01-02', code: 'AAPL', return_pct: 10, equity_pct: 21, outcome: 'win' },
            ],
          },
        } });
      }
      return route.fulfill({ json: { items: [], tasks: [], total: 0, page: 1 } });
    });

    await page.goto('/backtest');
    await expect(page.getByText(scope, { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText(method, { exact: false })).toBeVisible();
    await expect(page.getByText('+21.00%', { exact: true }).first()).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('sample-compounding.png'), fullPage: true });
  });
}
