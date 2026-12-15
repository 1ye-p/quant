/**
 * Tri-panel #2 — M1 main net inflow, zero-split area (design §4.3-2).
 *
 * M1 is the vendor CUMULATIVE series (design §11-1 semantics lock): the
 * line is drawn directly from raw values. Positive region fills red,
 * negative fills green — both at 20% opacity with a solid stroke, and the
 * zero reference line is always visible.
 */

import {
  Area,
  ComposedChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { useTranslation } from 'react-i18next'
import type { TriRow } from './triData'

interface Props {
  data: TriRow[]
  syncId: string
  locale: string
  ariaLabel: string
}

function compact(v: number, locale: string): string {
  return new Intl.NumberFormat(locale, {
    notation: 'compact',
    maximumFractionDigits: 2,
  }).format(v)
}

export function ZeroSplitAreaChart({ data, syncId, locale, ariaLabel }: Props) {
  const { t } = useTranslation()
  return (
    <div role="img" aria-label={ariaLabel} data-testid="l2-m1-chart">
      <ResponsiveContainer width="100%" height={180}>
        <ComposedChart data={data} syncId={syncId} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
          <XAxis dataKey="t" hide />
          <YAxis
            tickFormatter={(v: number) => compact(v, locale)}
            tick={{ fontSize: 11 }}
            stroke="var(--text-muted)"
          />
          <Tooltip
            formatter={(value: number | string) => [
              `${value != null && +value >= 0 ? '+' : '−'}${compact(Math.abs(Number(value)), locale)}`,
              t('component.charts.l2.tooltip_net_inflow'),
            ]}
          />
          <ReferenceLine y={0} stroke="var(--text-muted)" strokeDasharray="2 3" />
          <Area
            type="monotone"
            dataKey="m1pos"
            stroke="var(--price-up)"
            fill="var(--price-up)"
            fillOpacity={0.2}
            strokeWidth={1.4}
            connectNulls={false}
            isAnimationActive={false}
          />
          <Area
            type="monotone"
            dataKey="m1neg"
            stroke="var(--price-down)"
            fill="var(--price-down)"
            fillOpacity={0.2}
            strokeWidth={1.4}
            connectNulls={false}
            isAnimationActive={false}
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  )
}
