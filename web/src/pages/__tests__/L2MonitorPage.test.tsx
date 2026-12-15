/**
 * L2MonitorPage tests (L2-T3b).
 *
 * Coverage per task card acceptance:
 * - three-zone render (A sentiment strip / B ranking / C tri-panel)
 * - 60s polling without leaks (calls stop after unmount)
 * - empty states with REASONS (members-empty vs no-data vs non-trading day)
 * - stale banner from server-side is_stale (old data stays visible)
 * - dark-theme token assertion (price/semantic classes survive .dark)
 * - mode switch (ranking ↔ momentum, client-side sort)
 * - keyboard row activation (DataTable tabIndex + Enter)
 *
 * Recharts relies on ResizeObserver / SVG measuring jsdom lacks — chart
 * internals are stubbed; assertions target the role="img" wrappers and
 * non-chart DOM (same approach as reportCharts.test.tsx).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor, act, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { renderWithProviders } from '../../test-utils'
import { L2MonitorPage } from '../L2MonitorPage'

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="responsive-container">{children}</div>
  ),
  LineChart: () => <div data-testid="recharts-linechart" />,
  ComposedChart: () => <div data-testid="recharts-composedchart" />,
  BarChart: () => <div data-testid="recharts-barchart" />,
  Line: () => null,
  Area: () => null,
  Bar: () => null,
  Cell: () => null,
  Scatter: () => null,
  XAxis: () => null,
  YAxis: () => null,
  CartesianGrid: () => null,
  ReferenceLine: () => null,
  Tooltip: () => null,
}))

const pts = (values: number[], startMin = 31) =>
  values.map((value, i) => ({
    ts: `2026-12-14T09:${String(startMin + i).padStart(2, '0')}:00+08:00`,
    value,
  }))

function overviewMock(overrides: Record<string, unknown> = {}) {
  return {
    trade_date: '2026-12-14',
    as_of: '2026-12-14T09:34:00+08:00',
    available_at: '2026-12-14T09:34:06+08:00',
    market_status: 'open',
    is_stale: false,
    indicators: {
      ad_ratio: { latest: 1.83, series: pts([1.0, 1.5, 1.7, 1.83]) },
      limit_bust_rate: { latest: 0.12, series: pts([0.1, 0.12]) },
      amt_hhi: { latest: 0.0031, series: pts([0.003, 0.0031]) },
      vol_percentile: { latest: 0.86, threshold: 0.8, series: pts([0.6, 0.86]) },
      sentiment_flow_composite_1m: { latest: 1.42, alert_z: 2.0, series: pts([0.2, 0.9, 1.42]) },
    },
    ...overrides,
  }
}

function rankingMock(rows = [
  {
    asset_id: 'SZSE:000002', name: '万科A', flow_zscore_1m: 2.31,
    main_net_inflow_1m: 3_000_000_000, main_net_ratio_1m: 0.6,
    divergence: 0, rank_now: 1, rank_lookback: 2, // delta = +1
  },
  {
    asset_id: 'SSE:600519', name: '贵州茅台', flow_zscore_1m: 1.1,
    main_net_inflow_1m: 2_000_000_000, main_net_ratio_1m: 0.2,
    divergence: 0, rank_now: 2, rank_lookback: 1, // delta = -1
  },
  {
    asset_id: 'SSE:600000', name: '浦发银行', flow_zscore_1m: -0.5,
    main_net_inflow_1m: 1_000_000_000, main_net_ratio_1m: -0.2,
    divergence: 1, rank_now: 3, rank_lookback: 1, // delta = -2 (▼ biggest move)
  },
]) {
  return {
    watchlist: 'default',
    as_of: '2026-12-14T09:34:00+08:00',
    available_at: '2026-12-14T09:34:06+08:00',
    lookback_bars: 30,
    rows,
    source: 'ifind_vendor',
  }
}

function flowsMock(assetId: string) {
  return {
    asset_id: assetId,
    trade_date: '2026-12-14',
    as_of: '2026-12-14T09:34:00+08:00',
    available_at: '2026-12-14T09:34:06+08:00',
    source: 'ifind_vendor',
    price: [
      { ts: '2026-12-14T09:31:00+08:00', close: 10.5, pct_chg: 0.05 },
      { ts: '2026-12-14T09:32:00+08:00', close: 10.6, pct_chg: 0.06 },
      { ts: '2026-12-14T09:33:00+08:00', close: 10.4, pct_chg: 0.04 },
    ],
    series: {
      main_net_inflow_1m: pts([100, 300, 600]),
      main_net_ratio_1m: pts([0.33, 0.33, 0.33]),
      main_buy_amt_share_1m: pts([0.5, 0.5, 0.5]),
      active_buy_sell_ratio_1m: pts([3.0, 3.0, 3.0]),
      flow_zscore_1m: pts([0.1, 0.2, 0.3]),
      main_price_divergence_1m: pts([1], 33),
    },
    divergence_window_bars: 30,
  }
}

const api = vi.hoisted(() => ({
  sentimentOverview: vi.fn(),
  flowsRanking: vi.fn(),
  stockFlows: vi.fn(),
  watchlists: vi.fn(),
  watchlistMembers: vi.fn(),
}))

vi.mock('@/lib/api/l2', () => ({ l2Api: api }))

/** Wait until the page has actually COMMITTED query data (not just called). */
async function settled() {
  await waitFor(() => {
    expect(screen.getByText('SZSE:000002')).toBeInTheDocument()
  }, { timeout: 3000 })
}

/** Variant for empty-row scenarios (commit of the empty state). */
async function settledEmpty(emptyText: string | RegExp) {
  await waitFor(() => {
    expect(screen.getByText(emptyText)).toBeInTheDocument()
  }, { timeout: 3000 })
}

describe('L2MonitorPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.sentimentOverview.mockResolvedValue(overviewMock())
    api.flowsRanking.mockResolvedValue(rankingMock())
    api.stockFlows.mockResolvedValue(flowsMock('SZSE:000002'))
    api.watchlists.mockResolvedValue({
      watchlists: [{ name: 'default', description: null, max_members: 300, member_count: 2 }],
    })
    api.watchlistMembers.mockResolvedValue({
      name: 'default', asset_ids: ['SSE:600000', 'SZSE:000002'],
    })
    localStorage.removeItem('l2-zoneb-collapsed')
  })

  it('renders all three zones with S-card values and D3 strip', async () => {
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await waitFor(() => expect(screen.getByText('1.83')).toBeInTheDocument(), { timeout: 3000 })
    expect(screen.getByTestId('l2-zone-a')).toBeInTheDocument()
    expect(screen.getByTestId('l2-zone-b')).toBeInTheDocument()
    expect(screen.getByTestId('l2-zone-c')).toBeInTheDocument()
    // S card values (raw numbers formatted at UI layer)
    expect(screen.getAllByTestId('l2-s-card').length).toBe(4)
    expect(screen.getByText('1.83')).toBeInTheDocument() // ad_ratio
    expect(screen.getByText('12.0%')).toBeInTheDocument() // limit_bust_rate
    expect(screen.getByText('0.003')).toBeInTheDocument() // amt_hhi
    expect(screen.getByText('86.0%')).toBeInTheDocument() // vol_percentile
    expect(screen.getByTestId('l2-d3-card')).toBeInTheDocument()
    // vendor note on Zone B
    expect(screen.getAllByText('主力资金口径：同花顺（iFinD）').length).toBeGreaterThan(0)
  })

  it('S4 threshold breach and ad_ratio tone use token classes (dark-safe)', async () => {
    document.documentElement.classList.add('dark')
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await waitFor(() => expect(screen.getByText('1.83')).toBeInTheDocument(), { timeout: 3000 })
    const cards = screen.getAllByTestId('l2-s-card')
    // S4 (vol_percentile 0.86 >= 0.8) alert: warning left border token
    expect(cards[3].className).toContain('border-warning')
    // dark class asserted — token classes are CSS-var driven and theme-agnostic
    expect(document.documentElement.classList.contains('dark')).toBe(true)
    const adRatioValue = within(cards[0] as HTMLElement).getByText('1.83')
    expect(adRatioValue.className).toContain('text-price-up') // >1 → up (CN red)
    expect(adRatioValue.className).toContain('tabular-nums')
    document.documentElement.classList.remove('dark')
  })

  it('ranking row click selects the asset and mounts the tri-panel', async () => {
    const user = userEvent.setup()
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settled()
    const row = screen.getByText('SZSE:000002').closest('tr')!
    await user.click(row)
    await waitFor(() => expect(api.stockFlows).toHaveBeenCalledWith('SZSE:000002'))
    await waitFor(() => {
      expect(screen.getByTestId('l2-price-chart')).toBeInTheDocument()
      expect(screen.getByTestId('l2-m1-chart')).toBeInTheDocument()
      expect(screen.getByTestId('l2-m2-chart')).toBeInTheDocument()
    })
    // M5 stat bar (header) with current ratio
    expect(screen.getByTestId('l2-m5-stat')).toBeInTheDocument()
    expect(screen.getByText('3.00')).toBeInTheDocument()
  })

  it('keyboard: ranking rows are tab-focusable and Enter selects', async () => {
    const user = userEvent.setup()
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settled()
    const row = screen.getByText('SSE:600000').closest('tr')!
    expect(row.tabIndex).toBe(0)
    await user.click(row) // focus via click first
    row.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(api.stockFlows).toHaveBeenCalledWith('SSE:600000'))
  })

  it('momentum mode re-sorts by |rank delta| client-side', async () => {
    const user = userEvent.setup()
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settled()
    // ranking mode: first data row = rank_now 1 (SZSE:000002)
    const tbody = document.querySelector('tbody')!
    expect(within(tbody).getAllByRole('row')[0].textContent).toContain('SZSE:000002')
    await user.click(screen.getByRole('tab', { name: '异动榜' }))
    // momentum: |delta| — SSE:600000 (−2, ▼) beats SZSE:000002 (+1)
    await waitFor(() => {
      const tb = document.querySelector('tbody')!
      expect(within(tb).getAllByRole('row')[0].textContent).toContain('SSE:600000')
      expect(within(tb).getAllByRole('row')[0].textContent).toContain('▼−2')
    })
  })

  it('empty watchlist shows the members-empty reason with action link', async () => {
    api.watchlistMembers.mockResolvedValue({ name: 'default', asset_ids: [] })
    api.flowsRanking.mockResolvedValue(rankingMock([]))
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settledEmpty('监视池为空。去数据集页添加成员后，资金榜才会出现数据。')
    expect(screen.getByTestId('l2-ranking-empty-members')).toBeInTheDocument()
    expect(screen.getByText('监视池为空。去数据集页添加成员后，资金榜才会出现数据。')).toBeInTheDocument()
    expect(screen.getByText('去数据集页添加').closest('a')).toHaveAttribute('href', '/datasets')
  })

  it('members present but no rows shows the no-data reason', async () => {
    api.flowsRanking.mockResolvedValue(rankingMock([]))
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settledEmpty('监视池成员今日无资金流数据（回灌未覆盖或非交易日）。')
  })

  it('zone A empty on a closed market shows the non-trading-day reason', async () => {
    const empty = overviewMock({
      market_status: 'closed',
      is_stale: false,
      indicators: {
        ad_ratio: { latest: null, series: [] },
        limit_bust_rate: { latest: null, series: [] },
        amt_hhi: { latest: null, series: [] },
        vol_percentile: { latest: null, threshold: 0.8, series: [] },
        sentiment_flow_composite_1m: { latest: null, alert_z: 2.0, series: [] },
      },
    })
    api.sentimentOverview.mockResolvedValue(empty)
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settledEmpty('今日无分钟数据：非交易日。')
    // closed badge instead of live dot
    expect(screen.getByTestId('l2-closed-badge')).toBeInTheDocument()
  })

  it('stale banner renders above zones and keeps old data visible', async () => {
    api.sentimentOverview.mockResolvedValue(overviewMock({ is_stale: true }))
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
    await settledEmpty(/已超过 5 分钟未更新/)
    const banner = screen.getByRole('alert')
    expect(banner.textContent).toContain('已超过 5 分钟未更新')
    // old data stays visible (zones still render under the banner)
    expect(screen.getByTestId('l2-zone-a')).toBeInTheDocument()
    expect(screen.getByText('1.83')).toBeInTheDocument()
  })

  it('polls every 60s and stops after unmount (no timer leaks)', async () => {
    vi.useFakeTimers()
    try {
      const utils = renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor' })
      // flush mount effects + initial fetch microtasks
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(api.sentimentOverview).toHaveBeenCalledTimes(1)
      expect(api.flowsRanking).toHaveBeenCalledTimes(1)
      // one interval tick → exactly one silent refetch per polled query
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000)
      })
      expect(api.sentimentOverview).toHaveBeenCalledTimes(2)
      expect(api.flowsRanking).toHaveBeenCalledTimes(2)
      utils.unmount()
      await act(async () => {
        await vi.advanceTimersByTimeAsync(180_000)
      })
      // no further fetches after unmount — intervals cleared (no timer leaks)
      expect(api.sentimentOverview).toHaveBeenCalledTimes(2)
      expect(api.flowsRanking).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  }, 10_000)

  it('warmup note appears when M4 series is empty but others exist', async () => {
    const flows = flowsMock('SZSE:000002')
    flows.series.main_price_divergence_1m = []
    api.stockFlows.mockResolvedValue(flows)
    renderWithProviders(<L2MonitorPage />, { route: '/l2-monitor?asset=SZSE:000002' })
    await waitFor(() => {
      expect(screen.getByTestId('l2-warmup-note')).toBeInTheDocument()
      expect(screen.getByTestId('l2-warmup-note').textContent).toContain('30')
    })
  })
})
