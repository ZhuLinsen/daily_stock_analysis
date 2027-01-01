import type React from 'react';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Check, Loader2, Share2, TriangleAlert, X } from 'lucide-react';
import { getParsedApiError } from '../../api/error';
import { historyApi } from '../../api/history';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type { ReportLanguage } from '../../types/analysis';
import { getReportText, normalizeReportLanguage } from '../../utils/reportLanguage';
import { Tooltip } from '../common/Tooltip';

type DesktopWindow = Window & {
  dsaDesktop?: {
    renderShareImage?: (recordId: number) => Promise<ArrayBuffer>;
  };
};

type ShareState = 'idle' | 'loading' | 'ready' | 'success' | 'error';
type ShareErrorKind = 'generic' | 'unavailable';

const UNAVAILABLE_HINT_AUTO_DISMISS_MS = 6000;
const UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX = 8;
const UNAVAILABLE_HINT_GAP_PX = 6;

const findHintBoundaryContainer = (element: HTMLElement): HTMLElement | null => {
  const dialogEl = element.closest<HTMLElement>('[role="dialog"]');
  if (dialogEl) {
    let cursor: HTMLElement | null = element.parentElement;
    while (cursor && cursor !== dialogEl) {
      if (cursor.classList.contains('overflow-y-auto') || cursor.classList.contains('overflow-auto')) {
        return cursor;
      }
      cursor = cursor.parentElement;
    }
    return dialogEl;
  }
  return element.closest<HTMLElement>('[data-testid="home-dashboard-scroll"]');
};

interface ShareImageButtonProps {
  recordId?: number;
  reportTitle: string;
  reportLanguage?: ReportLanguage;
  className?: string;
}

const safeFilenamePart = (value: string): string => {
  const normalized = value.trim().replace(/[\\/:*?"<>|]+/g, '-').replace(/\s+/g, '-');
  return normalized.slice(0, 72) || 'report';
};

const downloadBlob = (blob: Blob, filename: string): void => {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
};

export const ShareImageButton: React.FC<ShareImageButtonProps> = ({
  recordId,
  reportTitle,
  reportLanguage,
  className = '',
}) => {
  const desktopRuntime = typeof window !== 'undefined' ? (window as DesktopWindow).dsaDesktop : undefined;
  const renderDesktopShareImage = desktopRuntime?.renderShareImage;
  const activeRecordId = desktopRuntime && !renderDesktopShareImage ? undefined : recordId;
  const { language: uiLanguage } = useUiLanguage();
  const normalizedLanguage = normalizeReportLanguage(reportLanguage ?? uiLanguage);
  const text = getReportText(normalizedLanguage);
  const unavailableHintId = useId();
  const [prevRecordId, setPrevRecordId] = useState<number | undefined>(activeRecordId);
  const [state, setState] = useState<ShareState>('idle');
  const [errorKind, setErrorKind] = useState<ShareErrorKind | null>(null);
  const [hintDismissed, setHintDismissed] = useState(false);
  const [hintOffsetLeft, setHintOffsetLeft] = useState(0);
  const [hintPlacement, setHintPlacement] = useState<'bottom' | 'top'>('bottom');

  if (prevRecordId !== activeRecordId) {
    setPrevRecordId(activeRecordId);
    setState('idle');
    setErrorKind(null);
    setHintDismissed(false);
    setHintOffsetLeft(0);
    setHintPlacement('bottom');
  }

  const wrapperRef = useRef<HTMLSpanElement | null>(null);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const hintRef = useRef<HTMLDivElement | null>(null);
  const shouldRestoreFocusRef = useRef(false);
  const resetTimerRef = useRef<number | null>(null);
  const hintTimerRef = useRef<number | null>(null);
  const loadTokenRef = useRef(0);
  const inFlightRef = useRef<{ recordId: number; token: number } | null>(null);
  const cachedImageRef = useRef<{ recordId: number; blob: Blob } | null>(null);
  const clearResetTimer = useCallback(() => {
    if (resetTimerRef.current !== null) {
      window.clearTimeout(resetTimerRef.current);
      resetTimerRef.current = null;
    }
  }, []);

  const clearHintTimer = useCallback(() => {
    if (hintTimerRef.current !== null) {
      window.clearTimeout(hintTimerRef.current);
      hintTimerRef.current = null;
    }
  }, []);

  const dismissUnavailableHint = useCallback(() => {
    clearHintTimer();
    const shouldRefocusButton =
      typeof document !== 'undefined'
      && Boolean(hintRef.current && document.activeElement && hintRef.current.contains(document.activeElement));
    if (shouldRefocusButton) {
      buttonRef.current?.focus({ preventScroll: true });
    }
    setHintDismissed(true);
  }, [clearHintTimer]);

  const scheduleReset = useCallback((actionToken: number) => {
    clearResetTimer();
    resetTimerRef.current = window.setTimeout(() => {
      resetTimerRef.current = null;
      if (loadTokenRef.current === actionToken) {
        setState('idle');
        setErrorKind(null);
        setHintDismissed(false);
      }
    }, 2200);
  }, [clearResetTimer]);

  useEffect(() => {
    clearResetTimer();
    clearHintTimer();
    shouldRestoreFocusRef.current = false;
    loadTokenRef.current += 1;
    inFlightRef.current = null;
    cachedImageRef.current = null;

    return () => {
      clearResetTimer();
      clearHintTimer();
      loadTokenRef.current += 1;
      inFlightRef.current = null;
    };
  }, [activeRecordId, clearHintTimer, clearResetTimer]);

  const handleShare = useCallback(async () => {
    if (
      activeRecordId === undefined
      || state === 'loading'
      || inFlightRef.current?.recordId === activeRecordId
    ) {
      return;
    }
    clearResetTimer();
    clearHintTimer();

    const actionToken = loadTokenRef.current + 1;
    loadTokenRef.current = actionToken;
    inFlightRef.current = { recordId: activeRecordId, token: actionToken };

    try {
      let blob = cachedImageRef.current?.recordId === activeRecordId
        ? cachedImageRef.current.blob
        : null;
      let generatedNow = false;

      if (!blob) {
        shouldRestoreFocusRef.current = true;
        setErrorKind(null);
        setHintDismissed(false);
        setHintOffsetLeft(0);
        setHintPlacement('bottom');
        setState('loading');
        try {
          if (renderDesktopShareImage) {
            const pngBytes = await renderDesktopShareImage(activeRecordId);
            blob = new Blob([pngBytes], { type: 'image/png' });
          } else {
            blob = await historyApi.getShareImage(activeRecordId);
          }
        } catch (error) {
          if (loadTokenRef.current !== actionToken) return;
          console.error('Generate share image failed:', error);
          const isRendererUnavailable = !renderDesktopShareImage && getParsedApiError(error).status === 503;
          if (isRendererUnavailable) {
            setHintDismissed(false);
            setHintOffsetLeft(0);
            setHintPlacement('bottom');
            setErrorKind('unavailable');
            hintTimerRef.current = window.setTimeout(() => {
              hintTimerRef.current = null;
              if (loadTokenRef.current === actionToken) {
                dismissUnavailableHint();
              }
            }, UNAVAILABLE_HINT_AUTO_DISMISS_MS);
          } else {
            setErrorKind('generic');
            shouldRestoreFocusRef.current = false;
          }
          setState('error');
          return;
        }
        if (loadTokenRef.current !== actionToken) return;
        shouldRestoreFocusRef.current = false;
        cachedImageRef.current = { recordId: activeRecordId, blob };
        generatedNow = true;
      }

      const filename = `${safeFilenamePart(reportTitle)}-${activeRecordId}.png`;
      const file = new File([blob], filename, { type: 'image/png' });
      const canShareFile = typeof navigator.share === 'function'
        && typeof navigator.canShare === 'function'
        && navigator.canShare({ files: [file] });

      // A file cannot be shared before it exists, while navigator.share() must run
      // inside a transient user-activation event. Prepare on the first click and
      // let the next click invoke native sharing synchronously.
      if (generatedNow && canShareFile) {
        setState('ready');
        return;
      }

      setErrorKind(null);
      setHintDismissed(false);
      setState('loading');
      try {
        if (canShareFile) {
          try {
            await navigator.share({
              files: [file],
              title: reportTitle,
            });
          } catch (error) {
            if (loadTokenRef.current !== actionToken) return;
            if (error instanceof DOMException && error.name === 'AbortError') {
              setState('ready');
              return;
            }
            console.warn('Native file sharing failed; falling back to download:', error);
            downloadBlob(blob, filename);
          }
          if (loadTokenRef.current !== actionToken) return;
        } else {
          downloadBlob(blob, filename);
        }

        setState('success');
        scheduleReset(actionToken);
      } catch (error) {
        if (loadTokenRef.current !== actionToken) return;
        console.error('Generate share image failed:', error);
        setErrorKind('generic');
        setState('error');
      }
    } finally {
      if (inFlightRef.current?.token === actionToken) {
        inFlightRef.current = null;
      }
    }
  }, [activeRecordId, clearHintTimer, clearResetTimer, dismissUnavailableHint, renderDesktopShareImage, reportTitle, scheduleReset, state]);

  const isUnavailableHintVisible = state === 'error' && errorKind === 'unavailable' && !hintDismissed;
  const unavailableHint = text.shareImageUnavailableHint;

  const updateHintPosition = useCallback(() => {
    const wrapperEl = wrapperRef.current;
    const hintEl = hintRef.current;
    if (!wrapperEl || !hintEl || typeof window === 'undefined') {
      return;
    }
    const anchorRect = wrapperEl.getBoundingClientRect();
    const hintRect = hintEl.getBoundingClientRect();
    const hintWidth = hintRect.width || hintEl.offsetWidth;
    const hintHeight = hintRect.height || hintEl.offsetHeight;
    const boundaryContainer = findHintBoundaryContainer(wrapperEl);
    const containerRect = boundaryContainer?.getBoundingClientRect();

    if (hintWidth > 0) {
      const minLeft = Math.max(
        UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
        containerRect ? containerRect.left + UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX : UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
      );
      const maxRight = Math.min(
        window.innerWidth - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
        containerRect && containerRect.width > 0
          ? containerRect.right - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX
          : window.innerWidth - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
      );
      let desiredLeft = anchorRect.left;
      if (desiredLeft + hintWidth > maxRight) {
        desiredLeft = maxRight - hintWidth;
      }
      if (desiredLeft < minLeft) {
        desiredLeft = minLeft;
      }
      const nextOffset = Math.round(desiredLeft - anchorRect.left);
      setHintOffsetLeft((prev) => (prev === nextOffset ? prev : nextOffset));
    }

    if (hintHeight > 0) {
      const visibleTop = Math.max(
        UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
        containerRect && containerRect.height > 0
          ? containerRect.top + UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX
          : UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
      );
      const visibleBottom = Math.min(
        window.innerHeight - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
        containerRect && containerRect.height > 0
          ? containerRect.bottom - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX
          : window.innerHeight - UNAVAILABLE_HINT_VIEWPORT_MARGIN_PX,
      );
      const spaceBelow = visibleBottom - anchorRect.bottom;
      const spaceAbove = anchorRect.top - visibleTop;
      const nextPlacement: 'bottom' | 'top' =
        spaceBelow < hintHeight + UNAVAILABLE_HINT_GAP_PX && spaceAbove > spaceBelow
          ? 'top'
          : 'bottom';
      setHintPlacement((prev) => (prev === nextPlacement ? prev : nextPlacement));
    }
  }, []);

  useLayoutEffect(() => {
    if (!isUnavailableHintVisible) {
      return undefined;
    }
    if (shouldRestoreFocusRef.current && typeof document !== 'undefined') {
      shouldRestoreFocusRef.current = false;
      const wrapperEl = wrapperRef.current;
      const buttonEl = buttonRef.current;
      if (wrapperEl && buttonEl) {
        const ownDialog = wrapperEl.closest('[role="dialog"]');
        const openDialogs = document.querySelectorAll('[role="dialog"]');
        const topmostDialog = openDialogs.length > 0 ? openDialogs[openDialogs.length - 1] : null;
        const isBlockedByForegroundDialog = Boolean(topmostDialog && !topmostDialog.contains(wrapperEl));
        const activeEl = document.activeElement;
        const focusDroppedToNeutral =
          !activeEl
          || activeEl === document.body
          || activeEl === document.documentElement
          || (ownDialog !== null && activeEl === ownDialog)
          || wrapperEl.contains(activeEl);
        if (!isBlockedByForegroundDialog && focusDroppedToNeutral) {
          buttonEl.focus({ preventScroll: true });
        }
      }
    }
    updateHintPosition();
    window.addEventListener('resize', updateHintPosition);
    window.addEventListener('scroll', updateHintPosition, true);
    return () => {
      window.removeEventListener('resize', updateHintPosition);
      window.removeEventListener('scroll', updateHintPosition, true);
    };
  }, [isUnavailableHintVisible, unavailableHint, updateHintPosition]);

  const handleWrapperKeyDown = useCallback((event: React.KeyboardEvent<HTMLSpanElement>) => {
    if (isUnavailableHintVisible && event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      dismissUnavailableHint();
    }
  }, [dismissUnavailableHint, isUnavailableHintVisible]);

  if (activeRecordId === undefined) return null;

  const buttonLabel = state === 'loading'
    ? text.generatingShareImage
    : state === 'ready'
      ? text.shareImageReadyToShare
    : state === 'success'
      ? text.shareImageReady
      : state === 'error'
        ? text.shareImageFailed
        : text.generateShareImage;

  return (
    <span ref={wrapperRef} onKeyDown={handleWrapperKeyDown} className="relative inline-flex shrink-0">
      <Tooltip content={buttonLabel} disabled={isUnavailableHintVisible}>
        <span className="inline-flex shrink-0">
          <button
            ref={buttonRef}
            type="button"
            onClick={() => void handleShare()}
            disabled={state === 'loading'}
            className={`home-surface-button flex h-10 shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-lg px-3 text-sm font-medium text-secondary-text hover:text-foreground disabled:opacity-50 ${className}`}
            aria-label={buttonLabel}
            aria-describedby={isUnavailableHintVisible ? unavailableHintId : undefined}
          >
            {state === 'loading' ? <Loader2 className="h-5 w-5 animate-spin" aria-hidden="true" /> : null}
            {state === 'success' ? <Check className="h-5 w-5 text-success" aria-hidden="true" /> : null}
            {state === 'error' ? <TriangleAlert className="h-5 w-5 text-danger" aria-hidden="true" /> : null}
            {state === 'idle' || state === 'ready' ? <Share2 className="h-5 w-5" aria-hidden="true" /> : null}
            <span>{buttonLabel}</span>
          </button>
        </span>
      </Tooltip>
      {isUnavailableHintVisible ? (
        <div
          ref={hintRef}
          id={unavailableHintId}
          role="status"
          style={{ left: `${hintOffsetLeft}px` }}
          className={`absolute z-20 flex w-max max-w-[min(18rem,calc(100vw-1rem))] items-start gap-1.5 rounded-lg border border-warning/35 bg-card/95 px-2.5 py-1.5 text-left text-xs leading-relaxed text-warning shadow-soft-card backdrop-blur-md ${
            hintPlacement === 'top' ? 'bottom-full mb-1.5' : 'top-full mt-1.5'
          }`}
        >
          <span className="min-w-0 flex-1 break-words">{unavailableHint}</span>
          <button
            type="button"
            onClick={dismissUnavailableHint}
            aria-label={text.dismiss}
            className="-mr-1 -mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded text-warning/80 transition-colors hover:bg-warning/15 hover:text-warning"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      ) : null}
    </span>
  );
};
