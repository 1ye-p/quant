/**
 * External indicator management page (Phase 1 T6).
 *
 * Tab shell only — tab bodies live in ./external-indicators/:
 *  1. Data overview (S2-T2: per-key aggregation over silver_external_indicators,
 *     manual refresh / preview / data-row delete / run history)
 *  2. Catalog list (stale badge, edit via PATCH whitelist, delete with
 *     purge-data dual semantics)
 *  3. CSV import wizard (existing ExternalIndicatorsImportPage, embedded)
 *  4. Built-in catalog (P2-4b: enable-with-backfill, per-key refresh, runs)
 *  5. Custom sources (P3-5: custom_http config form + connection test)
 *
 * Above the tabs sits the S2-T2 quick-start wizard (three source-type cards)
 * addressing the "market-level works but I can't find the entry" feedback.
 */

import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'
import { queryKeys } from '@/lib/queryKeys'
import { ExternalIndicatorsImportPage } from '@/pages/ExternalIndicatorsImport'
import { DataTab } from './external-indicators/DataTab'
import { CatalogTab } from './external-indicators/CatalogTab'
import { BuiltinTab } from './external-indicators/BuiltinTab'
import { CustomTab } from './external-indicators/CustomTab'
import { QuickStart, type QuickStartPick } from './external-indicators/QuickStart'

type TabKey = 'data' | 'catalog' | 'import' | 'builtin' | 'custom'

const TABS: { key: TabKey; labelKey: string }[] = [
  { key: 'data', labelKey: 'page.datasets.extInd.tab.data' },
  { key: 'catalog', labelKey: 'page.datasets.extInd.tab.catalog' },
  { key: 'import', labelKey: 'page.datasets.extInd.tab.import' },
  { key: 'builtin', labelKey: 'page.datasets.extInd.tab.builtin' },
  { key: 'custom', labelKey: 'page.datasets.extInd.tab.custom' },
]

export function ExternalIndicatorsPage() {
  const { t } = useTranslation()
  const [activeTab, setActiveTab] = useState<TabKey>('data')
  /** Bumped to ask CustomTab to open its create form (quick-start 'http'). */
  const [customCreateToken, setCustomCreateToken] = useState(0)
  const queryClient = useQueryClient()

  const handlePick = (pick: QuickStartPick) => {
    if (pick === 'csv') {
      setActiveTab('import')
    } else if (pick === 'http') {
      setCustomCreateToken(n => n + 1)
      setActiveTab('custom')
    } else {
      setActiveTab('builtin')
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="page-title">{t('page.datasets.extInd.title')}</h1>
        <p className="page-subtitle">{t('page.datasets.extInd.subtitle')}</p>
      </div>

      {/* Quick-start wizard (S2-T2): guided entry + usage guide */}
      <QuickStart onPick={handlePick} />

      {/* Tab navigation (same style as DatasetsPage) */}
      <div className="flex gap-1 border-b border-gray-200">
        {TABS.map(tab => (
          <button
            key={tab.key}
            className={`px-4 py-2 text-sm font-medium transition-colors -mb-px ${
              activeTab === tab.key
                ? 'border-b-2 border-brand-500 text-brand-600'
                : 'text-gray-500 hover:text-gray-700'
            }`}
            onClick={() => setActiveTab(tab.key)}
          >
            {t(tab.labelKey)}
          </button>
        ))}
      </div>

      {activeTab === 'data' && <DataTab />}
      {activeTab === 'catalog' && <CatalogTab />}
      {activeTab === 'import' && (
        <ExternalIndicatorsImportPage
          embedded
          onImported={() => {
            void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndCatalog })
            void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndData })
          }}
        />
      )}
      {activeTab === 'builtin' && <BuiltinTab />}
      {activeTab === 'custom' && (
        <CustomTab
          openCreateToken={customCreateToken}
          onManageData={() => setActiveTab('data')}
        />
      )}
    </div>
  )
}
