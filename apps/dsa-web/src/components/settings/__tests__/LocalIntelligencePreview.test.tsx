import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import apiClient from '../../../api';
import { LocalIntelligencePreview } from '../LocalIntelligencePreview';
import { UiLanguageProvider } from '../../../contexts/UiLanguageContext';
import { UI_LANGUAGE_STORAGE_KEY } from '../../../utils/uiLanguage';

vi.mock('../../../api', () => ({ default: { get: vi.fn() } }));

describe('LocalIntelligencePreview', () => {
  it('uses the saved directory and renders untrusted text safely', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: {
      enabled: true, scanned_files: 1, excluded: [{ file: 'old.md', reason: 'publication_outside_window' }],
      items: [{ file: '2026-11-29.md', section: 'Company', text: '<script>bad()</script>', urls: [],
        document_date: '2026-11-29', published_date: null, author_commentary: 'Pending approval', evidence_type: 'unverified_secondary_report' }],
    } });
    const { container } = render(<UiLanguageProvider><LocalIntelligencePreview /></UiLanguageProvider>);
    expect(screen.getByRole('button', { name: 'Preview import' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Preview symbol'), { target: { value: '000002.SZ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview import' }));
    expect(await screen.findByText('Read 1 files; selected 1 evidence items.')).toBeInTheDocument();
    expect(apiClient.get).toHaveBeenCalledWith('/api/v1/intelligence/local-import', { params: { code: '000002.SZ', stock_name: '' } });
    expect(screen.getByText(/Unknown; freshness unverified/)).toBeInTheDocument();
    expect(screen.getByText('<script>bad()</script>')).toBeInTheDocument();
    expect(container.querySelector('script')).toBeNull();
    window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
  });

  it('allows retry after a failed preview', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    vi.mocked(apiClient.get).mockRejectedValueOnce(new Error('failed'));
    render(<UiLanguageProvider><LocalIntelligencePreview /></UiLanguageProvider>);
    fireEvent.change(screen.getByLabelText('Preview symbol'), { target: { value: 'AAPL' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview import' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Preview failed');
    expect(screen.getByRole('button', { name: 'Preview import' })).toBeEnabled();
    window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
  });
});
