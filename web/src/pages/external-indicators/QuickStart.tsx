/**
 * Quick-start guide (S2-T2): the "market-level works but I can't find it"
 * pain point — a three-step wizard banner pinned above the tabs plus the
 * usage guide (where imported indicators become usable in strategies).
 *
 * Step cards route to the right tab/flow:
 *  - CSV upload      → import tab (embedded CSV wizard)
 *  - HTTP API        → custom tab with the create form open
 *  - Built-in library→ builtin tab (enable with backfill)
 */

import { useState } from 'react'
import { useTranslation } from 'react-i18next'

export type QuickStartPick = 'csv' | 'http' | 'builtin'

interface Props {
  onPick: (pick: QuickStartPick) => void
}

const SOURCE_CARDS: { pick: QuickStartPick; titleKey: string; descKey: string; ctaKey: string }[] = [
  {
    pick: 'csv',
    titleKey: 'page.datasets.extInd.quickstart.csv_title',
    descKey: 'page.datasets.extInd.quickstart.csv_desc',
    ctaKey: 'page.datasets.extInd.quickstart.csv_cta',
  },
  {
    pick: 'http',
    titleKey: 'page.datasets.extInd.quickstart.http_title',
    descKey: 'page.datasets.extInd.quickstart.http_desc',
    ctaKey: 'page.datasets.extInd.quickstart.http_cta',
  },
  {
    pick: 'builtin',
    titleKey: 'page.datasets.extInd.quickstart.builtin_title',
    descKey: 'page.datasets.extInd.quickstart.builtin_desc',
    ctaKey: 'page.datasets.extInd.quickstart.builtin_cta',
  },
]

export function QuickStart({ onPick }: Props) {
  const { t } = useTranslation()
  const [dismissed, setDismissed] = useState(false)
  const [guideOpen, setGuideOpen] = useState(false)

  if (dismissed) {
    return (
      <div className="text-right">
        <button
          className="text-xs text-gray-400 hover:text-gray-600"
          onClick={() => setDismissed(false)}
        >
          {t('page.datasets.extInd.quickstart.reopen')}
        </button>
      </div>
    )
  }

  return (
    <div className="card p-4 space-y-4">
      <div className="flex items-start justify-between">
        <div>
          <h2 className="text-sm font-semibold text-gray-900">
            {t('page.datasets.extInd.quickstart.title')}
          </h2>
          <p className="text-xs text-gray-500 mt-0.5">
            {t('page.datasets.extInd.quickstart.subtitle')}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <button
            className="text-xs text-brand-600 hover:underline"
            onClick={() => setGuideOpen(v => !v)}
          >
            {t('page.datasets.extInd.quickstart.guide_toggle')}
          </button>
          <button
            className="text-xs text-gray-400 hover:text-gray-600"
            onClick={() => setDismissed(true)}
            aria-label={t('page.datasets.extInd.quickstart.dismiss')}
          >
            ✕
          </button>
        </div>
      </div>

      {/* Three wizard steps */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        {SOURCE_CARDS.map((card, idx) => (
          <div key={card.pick} className="rounded-lg border border-gray-200 p-3 space-y-2">
            <div className="flex items-center gap-2">
              <span className="w-5 h-5 rounded-full bg-brand-100 text-brand-700 text-xs font-semibold flex items-center justify-center">
                {idx + 1}
              </span>
              <span className="text-sm font-medium text-gray-800">
                {t(card.titleKey)}
              </span>
            </div>
            <p className="text-xs text-gray-500 leading-relaxed">{t(card.descKey)}</p>
            <button className="btn-secondary text-xs w-full" onClick={() => onPick(card.pick)}>
              {t(card.ctaKey)}
            </button>
          </div>
        ))}
      </div>

      {/* Usage guide (Task 5): market-level → regime DSL, per-stock → factor */}
      {guideOpen && (
        <div className="border-t border-gray-100 pt-3 space-y-3">
          <h3 className="text-sm font-medium text-gray-800">
            {t('page.datasets.extInd.quickstart.guide.title')}
          </h3>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div className="rounded-lg bg-gray-50 p-3 space-y-2">
              <p className="text-xs font-medium text-gray-700">
                {t('page.datasets.extInd.quickstart.guide.market_title')}
              </p>
              <p className="text-xs text-gray-500">
                {t('page.datasets.extInd.quickstart.guide.market_desc')}
              </p>
              <pre className="text-[10px] bg-white border rounded p-2 overflow-x-auto leading-relaxed">
                {t('page.datasets.extInd.quickstart.guide.market_example')}
              </pre>
            </div>
            <div className="rounded-lg bg-gray-50 p-3 space-y-2">
              <p className="text-xs font-medium text-gray-700">
                {t('page.datasets.extInd.quickstart.guide.stock_title')}
              </p>
              <p className="text-xs text-gray-500">
                {t('page.datasets.extInd.quickstart.guide.stock_desc')}
              </p>
              <pre className="text-[10px] bg-white border rounded p-2 overflow-x-auto leading-relaxed">
                {t('page.datasets.extInd.quickstart.guide.stock_example')}
              </pre>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
