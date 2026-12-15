/**
 * Zone A D3 — sentiment-flow composite thermometer (design §2.1 / §4.1).
 *
 * Signed z-line with the zero line as semantic anchor and ±alert_z
 * reference lines. Brand color (neutral structural data — §1: red/green
 * stay reserved for price/flow semantics).
 */

import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import type { L2SeriesPoint } from '@/lib/api/l2'
import { hmOf } from './format'

interface Props {
  series: L2SeriesPoint[]
  alertZ: number
  ariaLabel: string
}

export function CompositeZeroLine({ series, alertZ, ariaLabel }: Props) {
  const data = series.map(p => ({ t: hmOf(p.ts), v: p.value }))
  return (
    <div role="img" aria-label={ariaLabel} data-testid="l2-d3-chart">
      <ResponsiveContainer width="100%" height={112}>
        <LineChart data={data} margin={{ top: 8, right: 16, bottom: 0, left: 8 }}>
          <XAxis dataKey="t" hide />
          <YAxis
            domain={['auto', 'auto']}
            tick={{ fontSize: 11 }}
            stroke="var(--text-muted)"
          />
          <Tooltip
            formatter={(v: number | string) => [Number(v).toFixed(2), 'z']}
            labelFormatter={(l: string) => String(l)}
          />
          <CartesianGrid stroke="var(--border-light)" vertical={false} />
          <ReferenceLine y={0} stroke="var(--text-muted)" strokeDasharray="2 3" />
          <ReferenceLine y={alertZ} stroke="var(--warning)" strokeDasharray="4 3" />
          <ReferenceLine y={-alertZ} stroke="var(--warning)" strokeDasharray="4 3" />
          <Line
            type="monotone"
            dataKey="v"
            stroke="var(--brand-500)"
            strokeWidth={1.6}
            dot={false}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}
