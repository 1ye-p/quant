/**
 * L2 monitor number formatting (design §5.4-1 / §10).
 *
 * Server delivers raw numbers (CNY yuan / ratios / z). All display
 * formatting lives here — Intl.NumberFormat compact per locale
 * (zh: 万/亿, en: K/M/B), never hardcoded suffixes. Every red/green
 * value gets an explicit +/− sign prefix (color-blind double encoding,
 * design §7 hard rule) and every numeric column relies on
 * `tabular-nums` for zero-jitter 60s refreshes.
 */

const MINUS = '−' // U+2212 minus sign

function signPrefix(v: number): string {
  return v > 0 ? '+' : v < 0 ? MINUS : ''
}

/** Compact signed amount, e.g. zh `+18.5亿` / en `+1.9B`. `—` for null. */
export function formatCompactSigned(
  v: number | null | undefined,
  locale: string,
  digits = 2,
): string {
  if (v == null || Number.isNaN(v)) return '—'
  const fmt = new Intl.NumberFormat(locale, {
    notation: 'compact',
    maximumFractionDigits: digits,
  })
  return `${signPrefix(v)}${fmt.format(Math.abs(v))}`
}

/** Signed percent from a ratio, e.g. 0.18 → `+18.0%`. */
export function formatPctSigned(
  v: number | null | undefined,
  digits = 1,
): string {
  if (v == null || Number.isNaN(v)) return '—'
  return `${signPrefix(v)}${(Math.abs(v) * 100).toFixed(digits)}%`
}

/** Unsigned percent from a 0-1 ratio, e.g. 0.86 → `86.0%`. */
export function formatPct(
  v: number | null | undefined,
  digits = 1,
): string {
  if (v == null || Number.isNaN(v)) return '—'
  return `${(v * 100).toFixed(digits)}%`
}

/** Signed z-score / plain ratio with fixed decimals. */
export function formatSigned(
  v: number | null | undefined,
  digits = 2,
): string {
  if (v == null || Number.isNaN(v)) return '—'
  return `${signPrefix(v)}${Math.abs(v).toFixed(digits)}`
}

/** Plain fixed-decimals number (no sign decoration). */
export function formatNum(
  v: number | null | undefined,
  digits = 2,
): string {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toFixed(digits)
}

/** `HH:MM` label from an ISO ts (chart x axis / as-of display). */
export function hmOf(iso: string): string {
  return iso.slice(11, 16)
}
