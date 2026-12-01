import { useMutation, useQuery } from '@tanstack/react-query';
import { Search } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '../../components/Button';
import { Dialog } from '../../components/Dialog';
import { ApiError } from '../../lib/api';
import { searchCompanies } from '../money/moneyApi';
import { setDocumentSupplier, type DocumentDetail } from './purchasingApi';

/**
 * W6h / M13b „Vybrať dodávateľa“ (pilot 2026-12-01, Erik): the person searches the Money address book (read cache —
 * name, code, IČO / DIČ / IČ DPH in any spelling) and assigns the supplier's card to the document (DL-B2). The lines
 * not decided by a person are matched again with that supplier's codes.
 */
export function SupplierDialog({
  d,
  onSaved,
  onClose,
}: {
  d: DocumentDetail;
  onSaved: (next: DocumentDetail) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  // the extracted IČO (or name) is the first search — usually one click away from the right card
  const [q, setQ] = useState(d.supplier_ico ?? d.supplier_name ?? '');
  const [pick, setPick] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const term = q.trim();
  const found = useQuery({
    queryKey: ['money', 'companies', 'search', term],
    queryFn: () => searchCompanies(term),
    enabled: term.length >= 2,
    retry: false,
  });
  const save = useMutation({
    mutationFn: () => setDocumentSupplier(d.id, pick ?? '', d.version),
    onSuccess: onSaved,
    onError: (e: unknown) =>
      setError(
        t(`w6h.errors.${e instanceof ApiError ? e.detail.code : 'generic'}`, {
          defaultValue: t('w6h.errors.generic'),
        }),
      ),
  });
  const rows = found.data ?? [];
  return (
    <Dialog
      title={t('w6h.supplierPick.title')}
      width={560}
      onClose={onClose}
      onSubmit={() => (pick ? save.mutate() : undefined)}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button type="submit" disabled={!pick || save.isPending} data-testid="w6h-supplier-save">
            {t('w6h.supplierPick.save')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-3" data-testid="w6h-supplier-dialog">
        <p className="type-small text-text-secondary">
          {t('w6h.supplierPick.onDocument', { name: d.supplier_name ?? '–', ico: d.supplier_ico ?? '–' })}
        </p>
        <label className="relative block">
          <Search
            size={16}
            aria-hidden="true"
            className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-text-secondary"
          />
          <input
            className="type-body h-10 w-full rounded-sm border border-border-strong bg-bg-canvas pl-9 pr-3 text-text-primary"
            value={q}
            onChange={(e) => {
              setQ(e.target.value);
              setPick(null);
            }}
            maxLength={80}
            placeholder={t('w6h.supplierPick.search')}
            aria-label={t('w6h.supplierPick.search')}
            data-autofocus
            data-testid="w6h-supplier-search"
          />
        </label>
        <div
          className="max-h-[320px] overflow-y-auto rounded-md border border-border-default"
          role="radiogroup"
          aria-label={t('w6h.supplierPick.title')}
        >
          {term.length < 2 ? (
            <p className="type-small p-3 text-text-secondary">{t('w6h.supplierPick.hint')}</p>
          ) : found.isPending ? (
            <p className="type-small p-3 text-text-secondary">{t('w6h.catalog.loading')}</p>
          ) : found.isError ? (
            <p className="type-small p-3 text-danger-600">{t('w6h.errors.search')}</p>
          ) : rows.length === 0 ? (
            <p className="type-small p-3 text-text-secondary">{t('w6h.supplierPick.empty')}</p>
          ) : (
            rows.map((c) => (
              <label
                key={c.money_id}
                className={`type-small flex min-h-11 cursor-pointer items-center gap-3 border-b border-border-default px-3 py-2 last:border-b-0 hover:bg-bg-subtle ${
                  pick === c.money_id ? 'bg-brand-primary-50' : ''
                }`}
                data-testid="w6h-supplier-row"
              >
                <input
                  type="radio"
                  name="supplier"
                  checked={pick === c.money_id}
                  onChange={() => setPick(c.money_id)}
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-text-primary">{c.name}</span>
                  <span className="block truncate text-text-secondary">
                    {[
                      c.ico ? `${t('w6h.f.ico')} ${c.ico}` : null,
                      c.dic ? `${t('w6h.f.dic')} ${c.dic}` : null,
                      c.icdph ? `${t('w6h.f.icdph')} ${c.icdph}` : null,
                      c.code,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                </span>
              </label>
            ))
          )}
        </div>
        {error ? <p className="type-small text-danger-600">{error}</p> : null}
      </div>
    </Dialog>
  );
}
