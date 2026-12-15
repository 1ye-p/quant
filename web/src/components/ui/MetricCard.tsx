/** Reusable metric card for dashboard displays. */
export function MetricCard({ label, value, sub, warn = false, good = false, tone }: {
  label: string; value: string | number; sub?: string; warn?: boolean; good?: boolean
  /**
   * Financial direction tone (L2-T3b, design §8.2-1): up/down map to the CN
   * price tokens (red=up, green=down). System semantics (warn/good) and
   * financial semantics (tone) are two DIFFERENT vocabularies — "up" is not
   * "good". Do not mix: warn/good stay for system state (alert/success),
   * tone stays for price/flow direction.
   */
  tone?: 'up' | 'down' | 'neutral'
}) {
  const toneClass = tone === 'up' ? 'text-price-up' : tone === 'down' ? 'text-price-down' : tone === 'neutral' ? 'text-text-secondary' : ''
  const valueClass = warn ? 'text-red-600' : good ? 'text-green-600' : toneClass || 'text-brand-600'
  const borderClass = warn ? 'border-l-4 border-red-400' : good ? 'border-l-4 border-green-400' : ''
  return (
    <div className={`card text-center py-4 ${borderClass}`}>
      <div className={`text-xl font-bold ${valueClass}`}>{value}</div>
      <div className="text-xs text-gray-500 mt-1">{label}</div>
      {sub && <div className="text-xs text-gray-400 mt-0.5">{sub}</div>}
    </div>
  )
}
