/**
 * Zone C — stock tri-panel container (design §2.1 / §4.3).
 *
 * Header: asset combobox (candidates = watchlist members), day pct,
 * M5 active buy/sell stat bar (current value vs the 1.0 reference +
 * mini sparkline), D1 overlay toggle. Body: three time-axis-shared
 * charts (Recharts syncId) — price / M1 cumulative area / M2 diverging
 * bars — with M4 ▲ markers on the first two. All refreshes are data-prop
 * updates; charts never remount while the asset is unchanged.
 */

import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { L2StockFlows } from '@/lib/api/l2'
import { DataState } from '@/components/ui/DataState'
import { SparkLine } from '@/components/ui/SparkLine'
import { IntraDayPriceLine } from './IntraDayPriceLine'
import { ZeroSplitAreaChart } from './ZeroSplitAreaChart'
import { DivergingBarChart } from './DivergingBarChart'
import { buildTriData, seriesValues } from './triData'
import { formatCompactSigned, formatPctSigned } from './format'

interface Props {
  assetId: string | null
  assetName?: string | null
  members: string[]
  flows: L2StockFlows | undefined
  isLoading: boolean
  error: unknown
  onAssetChange: (assetId: string) => void
  locale: string
}

export function FlowTriPanel({
  assetId,
  assetName,
  members,
  flows,
  isLoading,
  error,
  onAssetChange,
  locale,
}: Props) {
  const { t } = useTranslation()
  const [query, setQuery] = useState('')
  const [showD1, setShowD1] = useState(false)

  const tri = useMemo(() => (flows ? buildTriData(flows) : []), [flows])
  const hasAnySeries =
    flows != null &&
    (flows.price.length > 0 ||
      Object.values(flows.series).some(s => s.length > 0))
  const warmup =
    flows != null &&
    flows.series.main_price_divergence_1m.length === 0 &&
    Object.values(flows.series).some(s => s.length > 0)

  const lastPct = [...flows?.price ?? []].reverse().find(p => p.pct_chg != null)?.pct_chg
  const m5 = flows?.series.active_buy_sell_ratio_1m
  const lastM5 = m5 && m5.length > 0 ? m5[m5.length - 1].value : null

  const syncId = `l2-tri-${assetId ?? 'none'}`
  const hasCharts = tri.length > 0

  const m1Summary = useMemo(() => {
    const m1 = flows?.series.main_net_inflow_1m ?? []
    if (!m1.length || assetId == null) return ''
    const first = m1[0].value
    const last = m1[m1.length - 1].value
    return `${assetId} M1 ${formatCompactSigned(first, locale)} → ${formatCompactSigned(last, locale)}`
  }, [flows, assetId, locale])

  if (!assetId) {
    return (
      <section className="card min-h-[320px] flex flex-col justify-center" aria-label={t('page.l2_monitor.zone.stock')} data-testid="l2-zone-c">
        <div className="text-center py-10">
          <p className="text-sm text-text-secondary">{t('page.l2_monitor.stock.select_prompt')}</p>
        </div>
      </section>
    )
  }

  return (
    <section className="card" aria-label={t('page.l2_monitor.zone.stock')} data-testid="l2-zone-c">
      {/* Header: combobox + identity + day pct + M5 stat + D1 toggle */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 mb-3">
        <input
          className="input max-w-[220px] text-sm font-mono"
          list="l2-asset-candidates"
          placeholder={t('page.l2_monitor.stock.search_placeholder')}
          value={query}
          aria-label={t('page.l2_monitor.stock.search_placeholder')}
          onChange={e => setQuery(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter' && query.trim()) {
              onAssetChange(query.trim())
              setQuery('')
            }
          }}
        />
        <datalist id="l2-asset-candidates">
          {members.map(m => (
            <option key={m} value={m} />
          ))}
        </datalist>
        <span className="font-mono text-sm text-text-primary">{assetId}</span>
        {assetName && <span className="text-sm text-text-secondary">{assetName}</span>}
        {lastPct != null && (
          <span
            className={`text-lg font-bold tabular-nums ${lastPct >= 0 ? 'text-price-up' : 'text-price-down'}`}
          >
            {formatPctSigned(lastPct, 2)}
          </span>
        )}
        {lastM5 != null && (
          <span className="ml-auto flex items-center gap-2" data-testid="l2-m5-stat">
            <span className="text-xs text-text-secondary">{t('page.l2_monitor.stock.stat.active_ratio')}</span>
            <span
              className={`text-sm font-bold tabular-nums ${lastM5 > 1 ? 'text-price-up' : lastM5 < 1 ? 'text-price-down font-semibold' : 'text-text-primary'}`}
            >
              {lastM5.toFixed(2)}
            </span>
            <span className="w-20">
              <SparkLine data={seriesValues(m5)} height={22} />
            </span>
          </span>
        )}
        <button
          type="button"
          className="btn-secondary text-xs px-3 py-1"
          aria-pressed={showD1}
          onClick={() => setShowD1(v => !v)}
        >
          {t('page.l2_monitor.stock.toggle_d1')}
        </button>
        <span
          className="text-xs text-text-muted w-full xl:w-auto xl:ml-2"
          title={t('page.l2_monitor.vendor_note')}
          aria-label={t('page.l2_monitor.vendor_note')}
        >
          {t('page.l2_monitor.vendor_note')}
        </span>
      </div>

      {warmup && (
        <p className="text-xs text-text-secondary mb-2" data-testid="l2-warmup-note">
          {t('page.l2_monitor.stock.warmup_note', {
            window: flows?.divergence_window_bars ?? 30,
          })}
        </p>
      )}

      <DataState
        isLoading={isLoading && !flows}
        error={error}
        isEmpty={!hasAnySeries}
        emptyText={t('page.l2_monitor.stock.empty_no_data')}
        loadingFallback={
          <div className="space-y-2" aria-busy="true">
            <div className="animate-pulse h-[180px] bg-bg-tertiary rounded" />
            <div className="animate-pulse h-[180px] bg-bg-tertiary rounded" />
            <div className="animate-pulse h-[180px] bg-bg-tertiary rounded" />
          </div>
        }
      >
        {hasCharts && (
          <div>
            <IntraDayPriceLine
              data={tri}
              syncId={syncId}
              ariaLabel={`${assetId} ${t('component.charts.l2.tooltip_pct')}`}
            />
            <ZeroSplitAreaChart
              data={tri}
              syncId={syncId}
              locale={locale}
              ariaLabel={m1Summary || `${assetId} M1`}
            />
            <DivergingBarChart
              data={tri}
              syncId={syncId}
              showD1={showD1}
              ariaLabel={`${assetId} ${t('component.charts.l2.tooltip_net_ratio')}`}
            />
          </div>
        )}
      </DataState>
    </section>
  )
}
