/**
 * Merged tri-panel chart rows (design §4.3).
 *
 * The three synced charts (price / M1 cumulative / M2 bar-level) consume
 * ONE merged array keyed by ts so Recharts `syncId` crosshair alignment is
 * exact. `div === 1` marks an M4 divergence minute (▲ overlay). Data props
 * update in place on 60s refresh — keys stay stable, charts never remount
 * (§6.2 perf red line).
 */

import type { L2StockFlows } from '@/lib/api/l2'
import { hmOf } from './format'

export interface TriRow {
  ts: string
  t: string
  close?: number
  pct?: number
  m1?: number
  /** zero-split views of m1 (positive / negative region, null on the other side) */
  m1pos?: number | null
  m1neg?: number | null
  m2?: number
  d1?: number
  m5?: number
  z?: number
  div?: number
}

export function buildTriData(flows: L2StockFlows): TriRow[] {
  const byTs = new Map<string, TriRow>()
  const touch = (ts: string) => {
    let row = byTs.get(ts)
    if (!row) {
      row = { ts, t: hmOf(ts) }
      byTs.set(ts, row)
    }
    return row
  }
  for (const p of flows.price) {
    const row = touch(p.ts)
    row.close = p.close
    row.pct = p.pct_chg
  }
  for (const p of flows.series.main_net_inflow_1m) {
    const row = touch(p.ts)
    row.m1 = p.value
    row.m1pos = p.value > 0 ? p.value : null
    row.m1neg = p.value < 0 ? p.value : null
  }
  for (const p of flows.series.main_net_ratio_1m) touch(p.ts).m2 = p.value
  for (const p of flows.series.main_buy_amt_share_1m) touch(p.ts).d1 = p.value
  for (const p of flows.series.active_buy_sell_ratio_1m) touch(p.ts).m5 = p.value
  for (const p of flows.series.flow_zscore_1m) touch(p.ts).z = p.value
  for (const p of flows.series.main_price_divergence_1m) {
    if (p.value === 1) touch(p.ts).div = 1
  }
  return [...byTs.values()].sort((a, b) => (a.ts < b.ts ? -1 : 1))
}

/** Series-only view of a generic {ts, value}[] for sparklines. */
export function seriesValues(
  pts: { ts: string; value: number }[] | undefined,
): number[] {
  return pts?.map(p => p.value) ?? []
}
