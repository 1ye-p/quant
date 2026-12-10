/**
 * S2-T3: DecisionSummaryCard 外部指标审计锚点渲染（三态）。
 *
 * 1. 有引用有元数据 → 「{key}：T+1 对齐，来源 {source}，导入于 {date}」
 * 2. 无引用 → 锚点位退化显示 —（不报错、不显示空壳）
 * 3. 有引用缺元数据 → 字段级 unknown（诚实显示，禁止假数据）
 *
 * zh-CN 断言（renderWithProviders 强制 zh-CN，见 test-utils 说明）。
 */
import { renderWithProviders } from '../../../test-utils'
import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { DecisionSummaryCard } from '../DecisionSummaryCard'

// ValidationPanel 拉起额外查询与轮询 —— 与 BacktestDetailPage 测试同手法 stub。
vi.mock('../../backtests/ValidationPanel', () => ({
  ValidationBadge: () => null,
  useValidationSuite: () => ({ suite: null, isLoading: false }),
}))

const BASE_DETAIL = {
  run_id: 'run_1',
  engine: 'vector',
  strategy_id: 's',
  dataset_version: 'd',
  started_at: '2025-01-02T09:30:00Z',
  completed_at: '2025-01-03T09:30:00Z',
  status: 'completed',
}

describe('DecisionSummaryCard external-indicator anchor (S2-T3)', () => {
  it('renders real metadata for a referenced indicator', () => {
    renderWithProviders(
      <DecisionSummaryCard
        detail={{
          ...BASE_DETAIL,
          external_indicators: [
            {
              key: 'compass_active_cap',
              source: 'compass',
              source_type: 'csv',
              rule: 'B',
              imported_at: '2025-12-01T08:00:00Z',
              coverage_from: '2025-01-02',
              coverage_to: '2025-06-30',
              level: 'stock',
              n_assets: 3,
            },
          ],
        }}
      />,
    )

    const item = screen.getByText(
      'compass_active_cap：T+1 对齐，来源 compass，导入于 2025-12-01',
    )
    expect(item).toBeInTheDocument()
    // 覆盖范围进 tooltip（可折叠展示的最小实现）
    expect(item.getAttribute('title')).toContain('覆盖 2025-01-02 → 2025-06-30')
    expect(item.getAttribute('title')).toContain('3 只个股')
    // 占位符 N/A 不再出现
    expect(screen.queryByText('N/A')).not.toBeInTheDocument()
  })

  it('degrades to — when no external indicators are referenced', () => {
    renderWithProviders(<DecisionSummaryCard detail={{ ...BASE_DETAIL }} />)

    const label = screen.getByText(/外部指标来源/)
    expect(label).toBeInTheDocument()
    expect(screen.queryByText('N/A')).not.toBeInTheDocument()
    expect(label.textContent).toContain('—')
  })

  it('shows honest unknown for referenced-but-missing metadata', () => {
    renderWithProviders(
      <DecisionSummaryCard
        detail={{
          ...BASE_DETAIL,
          external_indicators: [
            {
              key: 'ghost_key',
              source: null,
              rule: null,
              imported_at: null,
              coverage_from: null,
              coverage_to: null,
              level: null,
            },
          ],
        }}
      />,
    )

    expect(
      screen.getByText(
        'ghost_key：unknown，来源 unknown，导入于 unknown',
      ),
    ).toBeInTheDocument()
  })
})
