import { useCallback, useEffect, useRef, useState } from 'react'
import { fetchProjectIntegrations } from '../../api/integrationsAPI'
import type { ProjectIntegrationStatus } from '../../types/integrations'
import { describeFailure, isAbort, type LoadFailure } from '../../utils/loadFailure'
import { SOURCE_NAMES, SOURCE_PLATFORMS, describeSourceState } from '../../utils/sourceHealth'
import Card from '../ui/Card'

const TONE_CLASS = { ok: 'bg-emerald-100 text-emerald-800', wait: 'bg-gray-100 text-gray-700', bad: 'bg-red-100 text-red-800' } as const

const formatChecked = (value?: string | null) => {
  if (!value) return 'проверка ещё не выполнялась'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : `проверено ${date.toLocaleString('ru-RU')}`
}

interface SourceRow { platform: string; state: string; reason: string | null; providerCode: string | null; checkedAt: string | null }

const toRows = (items: ProjectIntegrationStatus[]): SourceRow[] =>
  SOURCE_PLATFORMS.map((platform) => {
    const item = items.find((entry) => entry.platform === platform)
    if (!item) return { platform, state: 'not_configured', reason: null, providerCode: null, checkedAt: null }
    return {
      platform,
      state: item.health?.state ?? item.status,
      reason: item.health?.reason ?? null,
      providerCode: item.health?.providerCode ?? null,
      checkedAt: item.health?.checkedAt ?? null,
    }
  })

// Состояние источников проекта (ТЗ §14.4). Не показывает ключи и токены: только состояние, причину и код провайдера.
const SourceHealthPanel = ({ projectId }: { projectId: string }) => {
  const [rows, setRows] = useState<SourceRow[] | null>(null)
  const [failure, setFailure] = useState<LoadFailure | null>(null)
  const [loading, setLoading] = useState(true)
  const controller = useRef<AbortController | null>(null)

  const load = useCallback(() => {
    controller.current?.abort()
    const own = new AbortController()
    controller.current = own
    setLoading(true)
    setFailure(null)
    setRows(null)
    fetchProjectIntegrations(projectId, own.signal)
      .then((response) => {
        if (own.signal.aborted) return
        setRows(toRows(response.items))
        setLoading(false)
      })
      .catch((error: unknown) => {
        if (own.signal.aborted || isAbort(error)) return
        setFailure(describeFailure(error, 'состояние источников'))
        setLoading(false)
      })
  }, [projectId])

  useEffect(() => {
    load()
    return () => controller.current?.abort()
  }, [load])

  const attention = rows?.filter((row) => describeSourceState(row.state).tone === 'bad').length ?? 0

  return (
    <Card className="p-6">
      <h2 className="text-xl font-semibold text-gray-900">Состояние источников</h2>
      <p className="mt-1 text-sm text-gray-600">Сохранённый ключ не означает доступ: статус берётся из последней проверки источника.</p>

      {loading && <p role="status" className="mt-4 text-sm text-gray-600">Загружаю состояние источников…</p>}

      {failure && (
        <div role="alert" className="mt-4 rounded-md border border-red-200 bg-red-50 p-4 text-sm text-red-800">
          <p>{failure.text}</p>
          {failure.kind !== 'not_found' && failure.kind !== 'forbidden' && (
            <button type="button" onClick={load} className="mt-2 rounded border border-red-300 bg-white px-3 py-1 font-medium text-red-800 hover:bg-red-100">
              Повторить
            </button>
          )}
        </div>
      )}

      {rows && (
        <>
          {attention > 0 && (
            <p role="status" className="mt-4 rounded-md border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
              Источников, требующих внимания: {attention}. Отчёты по ним будут неполными, пропуски в них не заменяются нулями.
            </p>
          )}
          <ul className="mt-4 divide-y divide-gray-100" aria-label="Источники данных">
            {rows.map((row) => {
              const info = describeSourceState(row.state)
              return (
                <li key={row.platform} className="flex flex-wrap items-center justify-between gap-2 py-3">
                  <div>
                    <p className="font-medium text-gray-900">{SOURCE_NAMES[row.platform] ?? row.platform}</p>
                    <p className="text-xs text-gray-500">
                      {formatChecked(row.checkedAt)}
                      {row.providerCode ? ` · код провайдера: ${row.providerCode}` : ''}
                    </p>
                    {row.reason && <p className="mt-1 text-sm text-gray-700">Причина: {row.reason}</p>}
                  </div>
                  <span className={`rounded-full px-3 py-1 text-xs font-semibold ${TONE_CLASS[info.tone]}`}>{info.label}</span>
                </li>
              )
            })}
          </ul>
        </>
      )}
    </Card>
  )
}

export default SourceHealthPanel
