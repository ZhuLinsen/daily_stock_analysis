import type React from 'react';
import { useEffect, useState } from 'react';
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

export const Shell: React.FC<ShellProps> = ({ children }) => {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const collapsed = false;
  const { t } = useUiLanguage();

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

            <main className="min-h-0 min-w-0 flex-1 pb-3 sm:pb-4 touch-pan-y">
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
