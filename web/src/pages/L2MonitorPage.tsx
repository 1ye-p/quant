/**
 * L2 main-flow monitor page (L2-T3b).
 *
 * Three-zone IA per design docs/design/2026-12-14-l2-monitor-page.md:
 * A sentiment strip (S1-S4 + D3, never collapses) / B flow ranking
 * (collapsible below xl) / C stock tri-panel. 60s react-query polling,
 * silent refresh (keepPreviousData), stale banner from server-side
 * is_stale, selection state in URL query params (deep-link discipline).
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { keepPreviousData } from '@tanstack/react-query'
import { l2Api, type L2RankingRow } from '@/lib/api/l2'
import { DataState } from '@/components/ui/DataState'
import { DataTable, type Column } from '@/components/ui/DataTable'
import { SparkLine } from '@/components/ui/SparkLine'
import { FlowTriPanel } from '@/components/l2/FlowTriPanel'
import { CompositeZeroLine } from '@/components/l2/CompositeZeroLine'
import { ZScoreCell } from '@/components/l2/ZScoreCell'
import { seriesValues } from '@/components/l2/triData'
import {
  formatCompactSigned,
  formatNum,
  formatPct,
  formatPctSigned,
  formatSigned,
  hmOf,
} from '@/components/l2/format'

type RankMode = 'ranking' | 'momentum'

interface RankingRow extends L2RankingRow {
  rank_delta: number | null
  [k: string]: unknown // DataTable's Record<string, unknown> constraint
}

const POLL_MS = 60_000

export function L2MonitorPage() {
  const { t, i18n } = useTranslation()
  const qc = useQueryClient()
  const locale = i18n.language?.startsWith('zh') ? 'zh-CN' : 'en-US'

  const [searchParams, setSearchParams] = useSearchParams()
  const assetId = searchParams.get('asset')
  const watchlist = searchParams.get('watchlist') ?? 'default'
  const mode: RankMode = searchParams.get('mode') === 'momentum' ? 'momentum' : 'ranking'

  function setParam(key: string, value: string | null) {
    setSearchParams(
      prev => {
        const next = new URLSearchParams(prev)
        if (value == null) next.delete(key)
        else next.set(key, value)
        return next
      },
      { replace: true },
    )
  }

  // ── Queries (60s polling; refresh is silent — §6) ─────────────────────────
  const overview = useQuery({
    queryKey: ['l2', 'overview'],
    queryFn: () => l2Api.sentimentOverview(),
    refetchInterval: POLL_MS,
  })
  const ranking = useQuery({
    queryKey: ['l2', 'ranking', watchlist],
    queryFn: () => l2Api.flowsRanking({ watchlist }),
    refetchInterval: POLL_MS,
  })
  const watchlists = useQuery({
    queryKey: ['l2', 'watchlists'],
    queryFn: () => l2Api.watchlists(),
  })
  const members = useQuery({
    queryKey: ['l2', 'members', watchlist],
    queryFn: () => l2Api.watchlistMembers(watchlist),
    enabled: !!watchlist,
  })
  const flows = useQuery({
    queryKey: ['l2', 'flows', assetId],
    queryFn: () => l2Api.stockFlows(assetId!),
    enabled: !!assetId,
    refetchInterval: POLL_MS,
    placeholderData: keepPreviousData,
  })

  // ── as_of pulse (200ms opacity blink on new data — §6.2/§6.3) ────────────
  const [pulse, setPulse] = useState(false)
  const prevAsOf = useRef<string | null>(null)
  useEffect(() => {
    const a = overview.data?.as_of ?? null
    if (a && prevAsOf.current && a !== prevAsOf.current) {
      setPulse(true)
      const id = setTimeout(() => setPulse(false), 200)
      prevAsOf.current = a
      return () => clearTimeout(id)
    }
    prevAsOf.current = a
  }, [overview.data?.as_of])

  // ── Zone B collapse (below xl; selection-flow priority — §2.2) ───────────
  const [bCollapsed, setBCollapsed] = useState(() => {
    try {
      return localStorage.getItem('l2-zoneb-collapsed') === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('l2-zoneb-collapsed', bCollapsed ? '1' : '0')
    } catch {
      /* storage unavailable — non-fatal */
    }
  }, [bCollapsed])
  useEffect(() => {
    if (bCollapsed && !assetId) setBCollapsed(false)
  }, [bCollapsed, assetId])

  // ── Zone B rows (both modes sort client-side — §4.2) ──────────────────────
  const rows: RankingRow[] = useMemo(() => {
    const base = (ranking.data?.rows ?? []).map(r => ({
      ...r,
      rank_delta: r.rank_lookback != null ? r.rank_lookback - r.rank_now : null,
    }))
    if (mode === 'momentum') {
      base.sort(
        (a, b) =>
          Math.abs(b.rank_delta ?? -1) - Math.abs(a.rank_delta ?? -1) ||
          a.rank_now - b.rank_now,
      )
    }
    return base
  }, [ranking.data, mode])

  const memberList = members.data?.asset_ids ?? []
  const marketStatus = overview.data?.market_status ?? 'closed'
  const isStale = overview.data?.is_stale ?? false
  const zoneAEmpty =
    overview.data != null &&
    Object.values(overview.data.indicators).every(b => b.series.length === 0)

  const columns: Column<RankingRow>[] = [
    { key: 'rank_now', label: '#', sortable: true, width: '48px',
      render: (_v, row) => <span className="tabular-nums text-text-secondary">{row.rank_now}</span> },
    { key: 'rank_delta', label: t('page.l2_monitor.ranking.col.rank_delta'), sortable: true,
      render: (_v, row) => {
        if (row.rank_delta == null || row.rank_delta === 0) return <span className="text-text-muted">—</span>
        const up = row.rank_delta > 0
        return (
          <span className={`tabular-nums font-semibold ${up ? 'text-price-up' : 'text-price-down'}`}>
            {up ? '▲' : '▼'}{up ? '+' : '−'}{Math.abs(row.rank_delta)}
          </span>
        )
      } },
    { key: 'asset_id', label: t('page.l2_monitor.ranking.col.asset'), sortable: true, searchable: true,
      render: (_v, row) => (
        <span className="flex flex-col leading-tight">
          <span className="font-mono text-text-primary">{row.asset_id}</span>
          {row.name && <span className="text-xs text-text-secondary">{row.name}</span>}
        </span>
      ) },
    { key: 'flow_zscore_1m', label: t('page.l2_monitor.ranking.col.zscore'), sortable: true,
      render: (_v, row) => <ZScoreCell value={row.flow_zscore_1m} /> },
    { key: 'main_net_inflow_1m', label: t('page.l2_monitor.ranking.col.net_inflow'), sortable: true,
      render: (_v, row) => (
        <span className={`tabular-nums font-semibold ${(row.main_net_inflow_1m ?? 0) >= 0 ? 'text-price-up' : 'text-price-down'}`}>
          {formatCompactSigned(row.main_net_inflow_1m, locale)}
        </span>
      ) },
    { key: 'main_net_ratio_1m', label: t('page.l2_monitor.ranking.col.net_ratio'), sortable: true,
      render: (_v, row) => (
        <span className={`tabular-nums font-semibold ${(row.main_net_ratio_1m ?? 0) >= 0 ? 'text-price-up' : 'text-price-down'}`}>
          {formatPctSigned(row.main_net_ratio_1m)}
        </span>
      ) },
    { key: 'divergence', label: t('page.l2_monitor.ranking.col.divergence'),
      render: (_v, row) =>
        row.divergence === 1 ? (
          <span className="badge border border-warning text-text-primary">{t('page.l2_monitor.divergence_badge')}</span>
        ) : null },
  ]

  const d3 = overview.data?.indicators.sentiment_flow_composite_1m
  const d3Alert = d3?.latest != null && d3.alert_z != null && Math.abs(d3.latest) >= d3.alert_z
  const s4 = overview.data?.indicators.vol_percentile
  const s4Alert = s4?.latest != null && s4.threshold != null && s4.latest >= s4.threshold

  return (
    <div className="space-y-4">
      {/* Header row (compact, not a hero — §2.1) */}
      <div className="flex flex-wrap items-end gap-x-6 gap-y-2">
        <div>
          <h1 className="page-title">{t('page.l2_monitor.title')}</h1>
          <p className="page-subtitle mb-0">{t('page.l2_monitor.subtitle')}</p>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-3">
          {marketStatus === 'closed' ? (
            <span className="badge bg-bg-tertiary text-text-secondary" data-testid="l2-closed-badge">
              ◼ {t('page.l2_monitor.live.closed', { date: overview.data?.trade_date ?? '' })}
            </span>
          ) : (
            <span
              className={`flex items-center gap-1.5 text-sm tabular-nums motion-safe:transition-opacity ${pulse ? 'opacity-100' : 'opacity-70'}`}
              data-testid="l2-live"
            >
              <span
                className={`inline-block h-2 w-2 rounded-full ${isStale ? 'bg-warning' : 'bg-price-up'}`}
                aria-hidden="true"
              />
              {t('page.l2_monitor.live.updated_at', {
                time: overview.data?.as_of ? hmOf(overview.data.as_of) : '—',
              })}
            </span>
          )}
          <label className="flex items-center gap-1.5 text-sm text-text-secondary">
            {t('page.l2_monitor.watchlist.label')}
            <select
              className="input py-1 text-sm w-auto"
              value={watchlist}
              onChange={e => setParam('watchlist', e.target.value)}
              aria-label={t('page.l2_monitor.watchlist.label')}
            >
              {(watchlists.data?.watchlists ?? [{ name: watchlist, description: null, max_members: 0, member_count: 0 }]).map(w => (
                <option key={w.name} value={w.name}>
                  {w.name}（{w.member_count}）
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="btn-secondary text-xs px-3 py-1"
            onClick={() => qc.invalidateQueries({ queryKey: ['l2'] })}
          >
            {t('page.l2_monitor.live.refresh_now')}
          </button>
        </div>
      </div>

      {/* Stale banner (server-side is_stale — §4.0; old data stays visible) */}
      <DataState isStale={isStale} staleText={t('page.l2_monitor.live.stale_banner', { time: overview.data?.as_of ? hmOf(overview.data.as_of) : '—' })}>
        <div className="space-y-4">
          {/* ── Zone A · sentiment strip (never collapses — §2.2) ─────────── */}
          <section aria-label={t('page.l2_monitor.zone.sentiment')} data-testid="l2-zone-a">
            <DataState
              isLoading={overview.isLoading}
              error={overview.error}
              isEmpty={zoneAEmpty}
              emptyText={
                marketStatus === 'closed'
                  ? t('page.l2_monitor.sentiment.empty_no_trade')
                  : t('page.l2_monitor.sentiment.empty_no_batch')
              }
              loadingFallback={
                <div className="grid grid-flow-col auto-cols-[minmax(150px,1fr)] md:grid-flow-row md:grid-cols-6 gap-3 overflow-x-auto" aria-busy="true">
                  {Array.from({ length: 5 }).map((_, i) => (
                    <div key={i} className={`card p-3 h-[140px] ${i === 4 ? 'md:col-span-2' : ''}`}>
                      <div className="animate-pulse h-full bg-bg-tertiary rounded" />
                    </div>
                  ))}
                </div>
              }
            >
              <div className="grid grid-flow-col auto-cols-[minmax(150px,1fr)] md:grid-flow-row md:grid-cols-6 gap-3 overflow-x-auto">
                <SCard
                  label={t('page.l2_monitor.s.ad_ratio')}
                  value={overview.data?.indicators.ad_ratio.latest}
                  format={v => formatNum(v, 2)}
                  tone={v => (v > 1 ? 'up' : v < 1 ? 'down' : 'neutral')}
                  spark={seriesValues(overview.data?.indicators.ad_ratio.series)}
                  ariaLabel={t('page.l2_monitor.s.ad_ratio')}
                />
                <SCard
                  label={t('page.l2_monitor.s.limit_bust_rate')}
                  value={overview.data?.indicators.limit_bust_rate.latest}
                  format={v => formatPct(v)}
                  spark={seriesValues(overview.data?.indicators.limit_bust_rate.series)}
                  ariaLabel={t('page.l2_monitor.s.limit_bust_rate')}
                />
                <SCard
                  label={t('page.l2_monitor.s.amt_hhi')}
                  value={overview.data?.indicators.amt_hhi.latest}
                  format={v => formatNum(v, 3)}
                  spark={seriesValues(overview.data?.indicators.amt_hhi.series)}
                  ariaLabel={t('page.l2_monitor.s.amt_hhi')}
                />
                <SCard
                  label={t('page.l2_monitor.s.vol_percentile')}
                  value={s4?.latest}
                  format={v => formatPct(v)}
                  spark={seriesValues(s4?.series)}
                  alert={s4Alert}
                  sub={t('page.l2_monitor.s.vol_percentile_threshold')}
                  ariaLabel={t('page.l2_monitor.s.vol_percentile')}
                />
                {/* D3 composite — 2x wide, the strip's only full line chart */}
                <div
                  className={`card p-3 min-w-[280px] md:col-span-2 ${d3Alert ? 'border-l-4 border-warning' : ''}`}
                  aria-label={d3Alert ? t('page.l2_monitor.s.composite_alert') : t('page.l2_monitor.s.composite')}
                  data-testid="l2-d3-card"
                >
                  <div className="flex items-center gap-2 mb-1">
                    <span className="text-xs text-text-secondary">{t('page.l2_monitor.s.composite')}</span>
                    {d3?.latest != null && (
                      <span className={`text-sm font-bold tabular-nums ${d3.latest >= 0 ? 'text-price-up' : 'text-price-down'}`}>
                        {formatSigned(d3.latest)}
                      </span>
                    )}
                    {d3Alert && (
                      <span className="badge border border-warning text-text-primary">|z|≥{d3?.alert_z}</span>
                    )}
                  </div>
                  {d3 && d3.series.length > 0 && (
                    <CompositeZeroLine
                      series={d3.series}
                      alertZ={d3.alert_z}
                      ariaLabel={`${t('page.l2_monitor.s.composite')} z=${d3.latest?.toFixed(2) ?? '—'}`}
                    />
                  )}
                </div>
              </div>
            </DataState>
          </section>

          {/* ── Zone B + Zone C ────────────────────────────────────────────── */}
          <div className="grid gap-4 xl:grid-cols-3">
            <section className="xl:col-span-1" aria-label={t('page.l2_monitor.zone.ranking')} data-testid="l2-zone-b">
              {/* Collapse bar (below xl only — §2.2) */}
              <button
                type="button"
                className="xl:hidden w-full flex items-center justify-between card px-4 py-2 text-sm text-text-secondary"
                aria-expanded={!bCollapsed}
                onClick={() => setBCollapsed(v => !v)}
              >
                <span>
                  {t('page.l2_monitor.zone.ranking')}（{rows.length}）
                </span>
                <span aria-hidden="true">{bCollapsed ? '▸' : '▾'}</span>
              </button>
              <div className={`${bCollapsed ? 'hidden xl:block' : 'block'} space-y-2 mt-2 xl:mt-0`}>
                {/* Mode segmented control (state in URL — §4.2) */}
                <div className="flex items-center justify-between gap-2">
                  <div className="flex rounded-lg border border-border overflow-hidden text-sm" role="tablist">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={mode === 'ranking'}
                      className={`px-3 py-1 ${mode === 'ranking' ? 'bg-bg-tertiary text-text-primary font-medium' : 'text-text-secondary'}`}
                      onClick={() => setParam('mode', 'ranking')}
                    >
                      {t('page.l2_monitor.ranking.mode.ranking')}
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={mode === 'momentum'}
                      className={`px-3 py-1 ${mode === 'momentum' ? 'bg-bg-tertiary text-text-primary font-medium' : 'text-text-secondary'}`}
                      onClick={() => setParam('mode', 'momentum')}
                    >
                      {t('page.l2_monitor.ranking.mode.momentum')}
                    </button>
                  </div>
                  <span
                    className="text-xs text-text-muted"
                    title={t('page.l2_monitor.vendor_note')}
                    aria-label={t('page.l2_monitor.vendor_note')}
                  >
                    {t('page.l2_monitor.vendor_note')}
                  </span>
                </div>
                {memberList.length === 0 && !members.isLoading ? (
                  <div className="card text-center py-10" data-testid="l2-ranking-empty-members">
                    <p className="text-sm text-text-secondary">{t('page.l2_monitor.ranking.empty_no_members')}</p>
                    <Link to="/datasets" className="text-sm text-brand-600 hover:underline mt-2 inline-block">
                      {t('page.l2_monitor.ranking.go_datasets')}
                    </Link>
                  </div>
                ) : (
                  <DataTable
                    data={rows}
                    columns={columns}
                    pageSize={20}
                    loading={ranking.isLoading}
                    rowKey="asset_id"
                    onRowClick={row => setParam('asset', row.asset_id)}
                    rowClassName={row => (row.asset_id === assetId ? 'bg-bg-secondary' : '')}
                    enableExport
                    exportFilename="l2-flow-ranking"
                    emptyText={
                      memberList.length > 0 && rows.length === 0 && !ranking.isLoading
                        ? t('page.l2_monitor.ranking.empty_no_data')
                        : undefined
                    }
                  />
                )}
              </div>
            </section>

            <div className="xl:col-span-2">
              <FlowTriPanel
                assetId={assetId}
                assetName={rows.find(r => r.asset_id === assetId)?.name ?? null}
                members={memberList}
                flows={flows.data}
                isLoading={flows.isLoading}
                error={flows.error}
                onAssetChange={a => setParam('asset', a)}
                locale={locale}
              />
            </div>
          </div>
        </div>
      </DataState>
    </div>
  )
}

/** Compact sentiment card: value + label + sparkline (§4.1, 140px strip). */
function SCard({
  label,
  value,
  format,
  tone,
  spark,
  alert = false,
  sub,
  ariaLabel,
}: {
  label: string
  value: number | null | undefined
  format: (v: number) => string
  tone?: (v: number) => 'up' | 'down' | 'neutral'
  spark: number[]
  alert?: boolean
  sub?: string
  ariaLabel: string
}) {
  const toneClass =
    tone && value != null
      ? tone(value) === 'up'
        ? 'text-price-up'
        : tone(value) === 'down'
          ? 'text-price-down'
          : 'text-text-primary'
      : 'text-text-primary'
  return (
    <div
      className={`card p-3 min-w-[150px] h-[140px] flex flex-col ${alert ? 'border-l-4 border-warning' : ''}`}
      aria-label={`${ariaLabel}${alert ? ' ⚠' : ''} ${value != null ? format(value) : '—'}`}
      data-testid="l2-s-card"
    >
      <div className="text-xs text-text-secondary">{label}</div>
      <div className={`text-xl font-bold tabular-nums ${toneClass}`}>
        {value != null ? format(value) : '—'}
      </div>
      {sub && <div className="text-xs text-text-muted">{sub}</div>}
      <div className="mt-auto">
        {spark.length > 1 && <SparkLine data={spark} height={34} />}
      </div>
    </div>
  )
}
