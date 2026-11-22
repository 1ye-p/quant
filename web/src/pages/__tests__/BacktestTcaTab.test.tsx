/**
 * S1-T3 G5: TCA 404 must render an actionable guidance state (analysis not
 * generated → trigger /analyze + retry), not a generic empty table. Also
 * distinguishes 404 from 200-with-zero-trades (no fills).
 */

import { renderWithProviders } from '../../test-utils'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, fireEvent } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { backtestsApi } from '@/lib/api'
import { ApiError } from '@/lib/api/errors'
import { BacktestTcaTab } from '../backtest-tabs/BacktestTcaTab'

vi.mock('@/lib/api', () => ({
  backtestsApi: {
    getTca: vi.fn(),
    getFills: vi.fn().mockResolvedValue({ items: [], total: 0, offset: 0, limit: 10000 }),
    triggerAnalysis: vi.fn().mockResolvedValue({ job_id: 'j1', run_id: 'run-123', status: 'running' }),
  },
}))

vi.mock('sonner', () => ({ toast: { info: vi.fn(), error: vi.fn() } }))

const mockedGetTca = vi.mocked(backtestsApi.getTca)
const mockedTrigger = vi.mocked(backtestsApi.triggerAnalysis)

function renderTcaTab() {
  return renderWithProviders(
    <Routes>
      <Route path="/backtests/:id/tca" element={<BacktestTcaTab />} />
    </Routes>,
    { route: '/backtests/run-123/tca' },
  )
}

describe('BacktestTcaTab — empty states with reason and way out', () => {
  beforeEach(() => {
    mockedGetTca.mockReset()
    mockedTrigger.mockClear()
  })

  it('404 shows "not generated" guidance with trigger-analysis + retry buttons', async () => {
    mockedGetTca.mockRejectedValue(new ApiError("No TCA data for run 'run-123'", { status: 404 }))

    renderTcaTab()

    expect(await screen.findByTestId('tca-not-generated')).toBeInTheDocument()
    expect(screen.getByText('交易成本分析未生成')).toBeInTheDocument()
    expect(screen.getByTestId('tca-trigger-analysis')).toBeInTheDocument()
    expect(screen.getByTestId('tca-retry')).toBeInTheDocument()
    // not the generic no-data copy
    expect(screen.queryByText('暂无成交数据可供成本分析')).not.toBeInTheDocument()
  })

  it('trigger button calls the analyze endpoint', async () => {
    mockedGetTca.mockRejectedValue(new ApiError("No TCA data for run 'run-123'", { status: 404 }))

    renderTcaTab()

    fireEvent.click(await screen.findByTestId('tca-trigger-analysis'))
    await vi.waitFor(() => expect(mockedTrigger).toHaveBeenCalledWith('run-123'))
  })

  it('200 with zero trades shows the no-fills empty state (not the 404 guidance)', async () => {
    mockedGetTca.mockResolvedValue({ num_trades: 0 } as never)

    renderTcaTab()

    expect(await screen.findByTestId('tca-no-fills')).toBeInTheDocument()
    expect(screen.getByText('暂无成交数据可供成本分析')).toBeInTheDocument()
    expect(screen.queryByTestId('tca-not-generated')).not.toBeInTheDocument()
  })

  it('non-404 error shows load-failed state with retry', async () => {
    mockedGetTca.mockRejectedValue(new ApiError('boom', { status: 500 }))

    renderTcaTab()

    expect(await screen.findByTestId('tca-error')).toBeInTheDocument()
    expect(screen.getByTestId('tca-retry')).toBeInTheDocument()
    expect(screen.queryByTestId('tca-not-generated')).not.toBeInTheDocument()
  })
})
