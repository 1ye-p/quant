/**
 * Tri-panel #3 — M2 large-order net ratio, diverging bars (design §4.3-3).
 *
 * M2 is the BAR-LEVEL ratio (per-minute flow / turnover — semantics lock
 * §11-1): positive bars red, negative bars green. Complements M1's
 * cumulative view ("this minute" vs "this day"). The optional D1 series
 * (main buy amount share) overlays as a brand dashed LINE — line-style
 * vs bar distinction keeps it color-blind readable.
 */

import {
  Bar,
  Cell,
  ComposedChart,
  Line,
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
  showD1: boolean
  ariaLabel: string
}

export function DivergingBarChart({ data, syncId, showD1, ariaLabel }: Props) {
  const { t } = useTranslation()
  return (
    <div role="img" aria-label={ariaLabel} data-testid="l2-m2-chart">
      <ResponsiveContainer width="100%" height={180}>
        <ComposedChart data={data} syncId={syncId} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
          <XAxis
            dataKey="t"
            tick={{ fontSize: 11 }}
            stroke="var(--text-muted)"
            interval="preserveStartEnd"
            minTickGap={48}
          />
          <YAxis
            tickFormatter={(v: number) => `${v >= 0 ? '+' : '−'}${Math.abs(v * 100).toFixed(0)}%`}
            tick={{ fontSize: 11 }}
            stroke="var(--text-muted)"
          />
          <Tooltip
            formatter={(value: number | string, name: string) =>
              name === 'm2'
                ? [`${value != null && +value >= 0 ? '+' : '−'}${(Math.abs(Number(value)) * 100).toFixed(1)}%`, t('component.charts.l2.tooltip_net_ratio')]
                : [`${(Number(value) * 100).toFixed(1)}%`, t('page.l2_monitor.stock.toggle_d1')]
            }
          />
          <ReferenceLine y={0} stroke="var(--text-muted)" strokeDasharray="2 3" />
          <Bar dataKey="m2" isAnimationActive={false}>
            {data.map((row, i) => (
              <Cell
                key={i}
                fill={row.m2 != null && row.m2 >= 0 ? 'var(--price-up)' : 'var(--price-down)'}
              />
            ))}
          </Bar>
          {showD1 && (
            <Line
              type="monotone"
              dataKey="d1"
              stroke="var(--brand-500)"
              strokeWidth={1.4}
              strokeDasharray="5 3"
              dot={false}
              isAnimationActive={false}
              connectNulls
            />
          )}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  )
}
