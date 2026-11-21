/**
 * S1-T3 G5: stress-test 404 (no portfolio return data) must render a
 * reason-and-way-out empty state in the Risk tab instead of silently
 * hiding the section.
 */

import { renderWithProviders } from '../../test-utils'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { backtestsApi } from '@/lib/api'
import { ApiError } from '@/lib/api/errors'
import { BacktestRiskTab } from '../backtest-tabs/BacktestRiskTab'

// jsdom lacks ResizeObserver; the rolling-risk charts always mount when the
// risk-rolling query resolves, and recharts needs it.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
if (!('ResizeObserver' in globalThis)) {
  ;(globalThis as { ResizeObserver?: unknown }).ResizeObserver = ResizeObserverStub
}

vi.mock('@/lib/api', () => ({
  backtestsApi: {
    getRiskRolling: vi.fn(),
    getDrawdowns: vi.fn(),
    getDrawdownTimeseries: vi.fn(),
    getReturnDistribution: vi.fn(),
    getCorrelation: vi.fn(),
    getFactorExposure: vi.fn(),
    getStressTest: vi.fn(),
    getRiskContribution: vi.fn(),
  },
}))

const mockedStress = vi.mocked(backtestsApi.getStressTest)

function renderRiskTab() {
  return renderWithProviders(
    <Routes>
      <Route path="/backtests/:id/risk" element={<BacktestRiskTab />} />
    </Routes>,
    { route: '/backtests/run-123/risk' },
  )
}

describe('BacktestRiskTab — stress-test empty state with reason', () => {
  beforeEach(() => {
    vi.mocked(backtestsApi.getRiskRolling).mockResolvedValue({ data: [] } as never)
    vi.mocked(backtestsApi.getDrawdowns).mockResolvedValue({} as never)
    vi.mocked(backtestsApi.getDrawdownTimeseries).mockResolvedValue({} as never)
    vi.mocked(backtestsApi.getReturnDistribution).mockResolvedValue({} as never)
    vi.mocked(backtestsApi.getCorrelation).mockResolvedValue({} as never)
    vi.mocked(backtestsApi.getFactorExposure).mockResolvedValue({} as never)
    vi.mocked(backtestsApi.getRiskContribution).mockResolvedValue({} as never)
    mockedStress.mockReset()
  })

  it('404 shows the no-portfolio-return guidance instead of hiding the section', async () => {
    mockedStress.mockRejectedValue(new ApiError("No return data for run 'run-123'", { status: 404 }))

    renderRiskTab()

    expect(await screen.findByTestId('stress-empty')).toBeInTheDocument()
    expect(screen.getByText(/无组合收益数据/)).toBeInTheDocument()
    expect(screen.getByText(/成交记录/)).toBeInTheDocument()
  })

  it('non-404 stress error does not render the empty-state card', async () => {
    mockedStress.mockRejectedValue(new ApiError('boom', { status: 500 }))

    renderRiskTab()

    await vi.waitFor(() => expect(mockedStress).toHaveBeenCalled())
    await vi.waitFor(() => {
      expect(screen.queryByTestId('stress-empty')).not.toBeInTheDocument()
    })
  })
})
