/**
 * Decision summary card (Phase 4 T3).
 *
 * Top-of-page card: core metrics row (from existing run metrics, not
 * recomputed) + validation badge + rule-generated credibility points and
 * next-step recommendation + reproducibility anchors.
 */

import { useTranslation } from 'react-i18next'
import type { Backtest, ExternalIndicatorRef } from '@/lib/types'
import {
  buildCredibilityPoints,
  buildNextSteps,
  suiteBadgeState,
} from '@/lib/validationSummary'
import { ValidationBadge, useValidationSuite } from './ValidationPanel'

const KIND_STYLES: Record<string, string> = {
  good: 'text-green-700',
  bad: 'text-red-700',
  neutral: 'text-gray-600',
}

const KIND_ICONS: Record<string, string> = { good: '✓', bad: '✗', neutral: '·' }

/** S2-T3: alignment rule code → T+0/T+1 label key. */
function ruleLabelKey(rule: string | null | undefined): string {
  if (rule === 'A') return 'page.backtest.validation.decision.external.rule_a'
  if (rule === 'B') return 'page.backtest.validation.decision.external.rule_b'
  return 'page.backtest.validation.decision.external.unknown'
}

export function DecisionSummaryCard({ detail }: { detail: Backtest | undefined }) {
  const { t } = useTranslation()
  const runId = detail?.run_id
  const { suite } = useValidationSuite(runId)
  const badge = suiteBadgeState(suite)
  const points = buildCredibilityPoints(suite)
  const nextSteps = buildNextSteps(suite)
  const m = detail?.metrics
  const extRefs = detail?.external_indicators ?? []

  const extTooltip = (r: ExternalIndicatorRef): string => {
    const parts: string[] = []
    if (r.coverage_from && r.coverage_to) {
      parts.push(
        t('page.backtest.validation.decision.external.coverage', {
          from: r.coverage_from,
          to: r.coverage_to,
        }),
      )
    } else {
      parts.push(t('page.backtest.validation.decision.external.unknown'))
    }
    if (typeof r.n_assets === 'number' && r.n_assets > 0) {
      parts.push(
        t('page.backtest.validation.decision.external.assets', { n: r.n_assets }),
      )
    } else if (r.level === 'market') {
      parts.push(t('page.backtest.validation.decision.external.market_level'))
    }
    return parts.join(' · ')
  }

  return (
    <div className="card p-4 space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-gray-700">
          {t('page.backtest.validation.decision.title')}
        </h3>
        <ValidationBadge runId={runId} />
      </div>

      {/* Core metrics row */}
      {m && (
        <div className="grid grid-cols-3 gap-4">
          <div>
            <div className="text-xs text-gray-500">{t('common.metric.total_return')}</div>
            <div className={`text-lg font-semibold ${m.total_return < 0 ? 'text-red-600' : ''}`}>
              {(m.total_return * 100).toFixed(1)}%
            </div>
          </div>
          <div>
            <div className="text-xs text-gray-500">{t('common.metric.sharpe_ratio')}</div>
            <div className={`text-lg font-semibold ${m.sharpe_ratio < 0 ? 'text-red-600' : ''}`}>
              {Number(m.sharpe_ratio ?? 0).toFixed(3)}
            </div>
          </div>
          <div>
            <div className="text-xs text-gray-500">{t('common.metric.max_drawdown')}</div>
            <div className="text-lg font-semibold text-red-600">
              {(m.max_drawdown * 100).toFixed(1)}%
            </div>
          </div>
        </div>
      )}

      {/* Credibility points + next step */}
      {badge !== 'not_run' && points.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="space-y-1">
            <div className="text-xs font-medium text-gray-500">
              {t('page.backtest.validation.decision.points_title')}
            </div>
            {points.map((p) => (
              <div key={p.key} className={`text-sm ${KIND_STYLES[p.kind]}`}>
                {KIND_ICONS[p.kind]} {t('page.backtest.' + p.key)}
              </div>
            ))}
          </div>
          <div className="space-y-1">
            <div className="text-xs font-medium text-gray-500">
              {t('page.backtest.validation.decision.next_title')}
            </div>
            {nextSteps.map((key) => (
              <div key={key} className="text-sm text-gray-700">
                → {t('page.backtest.' + key)}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Reproducibility anchors */}
      <div className="text-xs text-gray-400 flex flex-wrap gap-x-4 gap-y-1 border-t border-gray-100 pt-2">
        <span>
          {t('page.backtest.validation.decision.anchors.dataset')}:{' '}
          <span className="font-mono">{detail?.dataset_version ?? '—'}</span>
        </span>
        <span>
          {t('page.backtest.validation.decision.anchors.strategy')}:{' '}
          <span className="font-mono">{detail?.strategy_id ?? '—'}</span>
        </span>
        <span>
          {t('page.backtest.validation.decision.anchors.run')}:{' '}
          <span className="font-mono">{runId ?? '—'}</span>
        </span>
        <span>
          {t('page.backtest.validation.decision.anchors.created')}:{' '}
          <span className="font-mono">
            {detail?.started_at ? String(detail.started_at).slice(0, 19).replace('T', ' ') : '—'}
          </span>
        </span>
        {/* S2-T3: 外部指标审计锚点 — 无引用显示 —；有引用逐个渲染真数据
            （{key}：T+1 对齐，来源 X，导入于 Y，覆盖范围进 tooltip）；
            元数据缺失的字段诚实显示 unknown（tags 留痕于 run 落盘侧） */}
        <span>
          {t('page.backtest.validation.decision.anchors.external_source')}:{' '}
          {extRefs.length === 0 && '—'}
        </span>
        {extRefs.map((r) => (
          <span key={r.key} className="font-mono" title={extTooltip(r)}>
            {t('page.backtest.validation.decision.external.item', {
              key: r.key,
              rule: t(ruleLabelKey(r.rule)),
              source: r.source ?? t('page.backtest.validation.decision.external.unknown'),
              imported:
                r.imported_at && r.imported_at.length >= 10
                  ? r.imported_at.slice(0, 10)
                  : t('page.backtest.validation.decision.external.unknown'),
            })}
          </span>
        ))}
      </div>
    </div>
  )
}
