// @vitest-environment node

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

describe('shell sticky utility bar scroll-padding-top styles', () => {
  it('defines responsive --shell-utility-bar-offset tokens in the same unlayered scope as :root', () => {
    const css = readFileSync(resolve(__dirname, '..', 'src', 'index.css'), 'utf8');
    const baseTokenIndex = css.indexOf('--shell-utility-bar-offset: 4.75rem;');
    const smMatch = css.match(
      /@media\s*\(min-width:\s*40rem\)\s*\{\s*:root\s*\{\s*--shell-utility-bar-offset:\s*5rem;\s*\}\s*\}/,
    );
    const lgMatch = css.match(
      /@media\s*\(min-width:\s*64rem\)\s*\{\s*:root\s*\{\s*--shell-utility-bar-offset:\s*4rem;\s*\}\s*\}/,
    );
    const layerBaseIndex = css.indexOf('@layer base {');

    expect(baseTokenIndex).toBeGreaterThanOrEqual(0);
    expect(smMatch?.index).toBeDefined();
    expect(lgMatch?.index).toBeDefined();
    expect(layerBaseIndex).toBeGreaterThan(baseTokenIndex);
    // Responsive overrides must stay unlayered (before @layer base) and in ascending breakpoint order.
    expect(smMatch!.index!).toBeGreaterThan(baseTokenIndex);
    expect(lgMatch!.index!).toBeGreaterThan(smMatch!.index!);
    expect(lgMatch!.index!).toBeLessThan(layerBaseIndex);
  });

  it('applies scroll-padding-top using --shell-utility-bar-offset on html in @layer base', () => {
    const css = readFileSync(resolve(__dirname, '..', 'src', 'index.css'), 'utf8');
    const baseLayerBlock = css.match(/@layer base\s*\{([\s\S]*?)\n\}/);

    expect(baseLayerBlock?.[1]).toMatch(
      /html\s*\{\s*scroll-padding-top:\s*var\(--shell-utility-bar-offset\);\s*\}/,
    );
  });
});
