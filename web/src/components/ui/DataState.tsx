import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

interface DataStateProps {
  isLoading?: boolean
  error?: unknown
  isEmpty?: boolean
  emptyText?: string
  children: ReactNode
  /** Custom loading component (defaults to skeleton) */
  loadingFallback?: ReactNode
  /** Custom error component */
  errorFallback?: (error: unknown) => ReactNode
  /**
   * Stale-data banner (L2-T3b, design §8.2-2): renders a warning-toned
   * banner ABOVE the children — old data stays visible (banner overlays,
   * never clears). Orthogonal to isLoading/error/isEmpty.
   */
  isStale?: boolean
  staleText?: string
}

function DefaultSkeleton() {
  return (
    <div className="animate-pulse space-y-3">
      <div className="h-4 bg-gray-200 rounded w-3/4" />
      <div className="h-4 bg-gray-200 rounded w-1/2" />
      <div className="h-4 bg-gray-200 rounded w-2/3" />
    </div>
  )
}

function DefaultEmpty({ text }: { text: string }) {
  return (
    <div className="text-center py-12 text-gray-400">
      <div className="text-4xl mb-2">📭</div>
      <div className="text-sm">{text}</div>
    </div>
  )
}

function DefaultError({ error }: { error: unknown }) {
  const { t } = useTranslation()
  const message = error instanceof Error ? error.message : String(error)
  return (
    <div className="rounded-lg bg-red-50 border border-red-200 p-4 text-red-700 text-sm">
      <div className="font-medium mb-1">{t('component.ui.data_state.load_failed_title')}</div>
      <div className="text-red-600">{message}</div>
    </div>
  )
}

export function DataState({
  isLoading,
  error,
  isEmpty,
  emptyText,
  children,
  loadingFallback,
  errorFallback,
  isStale = false,
  staleText,
}: DataStateProps) {
  const { t } = useTranslation()
  const resolvedEmptyText = emptyText ?? t('component.ui.data_state.empty_text')
  const resolvedStaleText = staleText ?? t('component.ui.data_state.stale_text')
  if (isLoading) return <>{loadingFallback ?? <DefaultSkeleton />}</>
  if (error) return <>{errorFallback ? errorFallback(error) : <DefaultError error={error} />}</>
  if (isEmpty) return <DefaultEmpty text={resolvedEmptyText} />
  if (isStale) {
    return (
      <div>
        <div
          role="alert"
          className="mb-3 rounded-lg border border-warning bg-warning/10 px-4 py-2 text-sm text-text-primary"
        >
          {resolvedStaleText}
        </div>
        {children}
      </div>
    )
  }
  return <>{children}</>
}
