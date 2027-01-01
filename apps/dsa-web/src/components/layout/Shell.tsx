import type React from 'react';
import { useEffect, useRef, useState } from 'react';
import { Menu, Search } from 'lucide-react';
import { Outlet } from 'react-router-dom';
import { Drawer } from '../common/Drawer';
import { SidebarNav } from './SidebarNav';
import { CommandPalette } from './CommandPalette';
import { DesktopUpdateIndicator } from './DesktopUpdateIndicator';
import { cn } from '../../utils/cn';
import { ThemeToggle } from '../theme/ThemeToggle';
import { UiLanguageToggle } from '../i18n/UiLanguageToggle';
import { useUiLanguage } from '../../contexts/UiLanguageContext';

type ShellProps = {
  children?: React.ReactNode;
};

const FOCUS_REVEAL_CLEARANCE_PX = 8;
const MODAL_OR_DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"], [aria-modal="true"]';

function isFixedStickyOrModalDescendant(target: Element, boundary: HTMLElement): boolean {
  if (target.closest(MODAL_OR_DIALOG_SELECTOR)) {
    return true;
  }

  let current: Element | null = target;
  while (current && current !== boundary) {
    const position = window.getComputedStyle(current).position;
    if (position === 'fixed' || position === 'sticky') {
      return true;
    }
    current = current.parentElement;
  }

  return false;
}

function isHandledByInnerVerticalScroller(
  target: Element,
  targetRect: DOMRect,
  boundary: HTMLElement,
  minVisibleTop: number,
): boolean {
  let current: HTMLElement | null = target.parentElement;
  while (current && current !== boundary) {
    const overflowY = window.getComputedStyle(current).overflowY;
    const isScrollContainer =
      (overflowY === 'auto' || overflowY === 'scroll') &&
      current.scrollHeight > current.clientHeight + 1;

    if (isScrollContainer) {
      const containerRect = current.getBoundingClientRect();
      // Skip outer window scrolling when the target lives inside an inner scroll
      // region that already begins below the sticky utility bar, or when the
      // target is clipped above that inner scroll container's viewport.
      if (containerRect.top >= minVisibleTop || targetRect.top < containerRect.top - 1) {
        return true;
      }
    }

    current = current.parentElement;
  }

  return false;
}

export const Shell: React.FC<ShellProps> = ({ children }) => {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const utilityBarRef = useRef<HTMLElement | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const isPointerDownRef = useRef(false);
  const collapsed = false;
  const { t } = useUiLanguage();

  useEffect(() => {
    const markPointerDown = () => {
      isPointerDownRef.current = true;
    };
    const clearPointerDown = () => {
      isPointerDownRef.current = false;
    };

    window.addEventListener('pointerdown', markPointerDown, true);
    window.addEventListener('mousedown', markPointerDown, true);
    window.addEventListener('pointerup', clearPointerDown, true);
    window.addEventListener('mouseup', clearPointerDown, true);
    window.addEventListener('pointercancel', clearPointerDown, true);
    window.addEventListener('contextmenu', clearPointerDown, true);
    window.addEventListener('keydown', clearPointerDown, true);
    window.addEventListener('blur', clearPointerDown);

    return () => {
      window.removeEventListener('pointerdown', markPointerDown, true);
      window.removeEventListener('mousedown', markPointerDown, true);
      window.removeEventListener('pointerup', clearPointerDown, true);
      window.removeEventListener('mouseup', clearPointerDown, true);
      window.removeEventListener('pointercancel', clearPointerDown, true);
      window.removeEventListener('contextmenu', clearPointerDown, true);
      window.removeEventListener('keydown', clearPointerDown, true);
      window.removeEventListener('blur', clearPointerDown);
    };
  }, []);

  const handleMainFocusCapture = (event: React.FocusEvent<HTMLElement>) => {
    if (isPointerDownRef.current) {
      return;
    }

    const utilityBar = utilityBarRef.current;
    const mainEl = mainRef.current;
    const target = event.target;
    if (!utilityBar || !mainEl || !(target instanceof Element) || target === mainEl || !mainEl.contains(target)) {
      return;
    }

    const currentScrollY = window.scrollY ?? window.pageYOffset ?? 0;
    if (currentScrollY <= 0) {
      return;
    }

    const barRect = utilityBar.getBoundingClientRect();
    if (barRect.height <= 0 || barRect.bottom <= 0) {
      return;
    }

    const targetRect = target.getBoundingClientRect();
    if (targetRect.width === 0 && targetRect.height === 0) {
      return;
    }

    const occlusionTop = Math.max(0, barRect.top);
    const minVisibleTop = barRect.bottom + FOCUS_REVEAL_CLEARANCE_PX;
    if (targetRect.top >= minVisibleTop || targetRect.bottom <= occlusionTop) {
      return;
    }

    if (
      isFixedStickyOrModalDescendant(target, mainEl) ||
      isHandledByInnerVerticalScroller(target, targetRect, mainEl, minVisibleTop)
    ) {
      return;
    }

    const scrollDelta = Math.max(-currentScrollY, Math.floor(targetRect.top - minVisibleTop));
    if (scrollDelta < 0 && typeof window.scrollBy === 'function') {
      window.scrollBy(0, scrollDelta);
    }
  };

  useEffect(() => {
    if (!mobileOpen) {
      return undefined;
    }

    const handleResize = () => {
      if (window.innerWidth >= 1024) {
        setMobileOpen(false);
      }
    };

    window.addEventListener('resize', handleResize);
    return () => {
      window.removeEventListener('resize', handleResize);
    };
  }, [mobileOpen]);

  return (
    <div>
      <div
        className="min-h-screen bg-background text-foreground"
        aria-hidden={paletteOpen ? true : undefined}
        inert={paletteOpen || undefined}
      >
        <div className="mx-auto flex min-h-screen w-full max-w-[1680px] px-3 sm:px-4 lg:px-5">
          <aside
            className={cn(
              'sticky top-4 z-40 my-4 hidden shrink-0 flex-col overflow-visible rounded-[1.5rem] border border-[var(--shell-sidebar-border)] bg-card/72 p-2.5 shadow-soft-card backdrop-blur-sm transition-[width] duration-200 lg:flex',
              'max-h-[calc(100vh-2rem)] self-start',
              collapsed ? 'w-[64px]' : 'w-[136px]'
            )}
            aria-label={t('layout.desktopSidebar')}
          >
            <SidebarNav collapsed={collapsed} variant="rail" onNavigate={() => setMobileOpen(false)} />
          </aside>

          <div className="flex min-h-screen min-w-0 flex-1 flex-col lg:pl-3">
            <header
              ref={utilityBarRef}
              data-testid="shell-utility-bar"
              className="sticky top-0 z-40 -mx-3 flex min-h-[4.25rem] shrink-0 items-center justify-between gap-2 bg-background/92 px-3 py-3 backdrop-blur-md sm:-mx-4 sm:min-h-[4.5rem] sm:px-4 lg:mx-0 lg:min-h-14 lg:px-0 lg:py-2"
            >
              <button
                type="button"
                onClick={() => setMobileOpen(true)}
                className="inline-flex h-10 w-10 items-center justify-center rounded-xl border border-border/70 bg-card/85 text-secondary-text shadow-soft-card backdrop-blur-md transition-colors hover:bg-hover hover:text-foreground lg:hidden"
                aria-label={t('layout.openNav')}
              >
                <Menu className="h-5 w-5" />
              </button>
              <div className="ml-auto flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setPaletteOpen(true)}
                  aria-label={t('palette.open')}
                  className="hidden sm:inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl border border-border/70 bg-card/85 px-2.5 py-1.5 text-xs font-medium text-secondary-text shadow-soft-card backdrop-blur-md transition-colors hover:bg-hover hover:text-foreground"
                >
                  <Search className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('palette.triggerLabel')}</span>
                  <kbd className="rounded border border-border/70 bg-background/70 px-1 py-0.5 font-mono text-[10px] text-muted-text">
                    ⌘K
                  </kbd>
                </button>
                <DesktopUpdateIndicator />
                <div className="flex items-center gap-2 lg:hidden">
                  <UiLanguageToggle />
                  <ThemeToggle />
                </div>
              </div>
            </header>

            <main
              ref={mainRef}
              onFocusCapture={handleMainFocusCapture}
              className="min-h-0 min-w-0 flex-1 pb-3 sm:pb-4 touch-pan-y"
            >
              {children ?? <Outlet />}
            </main>
          </div>
        </div>

        <Drawer
          isOpen={mobileOpen}
          onClose={() => setMobileOpen(false)}
          title={t('layout.navMenu')}
          width="max-w-xs"
          zIndex={90}
          side="left"
        >
          <SidebarNav onNavigate={() => setMobileOpen(false)} />
        </Drawer>
      </div>

      <CommandPalette
        isOpen={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onToggle={() => setPaletteOpen((prev) => !prev)}
      />
    </div>
  );
};
