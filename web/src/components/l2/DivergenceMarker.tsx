/**
 * M4 divergence marker (design §2.5 / §4.3): a ▲ SHAPE marker (not a color
 * channel) overlaid on the price and M1 charts at divergence minutes.
 * Shape + text annotation is the color-blind-safe anomaly encoding chosen
 * over color-only marking.
 */

interface MarkerProps {
  cx?: number
  cy?: number
  payload?: { div?: number }
}

export function DivergenceMarker(props: MarkerProps) {
  const { cx, cy, payload } = props
  if (payload?.div !== 1 || cx == null || cy == null) return <g />
  // 6px equilateral triangle above the point
  const s = 6
  const d = `M ${cx} ${cy - s * 1.6} L ${cx - s} ${cy + s * 0.4} L ${cx + s} ${cy + s * 0.4} Z`
  return (
    <path
      d={d}
      fill="var(--warning)"
      stroke="var(--warning)"
      strokeWidth={0.5}
      data-testid="l2-divergence-marker"
    />
  )
}
