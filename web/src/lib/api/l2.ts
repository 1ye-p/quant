/**
 * cQuant API — L2 monitor domain (L2-T3b).
 *
 * Contract: docs/design/2026-12-14-l2-monitor-page.md §5.
 * All `value` fields are raw numbers (CNY yuan / ratios / z-scores);
 * display formatting (亿/万/percent/sign) lives in the UI layer (§5.4-1).
 */

import { api, type RequestConfig } from './client'

// ── Types ────────────────────────────────────────────────────────────────────

export interface L2SeriesPoint {
  ts: string
  value: number
}

export interface L2IndicatorBlock {
  latest: number | null
  series: L2SeriesPoint[]
  /** vol_percentile only — server-side alert threshold (§5.1) */
  threshold?: number
  /** sentiment_flow_composite_1m only — |z| alert threshold */
  alert_z?: number
}

export type L2MarketStatus = 'open' | 'closed' | 'lunch_break'

export interface L2SentimentOverview {
  trade_date: string
  as_of: string | null
  available_at: string | null
  market_status: L2MarketStatus
  is_stale: boolean
  indicators: {
    ad_ratio: L2IndicatorBlock
    limit_bust_rate: L2IndicatorBlock
    amt_hhi: L2IndicatorBlock
    vol_percentile: L2IndicatorBlock & { threshold: number }
    sentiment_flow_composite_1m: L2IndicatorBlock & { alert_z: number }
  }
}

export interface L2RankingRow {
  asset_id: string
  name: string | null
  flow_zscore_1m: number | null
  main_net_inflow_1m: number | null
  main_net_ratio_1m: number | null
  divergence: number | null
  rank_now: number
  rank_lookback: number | null
}

export interface L2FlowsRanking {
  watchlist: string
  as_of: string | null
  available_at: string | null
  lookback_bars: number
  rows: L2RankingRow[]
  source: string
}

export interface L2PricePoint {
  ts: string
  close: number
  pct_chg: number
}

export interface L2StockFlows {
  asset_id: string
  trade_date: string
  as_of: string | null
  available_at: string | null
  source: string
  price: L2PricePoint[]
  series: {
    main_net_inflow_1m: L2SeriesPoint[]
    main_net_ratio_1m: L2SeriesPoint[]
    main_buy_amt_share_1m: L2SeriesPoint[]
    active_buy_sell_ratio_1m: L2SeriesPoint[]
    flow_zscore_1m: L2SeriesPoint[]
    main_price_divergence_1m: L2SeriesPoint[]
  }
  divergence_window_bars: number
}

export interface WatchlistInfo {
  name: string
  description: string | null
  max_members: number
  member_count: number
}

// ── API ──────────────────────────────────────────────────────────────────────

export const l2Api = {
  sentimentOverview: (date?: string, config?: RequestConfig) =>
    api.get<L2SentimentOverview>(
      `/l2/sentiment/overview${date ? `?date=${date}` : ''}`,
      config,
    ),

  flowsRanking: (
    params?: { watchlist?: string; limit?: number; lookback_bars?: number; date?: string },
    config?: RequestConfig,
  ) => {
    const q = new URLSearchParams()
    if (params?.watchlist) q.set('watchlist', params.watchlist)
    if (params?.limit != null) q.set('limit', String(params.limit))
    if (params?.lookback_bars != null) q.set('lookback_bars', String(params.lookback_bars))
    if (params?.date) q.set('date', params.date)
    const qs = q.toString()
    return api.get<L2FlowsRanking>(`/l2/flows/ranking${qs ? `?${qs}` : ''}`, config)
  },

  stockFlows: (assetId: string, date?: string, config?: RequestConfig) =>
    api.get<L2StockFlows>(
      `/l2/flows/${encodeURIComponent(assetId)}${date ? `?date=${date}` : ''}`,
      config,
    ),

  /** Existing datasets endpoints (L2-T1) consumed by the monitor page. */
  watchlists: (config?: RequestConfig) =>
    api.get<{ watchlists: WatchlistInfo[] }>('/datasets/watchlists', config),

  watchlistMembers: (name: string, config?: RequestConfig) =>
    api.get<{ name: string; asset_ids: string[] }>(
      `/datasets/watchlists/${encodeURIComponent(name)}/members`,
      config,
    ),
}
