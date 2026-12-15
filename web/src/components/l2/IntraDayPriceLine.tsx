/**
 * Tri-panel #1 — intraday price line (design §4.3-1).
 *
 * Line + right-axis percent (prev-close base); line color follows the
 * day's sign (CN convention: red up / green down); M4 divergence minutes
 * carry a ▲ shape marker. No volume sub-chart: price is context here,
 * not the protagonist.
 */

import {
  ComposedChart,
  Line,
  ResponsiveContainer,
  Scatter,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { useTranslation } from 'react-i18next'
import type { TriRow } from './triData'
import { DivergenceMarker } from './DivergenceMarker'

interface Props {
  data: TriRow[]
  syncId: string
  ariaLabel: string
}

export function IntraDayPriceLine({ data, syncId, ariaLabel }: Props) {
  const { t } = useTranslation()
  const lastPct = [...data].reverse().find(r => r.pct != null)?.pct ?? 0
  const up = lastPct >= 0
  const lineColor = up ? 'var(--price-up)' : 'var(--price-down)'
  return (
    <div role="img" aria-label={ariaLabel} data-testid="l2-price-chart">
      <ResponsiveContainer width="100%" height={180}>
        <ComposedChart data={data} syncId={syncId} margin={{ top: 8, right: 52, bottom: 0, left: 8 }}>
          <XAxis dataKey="t" hide />
          <YAxis
            orientation="right"
            domain={['auto', 'auto']}
            tickFormatter={(v: number) => `${v >= 0 ? '+' : '−'}${Math.abs(v * 100).toFixed(1)}%`}
            tick={{ fontSize: 11 }}
            stroke="var(--text-muted)"
          />
          <Tooltip
            formatter={(value: number | string, name: string) =>
              name === 'pct'
                ? [`${value != null && +value >= 0 ? '+' : '−'}${Math.abs(Number(value) * 100).toFixed(2)}%`, t('component.charts.l2.tooltip_pct')]
                : [String(value), t('component.charts.l2.tooltip_pct')]
            }
            labelFormatter={(l: string) => String(l)}
          />
          <Line
            type="monotone"
            dataKey="pct"
            stroke={lineColor}
            strokeWidth={1.6}
            dot={false}
            isAnimationActive={false}
            connectNulls
          />
          <Scatter
            data={data}
            dataKey="pct"
            shape={<DivergenceMarker />}
            isAnimationActive={false}
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  )
}
