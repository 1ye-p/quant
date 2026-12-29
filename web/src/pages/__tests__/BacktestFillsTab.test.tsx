/**
 * Backlog #1 / W1 / W1H: fills_persisted run tag must surface in the Fills tab.
 * Four-state empty table (each empty state carries its WHY):
 *   - fills_persisted=false → not-persisted reason + recovery hint (+ banner
 *     with the structured fills_error reason)
 *   - fills_persisted=true + fills_count=0 → "zero fills" is itself a result
 *   - fills_persisted=true + fills_count>0 or absent (pre-W1H runs) while the
 *     read-back is empty → anomaly: persisted but read back zero (宁警勿瞒 —
 *     old runs without the count land here too)
 *   - tag absent entirely (pre-S1-T8 old runs) → generic empty state (compat)
 */

import { renderWithProviders } from '../../test-utils'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { backtestsApi } from '@/lib/api'
import { BacktestFillsTab } from '../backtest-tabs/BacktestFillsTab'

vi.mock('@/lib/api', () => ({
  backtestsApi: {
    get: vi.fn(),
    getFills: vi.fn().mockResolvedValue({ items: [], total: 0, offset: 0, limit: 50 }),
  },
}))

const mockedGet = vi.mocked(backtestsApi.get)

function renderFillsTab() {
  return renderWithProviders(
    <Routes>
      <Route path="/backtests/:id/fills" element={<BacktestFillsTab />} />
    </Routes>,
    { route: '/backtests/run-123/fills' },
  )
}

const RUN_BASE = {
  run_id: 'run-123',
  engine: 'vector',
  strategy_id: 's1',
  dataset_version: 'v1',
  started_at: '2026-01-01',
  completed_at: '2026-01-02',
  status: 'completed',
} as const

describe('BacktestFillsTab — fills persistence failure surfacing', () => {
  beforeEach(() => {
    mockedGet.mockReset()
  })

  it('shows the failure banner + reason when tags.fills_persisted === false', async () => {
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: JSON.stringify({
        fills_persisted: false,
        fills_error: 'RuntimeError: simulated fills write failure',
      }),
    } as never)

    renderFillsTab()

    expect(await screen.findByTestId('fills-persist-failure')).toBeInTheDocument()
    expect(screen.getByText(/成交记录持久化失败/)).toBeInTheDocument()
    expect(screen.getByTestId('fills-persist-error')).toHaveTextContent(
      'RuntimeError: simulated fills write failure',
    )
    // W1: the empty table itself explains why it is empty (not a bare generic message)
    expect(await screen.findByText(/该 run 未落盘成交明细（fills_persisted=false）/)).toBeInTheDocument()
  })

  it('shows "zero fills" empty text when fills_persisted=true, fills_count=0 and fills are empty', async () => {
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: JSON.stringify({ fills_persisted: true, fills_count: 0 }),
    } as never)

    renderFillsTab()

    expect(await screen.findByText(/该 run 无成交/)).toBeInTheDocument()
    expect(screen.queryByText(/暂无成交记录/)).not.toBeInTheDocument()
    expect(screen.queryByTestId('fills-persist-failure')).not.toBeInTheDocument()
  })

  it('shows the read-back anomaly text when fills_count>0 but read-back is empty', async () => {
    // W1H: tag says N fills were persisted, yet the fills query returns zero —
    // this is a data-lake / permission anomaly, NOT "no fills".
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: JSON.stringify({ fills_persisted: true, fills_count: 12 }),
    } as never)

    renderFillsTab()

    expect(await screen.findByText(/成交明细已落盘但读取为空/)).toBeInTheDocument()
    expect(screen.queryByText(/该 run 无成交/)).not.toBeInTheDocument()
    expect(screen.queryByText(/暂无成交记录/)).not.toBeInTheDocument()
    expect(screen.queryByTestId('fills-persist-failure')).not.toBeInTheDocument()
  })

  it('old W1 runs (true, no fills_count) with empty read-back land on the anomaly state — 宁警勿瞒', async () => {
    // Pre-W1H runs stamp fills_persisted=true without fills_count; an empty
    // read-back there is indistinguishable from the anomaly, so warn rather
    // than report a false "zero fills".
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: JSON.stringify({ fills_persisted: true }),
    } as never)

    renderFillsTab()

    expect(await screen.findByText(/成交明细已落盘但读取为空/)).toBeInTheDocument()
    expect(screen.queryByText(/该 run 无成交/)).not.toBeInTheDocument()
  })

  it('falls back to the generic empty state when the tag is absent (old runs)', async () => {
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: null,
    } as never)

    renderFillsTab()

    expect(await screen.findByText(/暂无成交记录/)).toBeInTheDocument()
    expect(screen.queryByText(/该 run 无成交/)).not.toBeInTheDocument()
    expect(screen.queryByText(/该 run 未落盘成交明细/)).not.toBeInTheDocument()
    expect(screen.queryByText(/成交明细已落盘但读取为空/)).not.toBeInTheDocument()
  })

  it('does not show the banner for malformed (non-dict) tags', async () => {
    mockedGet.mockResolvedValue({
      ...RUN_BASE,
      tags: '["legacy", "tags"]',
    } as never)

    renderFillsTab()

    await waitFor(() => {
      expect(screen.queryByTestId('fills-persist-failure')).not.toBeInTheDocument()
    })
  })
})
