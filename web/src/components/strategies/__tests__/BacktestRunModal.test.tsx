/**
 * S0-T5 死配置诚实化 — BacktestRunModal 提交体断言：
 * - WF 模式提交体含 walk_forward.train_ratio（G4 接线）
 * - 提交体不含 eval_mode（字段已删）与 valid ratio（WF 下无此概念）
 * - OOS 模式只提交 train_end_date
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import '../../../test-utils'
import { BacktestRunModal } from '../BacktestRunModal'

const createMock = vi.fn().mockResolvedValue({ job_id: 'job-1', status: 'running' })

vi.mock('@/lib/api', () => ({
  backtestsApi: {
    create: (...args: unknown[]) => createMock(...args),
    pollJob: vi.fn(),
    list: vi.fn().mockResolvedValue({ items: [], total: 0 }),
  },
  datasetsApi: {
    list: vi.fn().mockResolvedValue({
      items: [{ version_id: 'v1', dataset_name: 'ds', start_date: '2025-01-01', end_date: '2025-06-30', is_current: true }],
    }),
    universes: vi.fn().mockResolvedValue({ predefined: [], custom: [] }),
  },
  mlApi: {
    experiments: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    modelsCatalog: vi.fn().mockResolvedValue({}),
  },
}))

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  Toaster: () => null,
}))

function renderModal(configText: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <BacktestRunModal strategyId="s1" configText={configText} onClose={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

async function submitWithSplit() {
  const btn = screen.getByRole('button', { name: '执行回测' })
  await waitFor(() => expect(btn).not.toBeDisabled())
  fireEvent.click(btn)
  await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1))
  return createMock.mock.calls[0][0] as Record<string, any>
}

describe('BacktestRunModal — S0-T5 dead config honesty', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    createMock.mockResolvedValue({ job_id: 'job-1', status: 'running' })
  })

  it('walkforward body includes train_ratio and drops eval_mode/valid ratio', async () => {
    renderModal('{"strategy_type":"StaticTopN","top_n":10,"factors":["ret_20d"]}')
    // select walkforward split
    fireEvent.change(screen.getByDisplayValue('不分割（用全部数据回测）'), {
      target: { value: 'walkforward' },
    })
    // train pct 70 → 80
    const trainInput = screen.getByDisplayValue('70')
    fireEvent.change(trainInput, { target: { value: '80' } })
    const body = await submitWithSplit()
    expect(body.walk_forward).toBeDefined()
    expect(body.walk_forward.train_ratio).toBeCloseTo(0.8)
    expect(body.walk_forward).not.toHaveProperty('valid_ratio')
    expect(body).not.toHaveProperty('eval_mode')
    // 测试占比展示 = 100 - train
    expect(screen.getByDisplayValue('20')).toBeInTheDocument()
  })

  it('oos body has train_end_date only, no eval_mode', async () => {
    renderModal('{"strategy_type":"StaticTopN","top_n":10,"factors":["ret_20d"]}')
    fireEvent.change(screen.getByDisplayValue('不分割（用全部数据回测）'), {
      target: { value: 'oos' },
    })
    const body = await submitWithSplit()
    expect(body.train_end_date).toBeDefined()
    expect(body).not.toHaveProperty('eval_mode')
    expect(body).not.toHaveProperty('walk_forward')
  })
})
