import { expect, test, type Page } from '@playwright/test';

async function mockChat(page: Page, responseEvents: Record<string, unknown>[]) {
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.continue();
    let json: unknown = { items: [], total: 0 };
    if (path.endsWith('/auth/status')) json = { authEnabled: false, loggedIn: true };
    if (path.endsWith('/agent/status')) json = { backend: 'litellm', available: true };
    if (path.endsWith('/agent/skills')) json = { skills: [{ id: 'trend', name: '趋势分析', description: '测试' }], default_skill_id: 'trend' };
    if (path.endsWith('/agent/chat/sessions')) json = { sessions: [] };
    if (path.endsWith('/agent/chat/stream')) {
      const request = route.request().postDataJSON();
      const events = [
        {
          type: 'accepted', backend: 'litellm', request_id: request.request_id,
          session_id: request.session_id, active_stock_context: null,
          session_state_version: 1, session_generation: 'fixture-generation',
          session_state: { selected_skill_ids: [] },
        },
        ...responseEvents,
      ];
      await route.fulfill({
        contentType: 'text/event-stream',
        body: events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''),
      });
      return;
    }
    await route.fulfill({ json });
  });
}

test('tool failures stay visible after a successful final response', async ({ page }, testInfo) => {
  await mockChat(page, [
    { type: 'tool_done', tool: 'get_realtime_quote', display_name: 'Quote unavailable', success: false, duration: 0.1 },
    { type: 'tool_done', tool: 'get_realtime_quote', display_name: 'Cached quote failure', success: false, duration: 0 },
    { type: 'tool_done', tool: 'search_stock_news', display_name: 'News provider failure', success: false, duration: 0.1 },
    { type: 'tool_done', tool: 'search_stock_news', display_name: 'Successful empty search', success: true, duration: 0.1 },
    { type: 'done', success: true, content: 'Data unavailable; wait for confirmation.', total_steps: 3 },
  ]);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto('/chat');
  await page.getByRole('textbox').fill('Analyze AAPL');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect(page.getByText('Data unavailable; wait for confirmation.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: /4 个工具调用/ }).click();
  await expect(page.locator('.chat-progress-item-danger')).toHaveCount(3);
  await expect(page.locator('.chat-progress-item-success')).toHaveCount(1);
  await expect(page.locator('.chat-progress-item-success')).toContainText('Successful empty search');
  await page.screenshot({ path: testInfo.outputPath('agent-tool-outcome-status.png'), animations: 'disabled' });
});

for (const width of [390, 1280]) {
  test(`long chat actions remain reachable at ${width}px`, async ({ page }, testInfo) => {
    const content = Array.from({ length: 36 }, (_, i) =>
      `**观察记录 ${i + 1}** 示例数据用于验证问股页长会话的滚动与按钮位置。`
    ).join('\n\n');
    await mockChat(page, [{ type: 'done', success: true, content, total_steps: 1 }]);
    await page.setViewportSize({ width, height: 844 });
    await page.goto('/chat');
    await page.getByRole('textbox').fill('展示一份长会话样本');
    await page.getByRole('button', { name: '发送', exact: true }).click();
    const last = page.getByText('观察记录 36', { exact: true });
    await expect(last).toBeInViewport();
    // A trial click performs the hit test without sending a real notification.
    const utilityBar = page.getByTestId('shell-utility-bar');
    const sendNotificationButton = page.getByRole('button', { name: '发送到已配置的通知机器人/邮箱' });
    await sendNotificationButton.click({ trial: true });
    await page.getByRole('button', { name: '导出会话为 Markdown 文件' }).click({ trial: true });
    const barBox = await utilityBar.boundingBox();
    const sendBox = await sendNotificationButton.boundingBox();
    expect(barBox).not.toBeNull();
    expect(sendBox).not.toBeNull();
    expect(barBox!.y + barBox!.height).toBeLessThanOrEqual(sendBox!.y + 1);
    const viewport = page.getByTestId('chat-message-scroll');
    await viewport.evaluate((node) => node.scrollTo({ top: 100, behavior: 'instant' }));
    const jump = page.getByRole('button', { name: '回到底部' });
    await expect(jump).toBeVisible();
    await expect(last).not.toBeInViewport();
    const box = await jump.boundingBox();
    const input = await page.getByTestId('chat-input-region').boundingBox();
    expect(box!.y + box!.height).toBeLessThan(input!.y);
    await page.screenshot({ path: testInfo.outputPath('chat-long.png'), animations: 'disabled' });
    await jump.click();
    await expect(last).toBeInViewport();
    await expect(jump).toBeHidden();
  });
}
