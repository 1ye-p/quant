interface Props { status: string }

const STATUS_CLASS: Record<string, string> = {
  completed: 'bg-green-100 text-green-800',
  done:      'bg-green-100 text-green-800',
  running:   'bg-blue-100 text-blue-800',
  failed:    'bg-red-100 text-red-800',
  pending:   'bg-yellow-100 text-yellow-800',
  ok:        'bg-green-100 text-green-800',
  duplicate: 'bg-gray-100 text-gray-600',
  error:     'bg-red-100 text-red-800',
  // L2 monitor market status (design §8.2-3): open = running-style blue,
  // closed / pre_open = duplicate-style gray, lunch_break = pending-style
  // yellow. Keys match the /l2 sentiment overview market_status enum.
  open:        'bg-blue-100 text-blue-800',
  closed:      'bg-gray-100 text-gray-600',
  pre_open:    'bg-gray-100 text-gray-600',
  lunch_break: 'bg-yellow-100 text-yellow-800',
}

export function StatusBadge({ status }: Props) {
  const cls = STATUS_CLASS[(status ?? '').toLowerCase()] ?? 'bg-gray-100 text-gray-600'
  return <span className={`badge ${cls}`}>{status}</span>
}
