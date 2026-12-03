import { expect, test } from '@playwright/test';

const sectors = {
  top: [{ name: '建筑安装业', change_pct: 9.81 }],
  bottom: [{ name: '铁路运输业', change_pct: -1.26 }],
};
const source = 'eastmoney_board_movers_sample';
const concepts = {
  top: [
    { name: '机器人', change_pct: 3.6, source },
    { name: '玻璃基板', change_pct: 2.4, source },
    { name: 'MLCC', change_pct: 1.8, source },
  ],
  bottom: [{ name: 'CXO', change_pct: -2.1, source }],
};
const sampleNote = '东方财富板块异动样本，按涨跌幅排序。';
const broadConcept = { name: '融资融券', change_pct: 5 };

for (const variant of ['industry-reference', 'specific-themes'] as const) {
  test(`A-share review displays ${variant}`, async ({ page }, testInfo) => {
    const showThemes = variant === 'specific-themes';
    const report = '## 2026-12-02 A股大盘复盘\n\n### 一、盘面总览\n\n板块涨跌幅为样例数据。';
    await page.addInitScript(() => localStorage.setItem('dsa.uiLanguage', 'zh'));
    await page.route('**/api/v1/**', async (route) => {
      const path = new URL(route.request().url()).pathname;
      switch (path) {
        case '/api/v1/auth/status':
          return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'disabled' } });
        case '/api/v1/system/config/setup/status':
          return route.fulfill({ json: { ready: true, checks: [] } });
        case '/api/v1/analysis/market-review':
          return route.fulfill({ status: 202, json: {
            status: 'accepted', message: '复盘任务已提交', task_id: 'cn-fixture', region: 'cn',
          } });
        case '/api/v1/analysis/status/cn-fixture':
          return route.fulfill({ json: {
            task_id: 'cn-fixture', status: 'completed', region: 'cn', progress: 100,
            market_review_report: report,
            market_review_payload: {
              version: 1, kind: 'market_review', region: 'cn', language: 'zh', title: 'A股大盘复盘',
              sectors, concepts: showThemes ? concepts : { top: [broadConcept], bottom: [broadConcept] },
              indices: [{ name: '上证指数', current: 3300, change_pct: 0.8 }],
            },
          } });
        default:
          return route.fulfill({ json: { items: [], tasks: [], accounts: [], skills: [], total: 0 } });
      }
    });

    await page.goto('/');
    await page.getByRole('button', { name: '大盘复盘', exact: true }).click();
    const reportPanel = page.getByTestId('home-dashboard-scroll');
    if (showThemes) {
      await expect(reportPanel.getByText('玻璃基板', { exact: true })).toBeVisible();
      await expect(reportPanel.getByText('CXO', { exact: true })).toBeVisible();
      await expect(reportPanel.getByText(sampleNote)).toBeVisible();
      await expect(reportPanel.getByText('建筑安装业', { exact: true })).toHaveCount(0);
    } else {
      await expect(reportPanel.getByText('建筑安装业', { exact: true })).toBeVisible();
      await expect(reportPanel.getByText('融资融券', { exact: true })).toHaveCount(0);
      await expect(reportPanel.getByText(sampleNote)).toHaveCount(0);
    }
    await reportPanel.screenshot({ path: testInfo.outputPath(`${variant}.png`), animations: 'disabled' });
  });
}
