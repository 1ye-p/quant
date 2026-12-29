import { useState, useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery, keepPreviousData } from '@tanstack/react-query'
import { useParams } from 'react-router-dom'
import { backtestsApi } from '@/lib/api'
import { DataTable } from '@/components/ui/DataTable'
import { DataState } from '@/components/ui/DataState'
import { TradeScatter, type TradePoint } from '@/components/charts/TradeScatter'
import { TradeKlineChart } from '@/components/backtests/TradeKlineChart'
import { queryKeys } from '@/lib/queryKeys'

/** Parse run tags (JSON string or already-parsed object) into a record. */
function parseRunTags(raw: unknown): Record<string, unknown> {
  if (!raw) return {}
  if (typeof raw === 'object') return raw as Record<string, unknown>
  if (typeof raw !== 'string') return {}
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {}
  } catch {
    return {}
  }
}

export function BacktestFillsTab() {
  const { id: selectedId } = useParams<{ id: string }>()
  const [view, setView] = useState<'table' | 'scatter' | 'kline'>('table')
  const [fillsPage, setFillsPage] = useState(0)
  const fillsPageSize = 50
  const { t } = useTranslation()

  const { data: fillsData, isLoading: fillsLoading, isSuccess: fillsSuccess } = useQuery({
    queryKey: queryKeys.backtests.fills(selectedId!, fillsPage * fillsPageSize, fillsPageSize),
    queryFn: () => backtestsApi.getFills(selectedId!, fillsPage * fillsPageSize, fillsPageSize),
    enabled: !!selectedId,
    staleTime: 60_000,
    placeholderData: keepPreviousData,
  })

  // Run detail (tags) — surfaces fills-persistence failure instead of a blank page.
  const { data: runDetail } = useQuery({
    queryKey: queryKeys.backtests.detail(selectedId!),
    queryFn: () => backtestsApi.get(selectedId!),
    enabled: !!selectedId,
    staleTime: 60_000,
  })
  const runTags = useMemo(() => parseRunTags(runDetail?.tags), [runDetail?.tags])
  const fillsPersistFailed = runTags.fills_persisted === false
  const fillsError = typeof runTags.fills_error === 'string' ? runTags.fills_error : ''

  // W1H four-state empty text — the empty fills table must explain WHY it is
  // empty instead of showing a bare generic message:
  //   fills_persisted=false                        → not persisted (write failed
  //                                                at backtest end) + recovery
  //                                                hint; detail lives in the
  //                                                banner above
  //   fills_persisted=true && fills_count===0      → zero fills is itself a
  //                                                result (check signals/
  //                                                universe/constraints)
  //   fills_persisted=true && fills_count>0 or
  //   absent (pre-W1H old runs) while read-back
  //   is empty                                    → anomaly: persisted but read
  //                                                back zero — data-lake /
  //                                                permission issue (宁警勿瞒:
  //                                                old runs without the count
  //                                                land here too)
  //   tag absent entirely (pre-S1-T8 old runs)     → generic empty state (compat)
  // The "zero fills" state is only asserted once the fills query has settled,
  // so the loading phase never flashes a false "no fills" verdict.
  const fillsConfirmedEmpty =
    fillsSuccess && (fillsData?.total ?? fillsData?.items?.length ?? 0) === 0
  const fillsCount = typeof runTags.fills_count === 'number' ? runTags.fills_count : undefined
  const emptyText = fillsPersistFailed
    ? t('component.fills.empty_not_persisted')
    : runTags.fills_persisted === true && fillsConfirmedEmpty
      ? fillsCount === 0
        ? t('component.fills.empty_zero_fills')
        : t('component.fills.empty_readback_anomaly')
      : t('component.fills.empty')

  // Transform fills data for TradeScatter chart
  const tradePoints = useMemo((): TradePoint[] => {
    if (!fillsData?.items || fillsData.items.length === 0) return []

    // Group trades by asset to compute P&L
    const tradesByAsset = new Map<string, typeof fillsData.items>()
    for (const fill of fillsData.items) {
      const assetId = fill.asset_id
      if (!tradesByAsset.has(assetId)) {
        tradesByAsset.set(assetId, [])
      }
      tradesByAsset.get(assetId)!.push(fill)
    }

    const points: TradePoint[] = []

    for (const [assetId, assetFills] of tradesByAsset) {
      // Sort by date
      const sorted = [...assetFills].sort((a, b) =>
        String(a.trade_date ?? '').localeCompare(String(b.trade_date ?? ''))
      )

      // Track positions to compute P&L
      let position = 0
      let avgCost = 0

      for (const fill of sorted) {
        const side = fill.side as 'buy' | 'sell'
        const price = Number(fill.price ?? 0)
        const qty = Number(fill.qty ?? 0)

        // Compute P&L for sells
        let pnl: number | undefined = undefined
        if (side === 'sell' && position > 0 && avgCost > 0) {
          pnl = (price - avgCost) / avgCost
        }

        points.push({
          date: String(fill.trade_date ?? '').slice(0, 10),
          price,
          side,
          pnl,
          symbol: assetId.split(':').pop() ?? assetId,
          quantity: qty,
        })

        // Update position tracking
        if (side === 'buy') {
          const totalCost = avgCost * position + price * qty
          position += qty
          avgCost = position > 0 ? totalCost / position : 0
        } else {
          position = Math.max(0, position - qty)
        }
      }
    }

    // Sort by date for display
    return points.sort((a, b) => a.date.localeCompare(b.date))
  }, [fillsData])

  if (!selectedId) return null

  return (
    <div className="space-y-3">
      {/* Fills persistence failure banner (run tag fills_persisted=false) */}
      {fillsPersistFailed && (
        <div className="card p-4 border border-red-200 bg-red-50" data-testid="fills-persist-failure">
          <div className="flex items-start gap-2">
            <span className="text-red-600 font-semibold text-sm">
              {t('component.fills.persist_failed_title')}
            </span>
          </div>
          <p className="text-xs text-red-700 mt-1">
            {t('component.fills.persist_failed_hint')}
          </p>
          {fillsError && (
            <p className="text-xs text-red-600 mt-2 font-mono break-all" data-testid="fills-persist-error">
              {fillsError}
            </p>
          )}
        </div>
      )}

      {/* View Tabs */}
      <div className="flex gap-2">
        <button
          className={view === 'table' ? 'btn-primary text-sm' : 'btn-secondary text-sm'}
          onClick={() => setView('table')}
        >
          {t('component.fills.tab.table')}
        </button>
        <button
          className={view === 'scatter' ? 'btn-primary text-sm' : 'btn-secondary text-sm'}
          onClick={() => setView('scatter')}
        >
          {t('component.fills.tab.scatter')}
        </button>
        <button
          className={view === 'kline' ? 'btn-primary text-sm' : 'btn-secondary text-sm'}
          onClick={() => setView('kline')}
        >
          {t('component.fills.tab.kline')}
        </button>
      </div>

      {/* Trade Scatter Chart — same three-state empty text as the table */}
      {view === 'scatter' && (
        <DataState isEmpty={tradePoints.length === 0} emptyText={emptyText} isLoading={fillsLoading}>
          <TradeScatter data={tradePoints} title={t('component.fills.scatter_title')} />
        </DataState>
      )}

      {/* K-line Chart */}
      {view === 'kline' && selectedId && (
        <TradeKlineChart backtestId={selectedId} />
      )}

      {/* Table View */}
      {view === 'table' && (
        <DataTable
          data={(fillsData?.items ?? []) as unknown as Record<string, unknown>[]}
          rowKey={(r) => `${r.trade_date}_${r.asset_id}_${r.order_idx ?? ''}`}
          pageSize={fillsPageSize}
          enableExport
          exportFilename={`fills_${selectedId?.slice(0, 8) ?? 'backtest'}`}
          emptyText={emptyText}
          rowClassName={(row: Record<string, unknown>) =>
            row.reason === 'delist_forced_liquidation' ? 'bg-orange-50' : ''
          }
          backendPagination={fillsData ? {
            total: fillsData.total,
            page: fillsPage,
            onPageChange: setFillsPage,
          } : undefined}
          columns={[
            { key: 'trade_date', label: t('component.fills.column.date'), sortable: true, width: '100px',
              render: (v) => <span className="text-xs">{String(v ?? '').slice(0, 10)}</span> },
            { key: 'asset_id', label: t('component.fills.column.asset'), sortable: true, searchable: true,
              render: (v) => <span className="font-mono text-xs">{String(v)}</span> },
            { key: 'side', label: t('component.fills.column.side'), sortable: true, filterable: true, filters: ['buy', 'sell'],
              render: (v) => (
                <span className={`badge ${v === 'buy' ? 'bg-red-100 text-red-800' : 'bg-green-100 text-green-800'}`}>
                  {v === 'buy' ? t('component.fills.side.buy') : t('component.fills.side.sell')}
                </span>
              ) },
            { key: 'qty', label: t('component.fills.column.qty'), sortable: true, width: '80px',
              render: (v) => <span className="text-right block">{Number(v).toLocaleString()}</span> },
            { key: 'price', label: t('component.fills.column.price'), sortable: true, width: '80px',
              render: (v) => <span className="text-right block">{Number(v).toFixed(2)}</span> },
            { key: 'notional', label: t('component.fills.column.amount'), sortable: true, width: '120px',
              render: (v) => <span className="text-right block">{Number(v).toLocaleString(undefined, { minimumFractionDigits: 2 })}</span> },
            { key: 'total_cost', label: t('component.fills.column.cost'), sortable: true, width: '80px',
              render: (v) => <span className="text-right block text-gray-500">{Number(v).toFixed(2)}</span> },
            { key: 'reason', label: t('component.fills.column.reason'), width: '120px',
              render: (v: unknown) => {
                if (v === 'delist_forced_liquidation') return <span className="text-orange-600 font-medium">{t('component.fills.reason.forced_liquidation')}</span>
                return <span className="text-gray-400">-</span>
              } },
          ]}
        />
      )}
    </div>
  )
}
