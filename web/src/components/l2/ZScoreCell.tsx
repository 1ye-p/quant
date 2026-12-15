/**
 * Inline z-score bar cell for the flow ranking DataTable (design §4.2).
 *
 * Table-ized "Bar + always-visible value label": a div bar whose width is
 * proportional to |z| (clamped at 3 for layout stability) plus the exact
 * value text always visible (AAA — the value label is never hidden behind
 * hover). Bar color follows the sign via the CN price tokens; the signed
 * text is the color-blind second channel (§7).
 */

import { formatSigned } from './format'

const Z_WIDTH_SCALE = 3.0 // |z| at which the inline bar saturates

export function ZScoreCell({ value }: { value: number | null | undefined }) {
  if (value == null || Number.isNaN(value)) return <span>—</span>
  const pct = Math.min(Math.abs(value) / Z_WIDTH_SCALE, 1) * 100
  const color = value >= 0 ? 'var(--price-up)' : 'var(--price-down)'
  return (
    <span className="inline-flex items-center gap-2 tabular-nums" data-testid="l2-z-cell">
      <span className="inline-block h-2 rounded-sm bg-bg-tertiary" style={{ width: 64 }} aria-hidden="true">
        <span
          className="block h-full rounded-sm"
          style={{ width: `${pct}%`, backgroundColor: color }}
        />
      </span>
      <span className="text-xs font-semibold" style={{ color }}>
        {formatSigned(value)}
      </span>
    </span>
  )
}
