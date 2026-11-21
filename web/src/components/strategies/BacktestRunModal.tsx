import { useState, useEffect, useMemo, useRef } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { backtestsApi, datasetsApi, mlApi } from '@/lib/api'
import { queryKeys } from '@/lib/queryKeys'
import { toast } from 'sonner'
import { useTranslation } from 'react-i18next'

interface BacktestRunModalProps {
  strategyId: string
  configText: string
  onClose: () => void
}

// ---------- P4: 安全默认 + 档位耗时预估 ----------
// 新用户安全默认：HS300 指数池 + 周频调仓（后端预设名见 UNIVERSE_PRESETS /
// resolve_universe，idx_hs300 = 000300 指数成分股）。
const SAFE_DEFAULT_UNIVERSE = 'idx_hs300'
const SAFE_DEFAULT_FREQ: RebalanceFrequency = '1w'

// 老用户记忆：记住用户在 RunModal 里显式改过的选择（localStorage）。
const RUN_MODAL_DEFAULTS_KEY = 'cquant_run_modal_defaults'

type RebalanceFrequency = '1d' | '1w' | '1mo'
const VALID_FREQS: readonly RebalanceFrequency[] = ['1d', '1w', '1mo']

interface StoredDefaults {
  universe_id?: string
  rebalance_frequency?: RebalanceFrequency
}

function readStoredDefaults(): StoredDefaults {
  try {
    const raw = localStorage.getItem(RUN_MODAL_DEFAULTS_KEY)
    if (!raw) return {}
    const v = JSON.parse(raw) as Record<string, unknown>
    return {
      universe_id: typeof v.universe_id === 'string' ? v.universe_id : undefined,
      rebalance_frequency: VALID_FREQS.includes(v.rebalance_frequency as RebalanceFrequency)
        ? v.rebalance_frequency as RebalanceFrequency
        : undefined,
    }
  } catch {
    return {}
  }
}

function persistDefault(field: keyof StoredDefaults, value: string): void {
  try {
    const cur = readStoredDefaults()
    localStorage.setItem(RUN_MODAL_DEFAULTS_KEY, JSON.stringify({ ...cur, [field]: value }))
  } catch {
    /* localStorage 不可用时静默降级为无记忆 */
  }
}

// universe 档位（与后端 UNIVERSE_PRESETS 对应）：
//   index = HS300 指数池（安全默认，~300 只）
//   mid   = 中证800 类预设（板块/其他指数池，~800-1600 只）
//   full  = 全市场（~5000 只）
type UniverseTier = 'index' | 'mid' | 'full'
const TIER_KNOWN_MID = [
  'sse', 'szse', 'cyb', 'kcb', 'bse',
  'idx_sse', 'idx_szse', 'idx_zz500', 'idx_zz1000', 'idx_cyb', 'idx_kcb50',
]

function universeTier(id: string): UniverseTier | null {
  if (id === SAFE_DEFAULT_UNIVERSE) return 'index'
  if (id === 'all') return 'full'
  return TIER_KNOWN_MID.includes(id) ? 'mid' : null
}

// P5 staged progress: backend job stage → i18n label (raw key as fallback)
const STAGE_I18N_KEYS: Record<string, string> = {
  queued: 'common.stage_queued',
  loading: 'common.stage_loading',
  signals: 'common.stage_signals',
  fills: 'common.stage_fills',
  persisting: 'common.stage_persisting',
  analyzing: 'common.stage_analyzing',
  grid_search: 'common.stage_grid_search',
  running: 'common.stage_running',
}


export function BacktestRunModal({ strategyId, configText, onClose }: BacktestRunModalProps) {
  const { t } = useTranslation()

  const stageLabel = (stage: string): string => {
    const key = STAGE_I18N_KEYS[stage]
    return key ? t(key) : stage
  }
  const navigate = useNavigate()
  const queryClient = useQueryClient()

  const parsed = useMemo(() => {
    try { return JSON.parse(configText) } catch { return {} }
  }, [configText])

  const factors: string[] = parsed.factors ?? ['ret_20d']
  const defaultTopN = parsed.top_n ?? 10

  // F1: DSL 策略声明的股票池（dsl_spec.universe）——初始化最高优先级，
  // 但需在选项表加载后校验：不在选项表中时静默落下一级（不 crash）。
  const dslSpecRecord = (parsed as Record<string, unknown>).dsl_spec as Record<string, unknown> | undefined
  const dslUniverse = typeof dslSpecRecord?.universe === 'string' ? dslSpecRecord.universe : undefined
  const configUniverseId = (parsed as Record<string, unknown>).universe_id as string | undefined

  const [startDate, setStartDate] = useState('2025-01-01')
  const [endDate, setEndDate] = useState('2025-06-30')
  const [topN, setTopN] = useState(String(defaultTopN))
  const [sortFactor, setSortFactor] = useState(factors[0])
  const [datasetVersion, setDatasetVersion] = useState('')
  // F1/P4 默认优先级：DSL dsl_spec.universe > 策略顶层 universe_id >
  // 老用户 localStorage 记忆 > 安全默认（HS300+1w）
  const storedDefaults = useMemo(readStoredDefaults, [])
  const [universeId, setUniverseId] = useState(
    dslUniverse
    ?? configUniverseId
    ?? storedDefaults.universe_id
    ?? SAFE_DEFAULT_UNIVERSE
  )
  const [rebalanceFrequency, setRebalanceFrequency] = useState<RebalanceFrequency>(
    VALID_FREQS.includes((parsed as Record<string, unknown>).rebalance_frequency as RebalanceFrequency)
      ? (parsed as Record<string, unknown>).rebalance_frequency as RebalanceFrequency
      : storedDefaults.rebalance_frequency ?? SAFE_DEFAULT_FREQ
  )
  const [customAssets, setCustomAssets] = useState('')
  // S0-T4: 自定义池解析——逗号/中文逗号/空白分隔，strip + 去空。
  // 空列表时禁用提交（不静默回退全市场）
  const customAssetList = useMemo(
    () => customAssets.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean),
    [customAssets],
  )
  // UI 预选沪深300（服务端不做静默默认，用户可显式切回"无基准"）
  const [benchmarkId, setBenchmarkId] = useState('SSE:000300')
  const [scoringRunId, setScoringRunId] = useState('')
  const [scoringWarning, setScoringWarning] = useState('')
  // P3-7: 非阻断预检警告（后端拼好的中文句子，原样展示）
  const [precheckWarnings, setPrecheckWarnings] = useState<string[]>([])
  const [mlModelVersion, setMlModelVersion] = useState(
    (parsed as Record<string, unknown>).model_version as string
    ?? (parsed as Record<string, unknown>).model_id as string
    ?? ''
  )
  const [mlLabelName, setMlLabelName] = useState(
    (parsed as Record<string, unknown>).label_name as string ?? 'ret_5d'
  )
  const [mlTrainMode, setMlTrainMode] = useState<'existing' | 'new'>(
    (parsed as Record<string, unknown>).ml_config
      ? ((parsed as Record<string, unknown>).ml_config as Record<string, unknown>).train_mode as 'existing' | 'new' ?? 'existing'
      : 'existing'
  )
  const [mlModelType, setMlModelType] = useState(
    ((parsed as Record<string, unknown>).ml_config as Record<string, unknown>)?.model_type as string ?? 'lgbm'
  )
  const [mlNfolds, setMlNfolds] = useState(
    ((parsed as Record<string, unknown>).ml_config as Record<string, unknown>)?.n_splits as number ?? 3
  )
  const [mlGapDays, setMlGapDays] = useState(
    ((parsed as Record<string, unknown>).ml_config as Record<string, unknown>)?.gap_days as number ?? 5
  )

  const [splitMode, setSplitMode] = useState<'none' | 'oos' | 'walkforward'>('none')
  const [trainEndDate, setTrainEndDate] = useState('2024-01-01')
  const [evalMode, setEvalMode] = useState<'test' | 'valid' | 'all'>('test')

  const [wfSplits, setWfSplits] = useState(3)
  const [wfGapDays, setWfGapDays] = useState(5)
  const [wfWindowType, setWfWindowType] = useState<'expanding' | 'sliding'>('expanding')
  const [wfTrainRatio, setWfTrainRatio] = useState(70)
  const [wfValidRatio, setWfValidRatio] = useState(15)

  const { data: datasets } = useQuery({
    queryKey: queryKeys.datasets.list(10),
    queryFn: () => datasetsApi.list(10),
  })

  const { data: universes } = useQuery({
    queryKey: ['datasets', 'universes'],
    queryFn: datasetsApi.universes,
    staleTime: 300_000,
  })

  // F1: dsl_spec.universe 不在选项表时（如后端预设未暴露给前端），静默落
  // 下一级优先级（配置顶层 > localStorage > 安全默认）。仅在初次加载选项
  // 表后校正一次，且只在校正值仍等于初始 dsl 值时才改——不覆盖用户已改选。
  const universeInitCorrected = useRef(false)
  useEffect(() => {
    if (universeInitCorrected.current || !universes?.predefined) return
    universeInitCorrected.current = true
    const available = new Set(universes.predefined.map(u => u.id))
    if (dslUniverse && !available.has(dslUniverse)) {
      setUniverseId(configUniverseId ?? storedDefaults.universe_id ?? SAFE_DEFAULT_UNIVERSE)
    }
  }, [universes, dslUniverse, configUniverseId, storedDefaults.universe_id])

  // F1: 覆盖提示用的显示名（选项表 name，缺失时退回裸 id）
  const universeDisplayName = (id: string): string =>
    universes?.predefined.find(u => u.id === id)?.name ?? id

  const { data: mlExperiments } = useQuery({
    queryKey: ['ml', 'experiments', 'completed'],
    queryFn: () => mlApi.experiments(100),
    enabled: parsed.strategy_type === 'MLModelStrategy',
    staleTime: 30_000,
    select: (data) => data.items?.filter(
      (e: { status: string }) => e.status === 'done'
    ) ?? [],
  })

  const { data: modelsCatalog } = useQuery({
    queryKey: ['ml', 'models', 'catalog'],
    queryFn: mlApi.modelsCatalog,
    enabled: parsed.strategy_type === 'MLModelStrategy',
    staleTime: 300_000,
  })

  // Load pending scoring run from sessionStorage
  useEffect(() => {
    const pending = sessionStorage.getItem('pendingScoring')
    if (pending) {
      try {
        const { runId, start, end } = JSON.parse(pending)
        setScoringRunId(runId ?? '')
        if (start) setStartDate(start)
        if (end) setEndDate(end)
      } catch { /* ignore */ }
      sessionStorage.removeItem('pendingScoring')
    }
  }, [])

  // Auto-select current dataset
  useEffect(() => {
    if (datasets?.items.length && !datasetVersion) {
      const current = datasets.items.find(d => d.is_current) ?? datasets.items[0]
      setDatasetVersion(current.version_id)
    }
  }, [datasets, datasetVersion])

  const [jobId, setJobId] = useState<string | null>(null)

  const { data: jobStatus } = useQuery({
    queryKey: ['backtest-job', jobId],
    queryFn: () => backtestsApi.pollJob(jobId!),
    enabled: !!jobId,
    refetchInterval: (query: any) =>
      query.state.data?.status === 'running' ? 2000 : false,
  })

  const runMutation = useMutation({
    mutationFn: (body: Parameters<typeof backtestsApi.create>[0]) => backtestsApi.create(body),
    onSuccess: (data) => {
      if (data.warning) {
        setScoringWarning(data.warning as string)
      }
      setPrecheckWarnings(data.warnings ?? [])
      queryClient.invalidateQueries({ queryKey: queryKeys.backtests.all })
      if (data.job_id) {
        setJobId(data.job_id)
      } else {
        queryClient.refetchQueries({ queryKey: queryKeys.backtests.all }).then(() => {
          onClose()
          navigate('/backtests')
        })
      }
    },
    onError: (error: Error) => {
      toast.error(t('component.backtest_run_modal.status.submit_failed_prefix') + error.message)
    },
  })

  // Job completion handler
  useEffect(() => {
    if (jobStatus?.status === 'completed') {
      queryClient.refetchQueries({ queryKey: queryKeys.backtests.all }).then(() => {
        onClose()
        navigate(`/backtests?run_id=${jobStatus.run_id}`)
      })
    } else if (jobStatus?.status === 'failed') {
      toast.error(t('component.backtest_run_modal.status.failed_prefix') + (jobStatus.error ?? t('component.backtest_run_modal.status.unknown_error')))
      queryClient.invalidateQueries({ queryKey: queryKeys.backtests.all })
    }
  }, [jobStatus, queryClient, onClose, navigate])

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
      <div className="bg-white rounded-xl shadow-xl w-[500px] max-w-full max-h-[90vh] flex flex-col">
        <div className="flex items-center justify-between p-4 border-b flex-shrink-0">
          <h2 className="font-semibold text-gray-900">{t('component.backtest_run_modal.title')}</h2>
          <button className="text-gray-400 hover:text-gray-600" onClick={onClose}>✕</button>
        </div>
        <div className="p-4 space-y-4 overflow-y-auto flex-1">
          <div>
            <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.strategy')}</label>
            <div className="px-3 py-2 bg-gray-50 border rounded-lg text-sm">{strategyId}</div>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-600 mb-1">{t('common.start_date')}</label>
              <input type="date" className="input w-full" value={startDate} onChange={e => setStartDate(e.target.value)} />
            </div>
            <div>
              <label className="block text-sm text-gray-600 mb-1">{t('common.end_date')}</label>
              <input type="date" className="input w-full" value={endDate} onChange={e => setEndDate(e.target.value)} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.param.top_n')}</label>
              <input type="number" className="input w-full" value={topN} onChange={e => setTopN(e.target.value)} min={1} />
            </div>
            <div>
              <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.sort_factor')}</label>
              <select className="input w-full" value={sortFactor} onChange={e => setSortFactor(e.target.value)}>
                {factors.map(f => <option key={f} value={f}>{f}</option>)}
              </select>
            </div>
          </div>
          <div>
            <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.dataset')}</label>
            <select className="input w-full" value={datasetVersion} onChange={e => setDatasetVersion(e.target.value)}>
              {datasets?.items.map(d => (
                <option key={d.version_id} value={d.version_id}>
                  {d.dataset_name} ({d.start_date} ~ {d.end_date}) — {d.asset_count ?? '?'}{t('component.backtest_run_modal.unit.stocks_suffix')}
                  {d.is_current ? ' ✓' : ''}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-sm text-gray-600 mb-1">{t('component.strategies.params.stock_pool')}</label>
            <select
              className="input w-full"
              data-testid="universe-select"
              value={universeId}
              onChange={e => {
                setUniverseId(e.target.value)
                persistDefault('universe_id', e.target.value)
                if (e.target.value !== 'custom') setCustomAssets('')
              }}
            >
              {universes?.predefined.map(u => (
                <option key={u.id} value={u.id}>{u.name} — {u.description}</option>
              ))}
              <option value="custom">{t('component.backtest_run_modal.option.custom_pool')}</option>
            </select>
          </div>
          {/* F1: DSL 策略股票池被改选时的 amber 覆盖提示（改回一致即消失） */}
          {(() => {
            const dslMismatch = dslUniverse && dslUniverse !== 'all' && universeId !== dslUniverse
            if (!dslMismatch) return null
            return (
              <p className="text-xs text-amber-600" data-testid="universe-override-hint">
                ⚠ {t('component.backtest_run_modal.warning.universe_override', {
                  dsl: universeDisplayName(dslUniverse),
                  current: universeDisplayName(universeId),
                })}
              </p>
            )
          })()}
          {universeId === 'custom' && (
            <div>
              <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.custom_assets')}</label>
              <input
                type="text"
                className="input w-full"
                value={customAssets}
                onChange={e => setCustomAssets(e.target.value)}
                placeholder="SSE:600036,SZSE:000001,SZSE:300750"
                data-testid="custom-assets-input"
              />
              {customAssetList.length === 0 && (
                <p className="text-xs text-amber-600 mt-1" data-testid="custom-assets-empty-hint">
                  {t('component.backtest_run_modal.warning.custom_assets_empty')}
                </p>
              )}
              {customAssetList.length > 0 && (
                <p className="text-xs text-gray-500 mt-1">
                  {t('component.backtest_run_modal.warning.custom_assets_count', { n: customAssetList.length })}
                </p>
              )}
            </div>
          )}
          <div>
            <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.rebalance_frequency')}</label>
            <select
              className="input w-full"
              value={rebalanceFrequency}
              onChange={e => {
                setRebalanceFrequency(e.target.value as RebalanceFrequency)
                persistDefault('rebalance_frequency', e.target.value)
              }}
              data-testid="rebalance-frequency-select"
            >
              <option value="1d">{t('component.backtest_run_modal.option.freq_daily')}</option>
              <option value="1w">{t('component.backtest_run_modal.option.freq_weekly')}</option>
              <option value="1mo">{t('component.backtest_run_modal.option.freq_monthly')}</option>
            </select>
          </div>
          {/* P4: 档位耗时预估（静态文案，非动态计算）。
              数字来源（两套口径）：
              - P1 后（本批基准）：e2e 全市场 5000 股 × 500 交易日 × 1d = 29.5s
                （2026-10 性能批 T4 终验），频率线性除、universe 按股数线性近似换算各档。
              - P1 前（历史口径）：全市场 × 1d ≈ 数分钟、指数池 × 1w ≈ 约 1 分钟级。 */}
          {(() => {
            const tier = universeTier(universeId)
            if (!tier) return null
            return (
              <p className="text-xs text-gray-500" data-testid="time-estimate">
                ⏱ {t('component.backtest_run_modal.estimate.label')}:{' '}
                {t(`component.backtest_run_modal.estimate.${tier}_${rebalanceFrequency}`)}
                {' · '}
                {t('component.backtest_run_modal.estimate.legacy_label')}:{' '}
                {t(`component.backtest_run_modal.estimate.legacy_${tier}_${rebalanceFrequency}`)}
              </p>
            )
          })()}
          {universeTier(universeId) === 'full' && rebalanceFrequency === '1d' && (
            <p className="text-xs text-amber-600" data-testid="slow-combo-warning">
              ⚠ {t('component.backtest_run_modal.warning.slow_combo')}
            </p>
          )}
          <div>
            <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.benchmark')}</label>
            <select value={benchmarkId} onChange={e => setBenchmarkId(e.target.value)} className="input w-full">
              <option value="">{t('component.backtest_run_modal.option.no_benchmark')}</option>
              <option value="SSE:000300">{t('component.backtest_run_modal.option.benchmark_csi300')}</option>
              <option value="SSE:000905">{t('component.backtest_run_modal.option.benchmark_csi500')}</option>
              <option value="SSE:000852">{t('component.backtest_run_modal.option.benchmark_csi1000')}</option>
              <option value="SSE:000001">{t('component.backtest_run_modal.option.benchmark_sse')}</option>
              <option value="SZSE:399001">{t('component.backtest_run_modal.option.benchmark_szse')}</option>
            </select>
            {!benchmarkId && (
              <div className="text-xs text-amber-600 mt-1">
                ⚠ {t('component.backtest_run_modal.hint.no_benchmark')}
              </div>
            )}
          </div>

          {/* ML Model Config */}
          {parsed.strategy_type === 'MLModelStrategy' && (
            <div className="border rounded-lg p-3 bg-blue-50 space-y-3">
              <h4 className="text-sm font-medium text-blue-800">{t('component.backtest_run_modal.label.ml_config')}</h4>
              <div>
                <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.label.train_mode')}</label>
                <div className="flex gap-4 text-sm">
                  <label className="flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="radio"
                      name="ml-train-mode"
                      checked={mlTrainMode === 'existing'}
                      onChange={() => setMlTrainMode('existing')}
                      className="accent-blue-600"
                    />
                    <span>{t('component.backtest_run_modal.option.use_existing_model')}</span>
                  </label>
                  <label className="flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="radio"
                      name="ml-train-mode"
                      checked={mlTrainMode === 'new'}
                      onChange={() => setMlTrainMode('new')}
                      className="accent-blue-600"
                    />
                    <span>{t('component.backtest_run_modal.option.new_train_and_backtest')}</span>
                  </label>
                </div>
              </div>

              {mlTrainMode === 'existing' && (
                <div>
                  <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.label.select_trained_model')}</label>
                  <select
                    value={mlModelVersion}
                    onChange={e => {
                      setMlModelVersion(e.target.value)
                      const exp = mlExperiments?.find(
                        (ex: { run_id: string; model_id?: string }) =>
                          ex.run_id === e.target.value || ex.model_id === e.target.value
                      )
                      if (exp?.target_name) setMlLabelName(exp.target_name)
                    }}
                    className="input w-full text-sm"
                  >
                    <option value="">{t('component.backtest_run_modal.option.select_completed_experiment')}</option>
                    {mlExperiments?.map((exp: {
                      run_id: string
                      model_id?: string
                      trainer_name?: string
                      target_name?: string
                      metrics?: { sharpe?: number }
                      started_at?: string | number
                    }) => (
                      <option key={exp.run_id} value={exp.model_id ?? exp.run_id}>
                        {exp.run_id.slice(0, 10)}... · {exp.trainer_name ?? '—'} · target={exp.target_name ?? '—'}
                        {exp.metrics?.sharpe != null ? ` · Sharpe=${exp.metrics.sharpe.toFixed(2)}` : ''}
                      </option>
                    ))}
                  </select>
                  {mlExperiments !== undefined && mlExperiments.length === 0 && (
                    <p className="text-xs text-gray-400 mt-1">
                      {t('component.backtest_run_modal.hint.no_completed_experiments')}
                    </p>
                  )}
                </div>
              )}

              {mlTrainMode === 'new' && (
                <div className="space-y-3">
                  <div>
                    <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.label.model_type')}</label>
                    <select
                      value={mlModelType}
                      onChange={e => setMlModelType(e.target.value)}
                      className="input w-full text-sm"
                    >
                      {modelsCatalog
                        ? Object.entries(modelsCatalog).map(([key, info]) => (
                            <option key={key} value={key}>
                              {info.display_name} ({info.model_type})
                            </option>
                          ))
                        : <>
                            <option value="lgbm">LightGBM</option>
                            <option value="xgb">XGBoost</option>
                          </>
                      }
                    </select>
                    {modelsCatalog && modelsCatalog[mlModelType]?.description && (
                      <p className="text-xs text-gray-400 mt-1">
                        {modelsCatalog[mlModelType].description}
                      </p>
                    )}
                  </div>
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.param.wf_folds')}</label>
                      <input
                        type="number"
                        className="input w-full text-sm"
                        value={mlNfolds}
                        onChange={e => setMlNfolds(Number(e.target.value))}
                        min={2}
                        max={10}
                      />
                    </div>
                    <div>
                      <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.label.purge_gap')}</label>
                      <input
                        type="number"
                        className="input w-full text-sm"
                        value={mlGapDays}
                        onChange={e => setMlGapDays(Number(e.target.value))}
                        min={0}
                        max={30}
                      />
                    </div>
                  </div>
                  <p className="text-xs text-blue-600 bg-blue-100 rounded px-2 py-1">
                    {t('component.backtest_run_modal.hint.auto_train_walkforward', { folds: mlNfolds })}
                  </p>
                </div>
              )}

              <div>
                <label className="block text-xs text-gray-600 mb-1">{t('component.backtest_run_modal.label.prediction_label')}</label>
                <select
                  value={mlLabelName}
                  onChange={e => setMlLabelName(e.target.value)}
                  className="input w-full text-sm"
                >
                  <option value="ret_1d">{t('component.backtest_run_modal.label_option.ret_1d')}</option>
                  <option value="ret_5d">{t('component.backtest_run_modal.label_option.ret_5d')}</option>
                  <option value="ret_10d">{t('component.backtest_run_modal.label_option.ret_10d')}</option>
                  <option value="ret_20d">{t('component.backtest_run_modal.label_option.ret_20d')}</option>
                </select>
              </div>
            </div>
          )}

          {scoringRunId && (
            <div className="p-2 bg-purple-50 border border-purple-200 rounded text-xs text-purple-700">
              {t('component.backtest_run_modal.hint.scoring_using')}<span className="font-mono">{scoringRunId.slice(0, 12)}...</span>
              <br />{t('component.backtest_run_modal.hint.scoring_locked_range')}
            </div>
          )}

          {/* Data Split Section */}
          <div className="border-t pt-4">
            <label className="block text-sm text-gray-600 mb-2">{t('component.backtest_run_modal.label.data_split')}</label>
            <select
              className="input w-full"
              value={splitMode}
              onChange={e => setSplitMode(e.target.value as typeof splitMode)}
            >
              <option value="none">{t('component.backtest_run_modal.option.split_none')}</option>
              <option value="oos">{t('component.backtest_run_modal.option.split_oos')}</option>
              <option value="walkforward">{t('component.backtest_run_modal.option.split_walkforward')}</option>
            </select>
          </div>

          {splitMode === 'oos' && (
            <div className="grid grid-cols-2 gap-4 pl-4 border-l-2 border-blue-200">
              <div>
                <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.train_end_date')}</label>
                <input type="date" className="input w-full" value={trainEndDate}
                  onChange={e => setTrainEndDate(e.target.value)} />
              </div>
              <div>
                <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.eval_mode')}</label>
                <select className="input w-full" value={evalMode}
                  onChange={e => setEvalMode(e.target.value as typeof evalMode)}>
                  <option value="test">{t('component.backtest_run_modal.option.eval_test')}</option>
                  <option value="valid">{t('component.backtest_run_modal.option.eval_valid')}</option>
                  <option value="all">{t('component.backtest_run_modal.option.eval_all')}</option>
                </select>
              </div>
            </div>
          )}

          {splitMode === 'walkforward' && (
            <div className="pl-4 border-l-2 border-green-200 space-y-3">
              <div className="grid grid-cols-3 gap-3">
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.split_count')}</label>
                  <input type="number" className="input w-full" value={wfSplits}
                    onChange={e => setWfSplits(Number(e.target.value))} min={2} max={10} />
                </div>
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.gap_days')}</label>
                  <input type="number" className="input w-full" value={wfGapDays}
                    onChange={e => setWfGapDays(Number(e.target.value))} min={0} />
                </div>
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.label.window_type')}</label>
                  <select className="input w-full" value={wfWindowType}
                    onChange={e => setWfWindowType(e.target.value as typeof wfWindowType)}>
                    <option value="expanding">{t('component.backtest_run_modal.option.window_expanding')}</option>
                    <option value="sliding">{t('component.backtest_run_modal.option.window_sliding')}</option>
                  </select>
                </div>
              </div>
              <div className="grid grid-cols-3 gap-3">
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.param.train_pct')}</label>
                  <input type="number" className="input w-full" value={wfTrainRatio}
                    onChange={e => setWfTrainRatio(Number(e.target.value))} min={10} max={90} />
                </div>
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.param.valid_pct')}</label>
                  <input type="number" className="input w-full" value={wfValidRatio}
                    onChange={e => setWfValidRatio(Number(e.target.value))} min={5} max={30} />
                </div>
                <div>
                  <label className="block text-sm text-gray-600 mb-1">{t('component.backtest_run_modal.param.test_pct')}</label>
                  <input type="number" className="input w-full" disabled
                    value={100 - wfTrainRatio - wfValidRatio} />
                </div>
              </div>
            </div>
          )}
        </div>
        <div className="flex justify-end gap-2 p-4 border-t flex-wrap flex-shrink-0">
          {scoringWarning && (
            <div className="w-full text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded px-2 py-1">
              ⚠ {scoringWarning}
            </div>
          )}
          {precheckWarnings.length > 0 && (
            <div
              className="w-full text-xs text-amber-800 bg-amber-50 border border-amber-300 rounded px-3 py-2"
              data-testid="precheck-warnings"
              role="alert"
            >
              <p className="font-medium mb-1">
                {t('component.backtest_run_modal.precheck_warnings.title')}
              </p>
              <ul className="list-disc pl-4 space-y-0.5">
                {precheckWarnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </div>
          )}
          {jobId && jobStatus?.status === 'running' && (
            <div className="flex items-center gap-2 text-sm text-blue-600">
              <div className="animate-spin w-4 h-4 border-2 border-blue-600 border-t-transparent rounded-full" />
              <span data-testid="job-stage">
                {t('common.running')}
                {jobStatus.stage && (
                  <> · {stageLabel(jobStatus.stage)}</>
                )}
                {jobStatus.elapsed_s != null && (
                  <> （{t('common.elapsed_seconds', { s: Math.floor(jobStatus.elapsed_s) })}）</>
                )}
              </span>
            </div>
          )}
          {jobId && jobStatus?.status === 'failed' && (
            <div className="text-sm text-red-600">
              {t('component.backtest_run_modal.status.failed_prefix')}{jobStatus.error ?? t('component.backtest_run_modal.status.unknown_error')}
            </div>
          )}
          <button className="btn-secondary" onClick={onClose}>
            {jobId ? t('component.backtest_run_modal.btn.close') : t('common.cancel')}
          </button>
          {!jobId && (
            <button
              className="btn-primary"
              disabled={runMutation.isPending || !datasetVersion || (universeId === 'custom' && customAssetList.length === 0)}
              onClick={() => {
                const body: Record<string, unknown> = {
                  strategy_id: strategyId,
                  dataset_version: datasetVersion,
                  start_date: startDate,
                  end_date: endDate,
                  top_n: Number(topN) || 10,
                  sort_factor: sortFactor,
                  strategy_type: parsed.strategy_type ?? 'StaticTopN',
                  // S0-T4: 自定义池放行为 custom_asset_ids（此前被静默替换为
                  // 'all' 跑全市场）；空列表时按钮禁用，不会走到这里
                  ...(universeId === 'custom'
                    ? { universe_id: 'all', custom_asset_ids: customAssetList }
                    : { universe_id: universeId }),
                  rebalance_frequency: rebalanceFrequency,
                  benchmark_asset_id: benchmarkId || "",
                  ...(scoringRunId ? { scoring_run_id: scoringRunId } : {}),
                }
                if (parsed.strategy_type === 'MarketNeutral') {
                  body.short_n = parsed.short_n ?? 10
                }
                if (parsed.strategy_type === 'SectorRotation') {
                  body.sector_map = parsed.sector_map ?? {}
                  body.top_sectors = parsed.top_sectors ?? 3
                  body.top_n_per_sector = parsed.top_n_per_sector ?? 3
                }
                if (parsed.strategy_type === 'Combo') {
                  body.sub_strategy_configs = parsed.sub_strategy_configs ?? []
                  body.combo_method = parsed.combo_method ?? 'equal_weight'
                }
                if (parsed.strategy_type === 'MLModelStrategy') {
                  if (mlTrainMode === 'existing') {
                    body.model_version = mlModelVersion
                      || (parsed as Record<string, unknown>).model_version
                      || (parsed as Record<string, unknown>).model_id
                      || ''
                  }
                  body.label_name = mlLabelName
                    || (parsed as Record<string, unknown>).label_name
                    || 'ret_5d'
                  body.ml_config = {
                    train_mode: mlTrainMode,
                    ...(mlTrainMode === 'new' ? {
                      model_type: mlModelType,
                      n_splits: mlNfolds,
                      gap_days: mlGapDays,
                    } : {}),
                  }
                }
                if (parsed.strategy_type === 'CustomWeightStrategy') {
                  body.custom_weights = (parsed as Record<string, unknown>).custom_weights ?? {}
                }
                if (parsed.strategy_type === 'BreakoutPullback') {
                  body.breakout_config = (parsed as Record<string, unknown>).breakout_config ?? {}
                }
                if (parsed.strategy_type === 'DSL') {
                  // L2 DSL 策略：dsl_spec 透传给 BacktestRunSpec（后端已支持）
                  body.dsl_spec = (parsed as Record<string, unknown>).dsl_spec ?? {}
                }
                // Forward missing factor handling config
                const mfh = (parsed as Record<string, unknown>).missing_factor_handling
                if (mfh && mfh !== 'fill_0') {
                  body.missing_factor_strategy = mfh
                  if (mfh === 'risk_penalty') {
                    body.penalty_per_missing = (parsed as Record<string, unknown>).penalty_per_missing ?? 0.5
                  }
                }
                if (splitMode === 'oos') {
                  body.train_end_date = trainEndDate
                  body.eval_mode = evalMode
                }
                if (splitMode === 'walkforward') {
                  body.walk_forward = {
                    n_splits: wfSplits,
                    gap_days: wfGapDays,
                    window_type: wfWindowType,
                    purge_window: 0,
                  }
                }
                runMutation.mutate(body as any)
              }}
            >
              {runMutation.isPending ? t('component.backtest_run_modal.btn.running') : t('component.backtest_run_modal.btn.run')}
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
