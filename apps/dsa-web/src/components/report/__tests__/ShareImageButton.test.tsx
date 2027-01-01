import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { historyApi } from '../../../api/history';
import { UiLanguageProvider } from '../../../contexts/UiLanguageContext';
import { Drawer } from '../../common/Drawer';
import { ShareImageButton } from '../ShareImageButton';

vi.mock('../../../api/history', () => ({
  historyApi: {
    getShareImage: vi.fn(),
  },
}));

const mockedGetShareImage = vi.mocked(historyApi.getShareImage);

describe('ShareImageButton', () => {
  beforeEach(() => {
    vi.useRealTimers();
    mockedGetShareImage.mockReset();
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:share-image');
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    Object.defineProperty(window, 'dsaDesktop', { configurable: true, value: undefined });
    Object.defineProperty(navigator, 'share', { configurable: true, value: undefined });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: undefined });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('downloads the generated PNG when native file sharing is unavailable', async () => {
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));

    render(
      <ShareImageButton
        recordId={17}
        reportTitle="中钨高新-000657"
        reportLanguage="zh"
      />,
    );

    expect(mockedGetShareImage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    await waitFor(() => expect(mockedGetShareImage).toHaveBeenCalledWith(17));
    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalled());
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
  });

  it('prepares the PNG on the first click and invokes native sharing synchronously on the second click', async () => {
    const nativeShare = vi.fn().mockResolvedValue(undefined);
    let resolveImage: ((blob: Blob) => void) | undefined;
    mockedGetShareImage.mockReturnValue(new Promise((resolve) => {
      resolveImage = resolve;
    }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    render(
      <ShareImageButton
        recordId={18}
        reportTitle="A股市场复盘"
        reportLanguage="zh"
      />,
    );

    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();
    expect(mockedGetShareImage).not.toHaveBeenCalled();
    expect(nativeShare).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(mockedGetShareImage).toHaveBeenCalledWith(18);
    expect(screen.getByRole('button', { name: '生成中...' })).toBeDisabled();
    expect(nativeShare).not.toHaveBeenCalled();

    await act(async () => {
      resolveImage?.(new Blob(['png'], { type: 'image/png' }));
    });

    expect(screen.getByRole('button', { name: '再次点击分享' })).toBeEnabled();
    expect(nativeShare).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '再次点击分享' }));
    expect(nativeShare).toHaveBeenCalledTimes(1);
    const sharePayload = nativeShare.mock.calls[0][0];
    expect(sharePayload.title).toBe('A股市场复盘');
    expect(sharePayload.files[0].name).toBe('A股市场复盘-18.png');
    expect(mockedGetShareImage).toHaveBeenCalledTimes(1);
  });

  it('downloads the PNG when native file sharing rejects', async () => {
    const nativeShare = vi.fn().mockRejectedValue(new Error('activation expired'));
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    render(
      <ShareImageButton
        recordId={20}
        reportTitle="A股市场复盘"
        reportLanguage="zh"
      />,
    );

    expect(mockedGetShareImage).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: '分享' }));

    expect(await screen.findByRole('button', { name: '再次点击分享' })).toBeEnabled();
    expect(nativeShare).not.toHaveBeenCalled();
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '再次点击分享' }));
    await waitFor(() => expect(nativeShare).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(1));
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
  });

  it('shows a retryable error state when image generation fails', async () => {
    mockedGetShareImage.mockRejectedValue(new Error('renderer unavailable'));

    render(
      <ShareImageButton
        recordId={19}
        reportTitle="中钨高新"
        reportLanguage="zh"
      />,
    );

    expect(mockedGetShareImage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(await screen.findByRole('button', { name: '重试' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(mockedGetShareImage).toHaveBeenCalledWith(19);
  });

  it('keeps the button hidden for an older desktop bridge without image rendering', () => {
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    Object.defineProperty(window, 'dsaDesktop', {
      configurable: true,
      value: { version: '1.0.0' },
    });

    render(
      <ShareImageButton
        recordId={23}
        reportTitle="桌面端报告"
        reportLanguage="zh"
      />,
    );

    expect(screen.queryByRole('button')).not.toBeInTheDocument();
    expect(mockedGetShareImage).not.toHaveBeenCalled();
  });

  it('renders and downloads share images through the desktop bridge', async () => {
    const renderShareImage = vi.fn().mockResolvedValue(
      new TextEncoder().encode('png').buffer,
    );
    Object.defineProperty(window, 'dsaDesktop', {
      configurable: true,
      value: { version: '3.30.0', renderShareImage },
    });

    render(
      <ShareImageButton
        recordId={24}
        reportTitle="桌面端报告"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    await waitFor(() => expect(renderShareImage).toHaveBeenCalledWith(24));
    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalled());
    expect(mockedGetShareImage).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
  });

  it('clears the previous success reset timer when switching to another record', async () => {
    vi.useFakeTimers();
    const nativeShare = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout');
    let resolveSecondImage: ((blob: Blob) => void) | undefined;
    mockedGetShareImage
      .mockResolvedValueOnce(new Blob(['a'], { type: 'image/png' }))
      .mockReturnValueOnce(new Promise((resolve) => {
        resolveSecondImage = resolve;
      }));

    const { rerender } = render(
      <ShareImageButton
        recordId={21}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );

    expect(mockedGetShareImage).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '分享' })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '分享' }));
      await Promise.resolve();
    });

    expect(mockedGetShareImage).toHaveBeenCalledWith(21);
    expect(nativeShare).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '再次点击分享' })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '再次点击分享' }));
      await Promise.resolve();
    });

    expect(nativeShare).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();

    rerender(
      <ShareImageButton
        recordId={22}
        reportTitle="报告B"
        reportLanguage="zh"
      />,
    );

    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();
    expect(mockedGetShareImage).not.toHaveBeenCalledWith(22);
    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(screen.getByRole('button', { name: '生成中...' })).toBeDisabled();
    await act(async () => {
      resolveSecondImage?.(new Blob(['b'], { type: 'image/png' }));
      await Promise.resolve();
    });

    expect(mockedGetShareImage).toHaveBeenCalledWith(22);
    expect(screen.getByRole('button', { name: '再次点击分享' })).toBeInTheDocument();
    expect(clearTimeoutSpy).toHaveBeenCalled();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '再次点击分享' }));
      await Promise.resolve();
    });

    expect(nativeShare).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(2300);
    });

    expect(screen.getByRole('button', { name: '分享' })).toBeInTheDocument();
  });

  it('ignores rapid synchronous double-clicks while share image generation is in flight', async () => {
    let resolveImage: ((blob: Blob) => void) | undefined;
    mockedGetShareImage.mockReturnValue(
      new Promise((resolve) => {
        resolveImage = resolve;
      }),
    );

    render(
      <ShareImageButton
        recordId={25}
        reportTitle="双点测试"
        reportLanguage="zh"
      />,
    );

    const shareButton = screen.getByRole('button', { name: '分享' });
    await act(async () => {
      shareButton.click();
      shareButton.click();
    });

    expect(mockedGetShareImage).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveImage?.(new Blob(['png'], { type: 'image/png' }));
      await Promise.resolve();
    });

    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(1));
  });

  it('ignores rapid synchronous double-clicks on ready state while navigator.share is pending', async () => {
    let resolveShare: (() => void) | undefined;
    const nativeShare = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => {
        resolveShare = resolve;
      }),
    );
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    render(
      <ShareImageButton
        recordId={26}
        reportTitle="原生分享防重"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    const readyButton = await screen.findByRole('button', { name: '再次点击分享' });

    await act(async () => {
      readyButton.click();
      readyButton.click();
    });

    expect(nativeShare).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveShare?.();
      await Promise.resolve();
    });

    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
  });

  it('ignores late navigator.share rejections after switching to another record', async () => {
    let rejectFirstShare: ((reason?: unknown) => void) | undefined;
    const nativeShare = vi.fn()
      .mockImplementationOnce(
        () => new Promise<void>((_, reject) => {
          rejectFirstShare = reject;
        }),
      )
      .mockResolvedValueOnce(undefined);
    mockedGetShareImage
      .mockResolvedValueOnce(new Blob(['a'], { type: 'image/png' }))
      .mockResolvedValueOnce(new Blob(['b'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    const { rerender } = render(
      <ShareImageButton
        recordId={27}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    fireEvent.click(await screen.findByRole('button', { name: '再次点击分享' }));
    expect(nativeShare).toHaveBeenCalledTimes(1);

    rerender(
      <ShareImageButton
        recordId={28}
        reportTitle="报告B"
        reportLanguage="zh"
      />,
    );

    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    await act(async () => {
      rejectFirstShare?.(new Error('share failed'));
      await Promise.resolve();
    });

    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    fireEvent.click(await screen.findByRole('button', { name: '再次点击分享' }));
    await waitFor(() => expect(nativeShare).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
  });

  it('does not trigger fallback download when navigator.share rejects after unmount', async () => {
    let rejectShare: ((reason?: unknown) => void) | undefined;
    const nativeShare = vi.fn().mockImplementation(
      () => new Promise<void>((_, reject) => {
        rejectShare = reject;
      }),
    );
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    const { unmount } = render(
      <ShareImageButton
        recordId={29}
        reportTitle="卸载拒绝测试"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    fireEvent.click(await screen.findByRole('button', { name: '再次点击分享' }));
    expect(nativeShare).toHaveBeenCalledTimes(1);

    unmount();

    await act(async () => {
      rejectShare?.(new Error('share failed after unmount'));
      await Promise.resolve();
    });

    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
  });

  it('does not schedule a reset timer when navigator.share resolves after unmount', async () => {
    let resolveShare: (() => void) | undefined;
    const nativeShare = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => {
        resolveShare = resolve;
      }),
    );
    mockedGetShareImage.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    const { unmount } = render(
      <ShareImageButton
        recordId={30}
        reportTitle="卸载完成测试"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    fireEvent.click(await screen.findByRole('button', { name: '再次点击分享' }));
    expect(nativeShare).toHaveBeenCalledTimes(1);

    vi.useFakeTimers();
    const setTimeoutSpy = vi.spyOn(window, 'setTimeout');

    unmount();
    setTimeoutSpy.mockClear();

    await act(async () => {
      resolveShare?.();
      await Promise.resolve();
    });

    expect(setTimeoutSpy.mock.calls.filter(([, delay]) => delay === 2200)).toHaveLength(0);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('resets loading state cleanly when switching A -> B -> A while image generation is in flight', async () => {
    let resolveFirstImage!: (blob: Blob) => void;
    mockedGetShareImage
      .mockImplementationOnce(
        () => new Promise<Blob>((resolve) => {
          resolveFirstImage = resolve;
        }),
      )
      .mockResolvedValueOnce(new Blob(['png-a2'], { type: 'image/png' }));

    const { rerender } = render(
      <ShareImageButton
        recordId={31}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(screen.getByRole('button', { name: '生成中...' })).toBeDisabled();

    rerender(
      <ShareImageButton
        recordId={32}
        reportTitle="报告B"
        reportLanguage="zh"
      />,
    );
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    rerender(
      <ShareImageButton
        recordId={31}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    await act(async () => {
      resolveFirstImage(new Blob(['stale-a'], { type: 'image/png' }));
      await Promise.resolve();
    });
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    await waitFor(() => expect(mockedGetShareImage).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(1));
  });

  it('resets loading state cleanly when switching A -> B -> A while navigator.share is pending', async () => {
    let rejectFirstShare!: (reason?: unknown) => void;
    const nativeShare = vi.fn().mockImplementationOnce(
      () => new Promise<void>((_, reject) => {
        rejectFirstShare = reject;
      }),
    );
    mockedGetShareImage
      .mockResolvedValueOnce(new Blob(['a1'], { type: 'image/png' }))
      .mockResolvedValueOnce(new Blob(['a2'], { type: 'image/png' }));
    Object.defineProperty(navigator, 'share', { configurable: true, value: nativeShare });
    Object.defineProperty(navigator, 'canShare', { configurable: true, value: () => true });

    const { rerender } = render(
      <ShareImageButton
        recordId={33}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    fireEvent.click(await screen.findByRole('button', { name: '再次点击分享' }));
    expect(screen.getByRole('button', { name: '生成中...' })).toBeDisabled();

    rerender(
      <ShareImageButton
        recordId={34}
        reportTitle="报告B"
        reportLanguage="zh"
      />,
    );
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    rerender(
      <ShareImageButton
        recordId={33}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    await act(async () => {
      rejectFirstShare(new Error('stale share error'));
      await Promise.resolve();
    });
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '分享' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(await screen.findByRole('button', { name: '再次点击分享' })).toBeEnabled();
  });

  it('shows a localized unavailable hint on HTTP 503 and clears it when retry succeeds', async () => {
    mockedGetShareImage
      .mockRejectedValueOnce({
        response: {
          status: 503,
          data: {
            detail: {
              error: 'share_image_unavailable',
              message: 'Share image rendering is unavailable on this server',
            },
          },
        },
      })
      .mockResolvedValueOnce(new Blob(['png'], { type: 'image/png' }));

    render(
      <ShareImageButton
        recordId={41}
        reportTitle="中钨高新"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    const retryButton = await screen.findByRole('button', { name: '重试' });
    expect(retryButton).toBeEnabled();

    const hint = screen.getByRole('status');
    expect(hint).toHaveTextContent('分享图服务暂不可用（渲染失败、缺少渲染组件或内容超长）');
    expect(retryButton).toHaveAttribute('aria-describedby', hint.id);

    fireEvent.click(retryButton);
    await waitFor(() => expect(mockedGetShareImage).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(1));
    expect(screen.getByRole('button', { name: '已生成' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('renders English unavailable hint on HTTP 503 and supports close button, Escape, and auto-dismiss', async () => {
    vi.useFakeTimers();
    mockedGetShareImage.mockRejectedValue({
      response: {
        status: 503,
        data: {
          detail: {
            error: 'share_image_unavailable',
            message: 'Share image rendering is unavailable on this server',
          },
        },
      },
    });

    render(
      <ShareImageButton
        recordId={42}
        reportTitle="AAPL"
        reportLanguage="en"
      />,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Share' }));
      await Promise.resolve();
      await Promise.resolve();
    });
    const retryButton = screen.getByRole('button', { name: 'Retry' });
    expect(retryButton).toBeEnabled();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Share image service unavailable (render failed, renderer missing, or report too long)',
    );

    // Explicit close button dismisses hint while keeping Retry active
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(retryButton).not.toHaveAttribute('aria-describedby');
    expect(retryButton).toBeEnabled();

    // Retry re-shows hint on another 503, and Escape on the focused control dismisses it
    await act(async () => {
      fireEvent.click(retryButton);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('status')).toBeInTheDocument();
    retryButton.focus();
    fireEvent.keyDown(retryButton, { key: 'Escape' });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();

    // Retry re-shows hint, and 6000ms timer auto-dismisses it so report content is not permanently covered
    await act(async () => {
      fireEvent.click(retryButton);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('status')).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6000);
    });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeEnabled();
  });

  it('clamps HTTP 503 hint horizontally and flips above the button when near the bottom of a scroll container', async () => {
    const originalInnerWidth = window.innerWidth;
    const originalInnerHeight = window.innerHeight;
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 360 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 600 });
    mockedGetShareImage.mockRejectedValue({
      response: { status: 503 },
    });

    let anchorLeft = 20;
    let anchorTop = 40;
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.getAttribute('data-testid') === 'home-dashboard-scroll') {
        return {
          x: 0,
          y: 20,
          left: 0,
          top: 20,
          right: 360,
          bottom: 500,
          width: 360,
          height: 480,
          toJSON: () => ({}),
        } as DOMRect;
      }
      if (this.getAttribute('role') === 'status') {
        return {
          x: anchorLeft,
          y: anchorTop + 46,
          left: anchorLeft,
          top: anchorTop + 46,
          right: anchorLeft + 240,
          bottom: anchorTop + 90,
          width: 240,
          height: 44,
          toJSON: () => ({}),
        } as DOMRect;
      }
      return {
        x: anchorLeft,
        y: anchorTop,
        left: anchorLeft,
        top: anchorTop,
        right: anchorLeft + 80,
        bottom: anchorTop + 40,
        width: 80,
        height: 40,
        toJSON: () => ({}),
      } as DOMRect;
    });

    try {
      render(
        <div data-testid="home-dashboard-scroll">
          <ShareImageButton
            recordId={44}
            reportTitle="大盘复盘"
            reportLanguage="zh"
          />
        </div>,
      );

      // Left-anchored button near top of scroll container stays at left: 0px and below button (top-full)
      fireEvent.click(screen.getByRole('button', { name: '分享' }));
      const hint = await screen.findByRole('status');
      expect(hint.style.left).toBe('0px');
      expect(hint.className).toContain('top-full');

      // Right-anchored button scrolled near bottom of container shifts left (-148px) and flips above button (bottom-full)
      anchorLeft = 260;
      anchorTop = 445;
      act(() => {
        window.dispatchEvent(new Event('resize'));
      });
      expect(hint.style.left).toBe('-148px');
      expect(hint.className).toContain('bottom-full');
      // Ordinary Tooltip portal is suppressed while the 503 hint is visible so it never overlaps
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
    } finally {
      rectSpy.mockRestore();
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: originalInnerWidth });
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: originalInnerHeight });
    }
  });

  it('does not show server 503 renderer-unavailable hint when desktop bridge rendering fails', async () => {
    const renderShareImage = vi.fn().mockRejectedValue({
      response: { status: 503 },
    });
    Object.defineProperty(window, 'dsaDesktop', {
      configurable: true,
      value: { version: '3.30.0', renderShareImage },
    });

    render(
      <ShareImageButton
        recordId={43}
        reportTitle="桌面端报告"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));
    expect(await screen.findByRole('button', { name: '重试' })).toBeEnabled();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('restores button focus after disabled loading blur so first Escape dismisses HTTP 503 hint before closing Drawer', async () => {
    const onDrawerClose = vi.fn();
    let rejectShareImage!: (reason?: unknown) => void;
    mockedGetShareImage.mockImplementationOnce(
      () =>
        new Promise<Blob>((_resolve, reject) => {
          rejectShareImage = reject;
        }),
    );

    render(
      <UiLanguageProvider>
        <Drawer isOpen onClose={onDrawerClose} title="完整报告">
          <ShareImageButton
            recordId={45}
            reportTitle="中钨高新"
            reportLanguage="zh"
          />
        </Drawer>
      </UiLanguageProvider>,
    );

    const shareButton = screen.getByRole('button', { name: '分享' });
    act(() => {
      shareButton.focus();
      fireEvent.click(shareButton);
    });
    expect(screen.getByRole('button', { name: '生成中...' })).toBeDisabled();

    // Simulate real Chromium behavior: disabling a focused native <button> drops focus to document.body
    act(() => {
      document.body.tabIndex = -1;
      document.body.focus();
      document.body.removeAttribute('tabindex');
    });
    expect(document.activeElement).toBe(document.body);

    await act(async () => {
      rejectShareImage({ response: { status: 503 } });
      await Promise.resolve();
      await Promise.resolve();
    });

    const retryButton = screen.getByRole('button', { name: '重试' });
    expect(retryButton).toBeEnabled();
    expect(document.activeElement).toBe(retryButton);
    expect(screen.getByRole('status')).toBeInTheDocument();

    // First Escape on real document.activeElement dismisses only the 503 hint, keeping Drawer open
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(onDrawerClose).not.toHaveBeenCalled();

    // Subsequent Escape on real document.activeElement closes the Drawer normally
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(onDrawerClose).toHaveBeenCalledTimes(1);
  });

  it('does not steal focus or intercept Escape from external controls or a foreground Drawer during HTTP 503', async () => {
    const onDrawerClose = vi.fn();
    const onAutocompleteEscape = vi.fn();
    let rejectShareImage!: (reason?: unknown) => void;
    mockedGetShareImage.mockImplementationOnce(
      () =>
        new Promise<Blob>((_resolve, reject) => {
          rejectShareImage = reject;
        }),
    );

    const { rerender } = render(
      <UiLanguageProvider>
        <div>
          <input
            aria-label="股票搜索"
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                onAutocompleteEscape();
              }
            }}
          />
          <ShareImageButton
            recordId={46}
            reportTitle="背景报告"
            reportLanguage="zh"
          />
          <Drawer isOpen={false} onClose={onDrawerClose} title="前台抽屉">
            <p>抽屉正文</p>
          </Drawer>
        </div>
      </UiLanguageProvider>,
    );

    const shareButton = screen.getByRole('button', { name: '分享' });
    act(() => {
      shareButton.focus();
      fireEvent.click(shareButton);
      document.body.tabIndex = -1;
      document.body.focus();
      document.body.removeAttribute('tabindex');
    });

    // User moves focus to the search input while the share request is still in flight
    const searchInput = screen.getByLabelText('股票搜索');
    act(() => {
      searchInput.focus();
    });
    expect(document.activeElement).toBe(searchInput);

    await act(async () => {
      rejectShareImage({ response: { status: 503 } });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByRole('button', { name: '重试' })).toBeEnabled();
    expect(screen.getByRole('status')).toBeInTheDocument();
    // Focus stays on the search input rather than being stolen back to the Retry button
    expect(document.activeElement).toBe(searchInput);

    // Non-dialog external popup/autocomplete receives Escape unhindered via document.activeElement
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(onAutocompleteEscape).toHaveBeenCalledTimes(1);

    rerender(
      <UiLanguageProvider>
        <div>
          <input
            aria-label="股票搜索"
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                onAutocompleteEscape();
              }
            }}
          />
          <ShareImageButton
            recordId={46}
            reportTitle="背景报告"
            reportLanguage="zh"
          />
          <Drawer isOpen onClose={onDrawerClose} title="前台抽屉">
            <p>抽屉正文</p>
          </Drawer>
        </div>
      </UiLanguageProvider>,
    );

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onDrawerClose).toHaveBeenCalledTimes(1);
  });

  it('localizes HTTP 503 hint and close button aria-label in Korean when reportLanguage is ko', async () => {
    mockedGetShareImage.mockRejectedValueOnce({
      response: { status: 503 },
    });

    render(
      <ShareImageButton
        recordId={47}
        reportTitle="삼성전자"
        reportLanguage="ko"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '공유' }));
    expect(await screen.findByRole('button', { name: '다시 시도' })).toBeEnabled();
    expect(screen.getByRole('status')).toHaveTextContent(
      '공유 이미지 서비스를 사용할 수 없습니다 (렌더링 실패, 렌더러 미설치 또는 보고서 길이 초과)',
    );
    fireEvent.click(screen.getByRole('button', { name: '닫기' }));
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('preserves pending focus restoration on record B when a stale record A request resolves first, and restores Retry focus when dismissing from inside the popover', async () => {
    vi.useFakeTimers();
    let resolveRecordA!: (blob: Blob) => void;
    let rejectRecordB!: (reason?: unknown) => void;
    mockedGetShareImage
      .mockImplementationOnce(
        () =>
          new Promise<Blob>((resolve) => {
            resolveRecordA = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<Blob>((_resolve, reject) => {
            rejectRecordB = reject;
          }),
      )
      .mockRejectedValueOnce({ response: { status: 503 } });

    const { rerender } = render(
      <ShareImageButton
        recordId={51}
        reportTitle="报告A"
        reportLanguage="zh"
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '分享' }));

    rerender(
      <ShareImageButton
        recordId={52}
        reportTitle="报告B"
        reportLanguage="zh"
      />,
    );

    const shareB = screen.getByRole('button', { name: '分享' });
    act(() => {
      shareB.focus();
      fireEvent.click(shareB);
      document.body.tabIndex = -1;
      document.body.focus();
      document.body.removeAttribute('tabindex');
    });
    expect(document.activeElement).toBe(document.body);

    // Stale record A settles first; must NOT clear record B's pending focus restoration
    await act(async () => {
      resolveRecordA(new Blob(['stale-a'], { type: 'image/png' }));
      await Promise.resolve();
    });

    await act(async () => {
      rejectRecordB({ response: { status: 503 } });
      await Promise.resolve();
      await Promise.resolve();
    });

    const retryButton = screen.getByRole('button', { name: '重试' });
    expect(document.activeElement).toBe(retryButton);

    // Move keyboard focus onto the popover Close button; clicking Close restores focus to Retry
    const closeButton = screen.getByRole('button', { name: '关闭' });
    act(() => {
      closeButton.focus();
    });
    expect(document.activeElement).toBe(closeButton);
    fireEvent.click(closeButton);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(retryButton);

    // Re-trigger 503, focus Close button, and verify 6000ms auto-dismiss also restores focus to Retry
    await act(async () => {
      fireEvent.click(retryButton);
      await Promise.resolve();
      await Promise.resolve();
    });
    const closeButtonAgain = screen.getByRole('button', { name: '关闭' });
    act(() => {
      closeButtonAgain.focus();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6000);
    });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(retryButton);
  });
});
