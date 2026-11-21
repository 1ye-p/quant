/**
 * S0-T5 — TrainForm trainer 下拉仅展示后端白名单（单一事实源端点）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '../../../test-utils'
import { TrainForm } from '../TrainForm'


vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    mlApi: {
      ...actual.mlApi,
      supportedTrainers: vi.fn().mockResolvedValue({
        trainers: [
          { name: 'lgbm', display_name: 'LightGBM' },
          { name: 'xgb', display_name: 'XGBoost' },
          { name: 'xgb_clf', display_name: 'XGBoost Classifier' },
        ],
      }),
    },
    factorAnalyticsApi: {
      ...actual.factorAnalyticsApi,
      versions: vi.fn().mockResolvedValue({ items: [] }),
    },
  }
})

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  Toaster: () => null,
}))

describe('TrainForm — S0-T5 trainer whitelist', () => {
  beforeEach(() => vi.clearAllMocks())

  it('dropdown renders exactly the backend whitelist (no catalog drift)', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    render(
      <QueryClientProvider client={queryClient}>
        <TrainForm onSubmitted={() => {}} />
      </QueryClientProvider>,
    )
    // 等白名单端点数据到达（feature-set 占位 option 会先出现）
    await waitFor(() => {
      const options = screen.getAllByRole('option')
      const values = options.map((o) => (o as HTMLOptionElement).value)
      expect(values).toEqual(['lgbm', 'xgb', 'xgb_clf', ''])
    })
    const values = screen.getAllByRole('option').map((o) => (o as HTMLOptionElement).value)
    // 目录里存在但执行层不支持的模型不得出现
    expect(values).not.toContain('catboost')
    expect(values).not.toContain('lstm')
    expect(values).not.toContain('transformer')
  })
})
