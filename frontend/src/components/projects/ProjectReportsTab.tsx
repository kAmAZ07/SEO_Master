import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { createReport, downloadReportCsv, fetchReportManifest, fetchReportRows, fetchReports } from '../../api/reportsAPI'
import type { ReportDataMode, ReportManifest, ReportRows, ReportSlice, ReportSummary, ReportType } from '../../types/reports'
import { describeFailure, isAbort, type LoadFailure } from '../../utils/loadFailure'
import Card from '../ui/Card'

export const SAMPLE_BANNER = 'ПРИМЕР ДАННЫХ: значения не измерены и не относятся к реальному сайту.'

const LIST_CODES = { report_not_found: 'Отчёт не найден или недоступен.', report_schema_unsupported: 'Отчёт создан в старом формате и не может быть показан.' }
const CREATE_CODES = {
  period_not_aligned_weekly: 'Недельный период должен начинаться в понедельник и заканчиваться в воскресенье.',
  period_not_aligned_monthly: 'Месячный период должен охватывать календарный месяц целиком.',
  period_not_complete: 'Период ещё не закончился. Выберите завершённый период.',
  period_requires_both_dates: 'Укажите обе даты периода или не указывайте ни одной.',
  period_start_must_not_be_after_period_end: 'Начало периода позже его конца.',
}
const REPRODUCIBLE_REASONS: Record<string, string> = { generator_version_differs: 'отчёт собран другой версией генератора', hash_mismatch: 'хеши файлов не совпали' }
const SOURCE_STATES: Record<string, string> = {
  provided: 'данные переданы', snapshot_missing: 'снимок источника отсутствует', not_provided: 'не передано',
}
const TYPE_LABEL: Record<ReportType, string> = { weekly: 'Недельный', monthly: 'Месячный' }

const formatDate = (value: string | null) => {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('ru-RU')
}

const title = (report: ReportSummary) =>
  `${report.reportType ? TYPE_LABEL[report.reportType] : 'Отчёт'}${report.period ? `, ${report.period.start} — ${report.period.end}` : ''}`

// Пустая ячейка значения — это «нет данных» с причиной в соседних колонках, а не ноль.
const cell = (value: string) => (value === '' ? '—' : value)

type Detail = { manifest: ReportManifest; rows: ReportRows }

const ProjectReportsTab = ({ projectId }: { projectId: string }) => {
  const [reports, setReports] = useState<ReportSummary[] | null>(null)
  const [listFailure, setListFailure] = useState<LoadFailure | null>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const [slice, setSlice] = useState<ReportSlice>('report')
  const [detail, setDetail] = useState<Detail | null>(null)
  const [detailFailure, setDetailFailure] = useState<LoadFailure | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [reportType, setReportType] = useState<ReportType>('weekly')
  const [periodStart, setPeriodStart] = useState('')
  const [periodEnd, setPeriodEnd] = useState('')
  const [dataMode, setDataMode] = useState<ReportDataMode>('connected')
  const [creating, setCreating] = useState(false)
  const [createFailure, setCreateFailure] = useState<LoadFailure | null>(null)
  const [downloadFailure, setDownloadFailure] = useState<string | null>(null)
  const listController = useRef<AbortController | null>(null)
  const detailController = useRef<AbortController | null>(null)
  const headingRef = useRef<HTMLHeadingElement | null>(null)

  const loadList = useCallback((focusId?: string) => {
    listController.current?.abort()
    const own = new AbortController()
    listController.current = own
    setListFailure(null)
    fetchReports(projectId, own.signal)
      .then((items) => {
        if (own.signal.aborted) return
        setReports(items)
        if (focusId) setSelected(focusId)
      })
      .catch((error: unknown) => {
        if (own.signal.aborted || isAbort(error)) return
        setListFailure(describeFailure(error, 'список отчётов', LIST_CODES))
      })
  }, [projectId])

  useEffect(() => {
    setReports(null)
    setSelected(null)
    setDetail(null)
    loadList()
    return () => {
      listController.current?.abort()
      detailController.current?.abort()
    }
  }, [loadList])

  const loadDetail = useCallback((reportId: string, which: ReportSlice) => {
    detailController.current?.abort()
    const own = new AbortController()
    detailController.current = own
    setDetailLoading(true)
    setDetailFailure(null)
    setDetail(null)
    Promise.all([fetchReportManifest(projectId, reportId, own.signal), fetchReportRows(projectId, reportId, which, own.signal)])
      .then(([manifest, rows]) => {
        if (own.signal.aborted) return
        setDetail({ manifest, rows })
        setDetailLoading(false)
      })
      .catch((error: unknown) => {
        if (own.signal.aborted || isAbort(error)) return
        setDetailFailure(describeFailure(error, 'отчёт', LIST_CODES))
        setDetailLoading(false)
      })
  }, [projectId])

  useEffect(() => {
    if (selected) loadDetail(selected, slice)
  }, [selected, slice, loadDetail])

  useEffect(() => {
    if (detail) headingRef.current?.focus()
  }, [detail?.manifest.reportId]) // eslint-disable-line react-hooks/exhaustive-deps

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (creating) return
    setCreating(true)
    setCreateFailure(null)
    try {
      const reportId = await createReport(projectId, {
        reportType, dataMode,
        periodStart: periodStart || undefined,
        periodEnd: periodEnd || undefined,
      })
      loadList(reportId)
    } catch (error) {
      if (!isAbort(error)) setCreateFailure(describeFailure(error, 'отчёт', CREATE_CODES))
    } finally {
      setCreating(false)
    }
  }

  const download = async (reportId: string, which: ReportSlice) => {
    setDownloadFailure(null)
    try {
      const { blob, filename } = await downloadReportCsv(projectId, reportId, which)
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = filename
      anchor.click()
      URL.revokeObjectURL(url)
    } catch (error) {
      setDownloadFailure(describeFailure(error, 'CSV-файл', LIST_CODES).text)
    }
  }

  // Пометка «пример» не зависит от загрузки деталей: известна уже из списка и остаётся на экране при любой смене среза.
  const sample = detail?.manifest.dataMode === 'sample' || reports?.find((r) => r.reportId === selected)?.dataMode === 'sample'

  return (
    <div className="space-y-6">
      <Card className="p-6">
        <h2 className="text-xl font-semibold text-gray-900">Новый отчёт</h2>
        <form onSubmit={submit} className="mt-4 grid gap-4 md:grid-cols-4" aria-label="Создание отчёта">
          <label className="text-sm text-gray-700">
            Тип отчёта
            <select value={reportType} onChange={(e) => setReportType(e.target.value as ReportType)} className="mt-1 block w-full rounded border border-gray-300 px-2 py-2">
              <option value="weekly">Недельный</option>
              <option value="monthly">Месячный</option>
            </select>
          </label>
          <label className="text-sm text-gray-700">
            Начало периода
            <input type="date" value={periodStart} onChange={(e) => setPeriodStart(e.target.value)} className="mt-1 block w-full rounded border border-gray-300 px-2 py-2" />
          </label>
          <label className="text-sm text-gray-700">
            Конец периода
            <input type="date" value={periodEnd} onChange={(e) => setPeriodEnd(e.target.value)} className="mt-1 block w-full rounded border border-gray-300 px-2 py-2" />
          </label>
          <label className="text-sm text-gray-700">
            Данные
            <select value={dataMode} onChange={(e) => setDataMode(e.target.value as ReportDataMode)} className="mt-1 block w-full rounded border border-gray-300 px-2 py-2">
              <option value="connected">Из подключённых источников</option>
              <option value="sample">Пример (не реальные данные)</option>
            </select>
          </label>
          <p className="text-xs text-gray-500 md:col-span-4">Без дат берётся последняя завершённая неделя или месяц. Недостающие данные остаются пустыми, нулями они не заполняются.</p>
          {dataMode === 'sample' && <p role="note" className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 md:col-span-4">{SAMPLE_BANNER}</p>}
          <div className="md:col-span-4">
            <button type="submit" disabled={creating} className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-60">
              {creating ? 'Создаю…' : 'Создать отчёт'}
            </button>
          </div>
        </form>
        {createFailure && <p role="alert" className="mt-4 rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-800">{createFailure.text}</p>}
      </Card>

      <Card className="p-6">
        <h2 className="text-xl font-semibold text-gray-900">Отчёты проекта</h2>
        {!reports && !listFailure && <p role="status" className="mt-4 text-sm text-gray-600">Загружаю отчёты…</p>}
        {listFailure && (
          <div role="alert" className="mt-4 rounded-md border border-red-200 bg-red-50 p-4 text-sm text-red-800">
            <p>{listFailure.text}</p>
            {listFailure.kind !== 'not_found' && listFailure.kind !== 'forbidden' && (
              <button type="button" onClick={() => loadList()} className="mt-2 rounded border border-red-300 bg-white px-3 py-1 font-medium">Повторить</button>
            )}
          </div>
        )}
        {reports && reports.length === 0 && <p className="mt-4 text-sm text-gray-600">Отчётов пока нет. Создайте первый выше.</p>}
        {reports && reports.length > 0 && (
          <ul className="mt-4 divide-y divide-gray-100" aria-label="Список отчётов">
            {reports.map((report) => (
              <li key={report.reportId} className="flex flex-wrap items-center justify-between gap-2 py-3">
                <div>
                  <p className="font-medium text-gray-900">{title(report)}</p>
                  <p className="text-xs text-gray-500">создан {formatDate(report.createdAt)}</p>
                </div>
                <div className="flex items-center gap-2">
                  {report.dataMode === 'sample' && <span className="rounded-full bg-amber-100 px-3 py-1 text-xs font-semibold text-amber-900">Пример</span>}
                  <button
                    type="button"
                    aria-pressed={selected === report.reportId}
                    aria-label={`Открыть отчёт: ${title(report)}`}
                    onClick={() => { setSlice('report'); setSelected(report.reportId) }}
                    className="rounded border border-gray-300 px-3 py-1 text-sm font-medium hover:bg-gray-50"
                  >
                    Открыть
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      {selected && (
        <Card className="p-6" aria-live="polite">
          {sample && <p role="note" className="mb-4 rounded-md border border-amber-300 bg-amber-50 p-3 text-sm font-semibold text-amber-900">{SAMPLE_BANNER}</p>}
          {detailLoading && <p role="status" className="text-sm text-gray-600">Загружаю отчёт…</p>}
          {detailFailure && (
            <div role="alert" className="rounded-md border border-red-200 bg-red-50 p-4 text-sm text-red-800">
              <p>{detailFailure.text}</p>
              {detailFailure.kind !== 'not_found' && detailFailure.kind !== 'conflict' && (
                <button type="button" onClick={() => loadDetail(selected, slice)} className="mt-2 rounded border border-red-300 bg-white px-3 py-1 font-medium">Повторить</button>
              )}
            </div>
          )}
          {detail && (
            <div className="space-y-4">
              <h3 ref={headingRef} tabIndex={-1} className="text-lg font-semibold text-gray-900">
                {detail.manifest.reportType ? TYPE_LABEL[detail.manifest.reportType] : 'Отчёт'}
                {detail.manifest.period ? `, ${detail.manifest.period.start} — ${detail.manifest.period.end}` : ''}
              </h3>

              <div>
                {detail.manifest.reproducible === true && <p className="text-sm text-emerald-800">Воспроизводимость подтверждена: файлы пересобраны, хеши совпали.</p>}
                {detail.manifest.reproducible === false && <p role="alert" className="text-sm font-semibold text-red-800">Файлы отчёта не воспроизводятся: хеши не совпали.</p>}
                {detail.manifest.reproducible === null && (
                  <p className="text-sm text-amber-900">Воспроизводимость не проверена{detail.manifest.reproducibleReason ? `: ${REPRODUCIBLE_REASONS[detail.manifest.reproducibleReason] ?? detail.manifest.reproducibleReason}` : ''}.</p>
                )}
                <p className="mt-1 break-all text-xs text-gray-500">Хеш содержимого: <span className="font-mono">{detail.manifest.contentHash}</span></p>
                <p className="text-xs text-gray-500">Сформирован {formatDate(detail.manifest.generatedAt)} · схема {detail.manifest.schemaVersion}</p>
              </div>

              {detail.manifest.sourceSnapshots.length > 0 && (
                <ul className="text-sm text-gray-700" aria-label="Источники отчёта">
                  {detail.manifest.sourceSnapshots.map((snap) => (
                    <li key={snap.source}>{snap.source}: {SOURCE_STATES[snap.state] ?? snap.state}{snap.reason ? ` (${snap.reason})` : ''}{snap.capturedAt ? `, снимок ${formatDate(snap.capturedAt)}` : ''}</li>
                  ))}
                </ul>
              )}
              {detail.manifest.unavailableFiles.map((file) => (
                <p key={file.name} className="text-sm text-gray-600">Файл {file.name} недоступен: {file.reason}.</p>
              ))}

              <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Срез отчёта">
                {(['report', 'journal'] as ReportSlice[]).map((which) => (
                  <button key={which} type="button" aria-pressed={slice === which} onClick={() => setSlice(which)}
                    className={`rounded border px-3 py-1 text-sm ${slice === which ? 'border-blue-500 bg-blue-50 text-blue-900' : 'border-gray-300'}`}>
                    {which === 'report' ? 'Метрики' : 'Журнал'}
                  </button>
                ))}
                <button type="button" onClick={() => void download(detail.manifest.reportId, slice)} className="ml-auto rounded border border-gray-300 px-3 py-1 text-sm font-medium hover:bg-gray-50">
                  Скачать CSV
                </button>
              </div>
              {downloadFailure && <p role="alert" className="text-sm text-red-800">{downloadFailure}</p>}

              {detail.rows.rows.length === 0 ? (
                <p className="text-sm text-gray-600">{slice === 'journal' ? 'В журнале нет записей за период.' : 'В отчёте нет строк.'}</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="min-w-full text-left text-xs">
                    <caption className="sr-only">{slice === 'report' ? 'Метрики отчёта' : 'Журнал изменений'}</caption>
                    <thead><tr>{detail.rows.columns.map((column) => <th key={column} scope="col" className="whitespace-nowrap px-2 py-1 font-semibold text-gray-700">{column}</th>)}</tr></thead>
                    <tbody>
                      {detail.rows.rows.map((row, index) => (
                        <tr key={index} className="border-t border-gray-100">
                          {row.map((value, i) => <td key={i} className="max-w-xs break-words px-2 py-1 text-gray-800">{cell(value)}</td>)}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {detail.rows.truncated && <p className="text-sm text-amber-900">Показаны не все строки: всего {detail.rows.rowCount}. Полный набор есть в CSV.</p>}
            </div>
          )}
        </Card>
      )}
    </div>
  )
}

export default ProjectReportsTab
