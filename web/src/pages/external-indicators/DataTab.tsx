/**
 * Data overview tab (S2-T2): manage what actually lives in
 * silver_external_indicators — complements the catalog tab (directory rows)
 * with the data plane: per-key aggregation (rows / coverage / latest value),
 * manual refresh (custom_http & builtin), data preview (PIT columns), data-row
 * deletion (catalog preserved), and refresh-run history.
 */

import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  datasetsApi,
  type ExtIndDataOverview,
  type ExtIndRun,
} from '@/lib/api'
import { queryKeys } from '@/lib/queryKeys'
import { DataState } from '@/components/ui/DataState'
import { Modal, statusBadgeClass } from './shared'

/** Preview dialog: tail rows (trade_date desc) with PIT columns —
 *  available_date vs trade_date makes the disclosure lag visible at a glance. */
function PreviewDialog({ item, onClose }: { item: ExtIndDataOverview; onClose: () => void }) {
  const { t } = useTranslation()
  const { data, isLoading, error } = useQuery({
    queryKey: queryKeys.datasets.extIndDataPreview(item.indicator_key),
    queryFn: () => datasetsApi.getExtIndDataPreview(item.indicator_key, 30),
  })

  return (
    <Modal
      title={t('page.datasets.extInd.data.preview_title', { key: item.indicator_key })}
      onClose={onClose}
    >
      <div className="space-y-2">
        <p className="text-xs text-gray-500">
          {t('page.datasets.extInd.data.preview_hint')}
        </p>
        {isLoading && <p className="text-xs text-gray-400">{t('common.loading')}</p>}
        {error && <p className="text-xs text-red-600">{(error as Error).message}</p>}
        {data && (
          <div className="overflow-x-auto max-h-72 border rounded-lg">
            <table className="w-full text-xs">
              <thead className="bg-gray-50">
                <tr>
                  <th className="table-th text-left">asset_id</th>
                  <th className="table-th text-left">trade_date</th>
                  <th className="table-th text-left">value</th>
                  <th className="table-th text-left">available_date</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((r, i) => (
                  <tr key={i} className="table-row">
                    <td className="table-td font-mono">{r.asset_id}</td>
                    <td className="table-td">{r.trade_date}</td>
                    <td className="table-td">{r.value ?? '—'}</td>
                    <td className="table-td text-gray-500">{r.available_date ?? '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Modal>
  )
}

/** Delete dialog: removes DATA rows only — the catalog row (config) stays.
 *  per_stock keys leave the factor plane immediately (S2-T2 cache wiring). */
function DeleteDialog({ item, onClose }: { item: ExtIndDataOverview; onClose: () => void }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: () => datasetsApi.deleteExtIndData(item.indicator_key),
    onSuccess: res => {
      toast.success(
        t('page.datasets.extInd.data.toast.deleted', {
          key: item.indicator_key,
          count: res.rows_deleted,
        }),
      )
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndData })
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndCatalog })
      onClose()
    },
    onError: (e: Error) =>
      toast.error(`${t('page.datasets.extInd.data.toast.delete_failed')}: ${e.message}`),
  })

  return (
    <Modal
      title={t('page.datasets.extInd.data.delete_title', { key: item.indicator_key })}
      onClose={onClose}
    >
      <div className="space-y-3">
        <p className="text-sm text-gray-600">{t('page.datasets.extInd.data.delete_message')}</p>
        <p className="text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-2">
          {t('page.datasets.extInd.data.delete_hint')}
        </p>
        <div className="flex gap-3 justify-end pt-2">
          <button className="btn-secondary text-sm" onClick={onClose}>
            {t('page.datasets.extInd.edit.cancel')}
          </button>
          <button
            className="btn-danger text-sm"
            disabled={mutation.isPending}
            onClick={() => mutation.mutate()}
          >
            {mutation.isPending ? t('common.loading') : t('page.datasets.extInd.data.delete_confirm')}
          </button>
        </div>
      </div>
    </Modal>
  )
}

/** Refresh-run history for one key (rendered inside a wide modal). */
function RunsDialog({ item, onClose }: { item: ExtIndDataOverview; onClose: () => void }) {
  const { t } = useTranslation()
  const { data, isLoading, error } = useQuery({
    queryKey: queryKeys.datasets.extIndRuns(item.indicator_key, 50),
    queryFn: () => datasetsApi.listExtIndRuns(item.indicator_key, 50),
  })

  const fmt = (s: string | null) => (s ? s.slice(0, 16).replace('T', ' ') : '—')
  const rows: ExtIndRun[] = data?.items ?? []

  return (
    <Modal
      title={t('page.datasets.extInd.data.runs_title', { key: item.indicator_key })}
      onClose={onClose}
    >
      <div className="space-y-2">
        {isLoading && <p className="text-xs text-gray-400">{t('common.loading')}</p>}
        {error && <p className="text-xs text-red-600">{(error as Error).message}</p>}
        {!isLoading && !rows.length && (
          <p className="text-xs text-gray-400">{t('page.datasets.extInd.data.runs_empty')}</p>
        )}
        {rows.length > 0 && (
          <div className="overflow-x-auto max-h-72 border rounded-lg">
            <table className="w-full text-xs">
              <thead className="bg-gray-50">
                <tr>
                  <th className="table-th text-left">{t('page.datasets.extInd.data.runs.started')}</th>
                  <th className="table-th text-left">{t('page.datasets.extInd.column.status')}</th>
                  <th className="table-th text-left">{t('page.datasets.extInd.data.runs.fetched')}</th>
                  <th className="table-th text-left">{t('page.datasets.extInd.data.runs.upserted')}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map(r => (
                  <tr key={r.run_id} className="table-row">
                    <td className="table-td">{fmt(r.started_at)}</td>
                    <td className="table-td">
                      <span className={`px-2 py-0.5 rounded-full ${statusBadgeClass(r.interrupted ? 'error' : r.status)}`}>
                        {r.interrupted ? 'interrupted' : r.status}
                      </span>
                    </td>
                    <td className="table-td">{r.rows_fetched ?? '—'}</td>
                    <td className="table-td">{r.rows_upserted ?? '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Modal>
  )
}

export function DataTab() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [previewing, setPreviewing] = useState<ExtIndDataOverview | null>(null)
  const [deleting, setDeleting] = useState<ExtIndDataOverview | null>(null)
  const [showingRuns, setShowingRuns] = useState<ExtIndDataOverview | null>(null)

  const { data, isLoading, error, refetch, isRefetching } = useQuery({
    queryKey: queryKeys.datasets.extIndData,
    queryFn: () => datasetsApi.listExtIndData(),
  })

  const refreshMutation = useMutation({
    mutationFn: (key: string) => datasetsApi.refreshExtIndicators({ keys: [key] }),
    onSuccess: summary => {
      const ok = summary.ok ?? 0
      const failed = summary.error ?? 0
      if (failed > 0) {
        toast.warning(t('page.datasets.extInd.data.toast.refresh_partial', { ok, failed }))
      } else {
        toast.success(t('page.datasets.extInd.data.toast.refreshed', { ok }))
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndData })
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets.extIndCatalog })
    },
    onError: (e: Error) =>
      toast.error(`${t('page.datasets.extInd.data.toast.refresh_failed')}: ${e.message}`),
  })

  const items = data?.items ?? []

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <span className="text-xs text-gray-500">
          {t('page.datasets.extInd.data.total', { count: items.length })}
        </span>
        <button className="btn-secondary text-xs" onClick={() => refetch()} disabled={isRefetching}>
          {isRefetching ? t('common.loading') : t('page.datasets.extInd.data.refetch')}
        </button>
      </div>
      <DataState
        isLoading={isLoading}
        error={error}
        isEmpty={!items.length}
        emptyText={t('page.datasets.extInd.data.empty')}
      >
        <div className="card p-0 overflow-hidden overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="bg-gray-50">
              <tr>
                <th className="table-th text-left">{t('page.datasets.extInd.column.key')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.column.type')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.data.level')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.data.assets')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.data.rows')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.data.coverage')}</th>
                <th className="table-th text-left">{t('page.datasets.extInd.data.latest')}</th>
                <th className="table-th text-right">{t('page.datasets.extInd.column.actions')}</th>
              </tr>
            </thead>
            <tbody>
              {items.map(item => (
                <tr key={item.indicator_key} className="table-row">
                  <td className="table-td font-medium">
                    {item.indicator_key}
                    {item.display_name && (
                      <span className="block text-[10px] text-gray-400">{item.display_name}</span>
                    )}
                  </td>
                  <td className="table-td text-gray-500">{item.source_type ?? '—'}</td>
                  <td className="table-td">
                    <span
                      className={`px-2 py-0.5 rounded-full font-medium ${
                        item.level === 'per_stock'
                          ? 'bg-blue-100 text-blue-700'
                          : 'bg-gray-100 text-gray-600'
                      }`}
                      title={t(
                        item.level === 'per_stock'
                          ? 'page.datasets.extInd.data.level_per_stock_hint'
                          : 'page.datasets.extInd.data.level_market_hint',
                      )}
                    >
                      {t(`page.datasets.extInd.data.level_${item.level}`)}
                    </span>
                  </td>
                  <td className="table-td">{item.per_stock_assets || '—'}</td>
                  <td className="table-td">{item.row_count.toLocaleString()}</td>
                  <td className="table-td text-gray-500">
                    {item.first_date ? `${item.first_date} ~ ${item.last_date}` : '—'}
                  </td>
                  <td className="table-td">
                    {item.latest_value != null ? (
                      <span>
                        {item.latest_value.toLocaleString()}
                        <span className="block text-[10px] text-gray-400">
                          {item.latest_trade_date}
                        </span>
                      </span>
                    ) : (
                      '—'
                    )}
                  </td>
                  <td className="table-td text-right space-x-2 whitespace-nowrap">
                    {(item.source_type === 'custom_http' || item.source_type === 'builtin') && (
                      <>
                        <button
                          className="text-brand-600 hover:underline"
                          disabled={refreshMutation.isPending}
                          onClick={() => refreshMutation.mutate(item.indicator_key)}
                        >
                          {t('page.datasets.extInd.data.refresh')}
                        </button>
                        <button
                          className="text-gray-500 hover:underline"
                          onClick={() => setShowingRuns(item)}
                        >
                          {t('page.datasets.extInd.data.runs')}
                        </button>
                      </>
                    )}
                    <button
                      className="text-gray-500 hover:underline"
                      onClick={() => setPreviewing(item)}
                    >
                      {t('page.datasets.extInd.data.preview')}
                    </button>
                    <button
                      className="text-red-600 hover:underline"
                      onClick={() => setDeleting(item)}
                    >
                      {t('page.datasets.extInd.action.delete')}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </DataState>
      {previewing && <PreviewDialog item={previewing} onClose={() => setPreviewing(null)} />}
      {deleting && <DeleteDialog item={deleting} onClose={() => setDeleting(null)} />}
      {showingRuns && <RunsDialog item={showingRuns} onClose={() => setShowingRuns(null)} />}
    </div>
  )
}
