import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ProjectReportsTab, { SAMPLE_BANNER } from './ProjectReportsTab'
import type { ReportManifest, ReportRows, ReportSummary } from '../../types/reports'

const api = vi.hoisted(() => ({ fetchReports: vi.fn(), fetchReportManifest: vi.fn(), fetchReportRows: vi.fn(), createReport: vi.fn(), downloadReportCsv: vi.fn() }))
vi.mock('../../api/reportsAPI', () => api)

const summary = (id: string, over: Partial<ReportSummary> = {}): ReportSummary => ({
  reportId: id, createdAt: '2026-12-01T10:00:00+00:00', reportType: 'weekly', dataMode: 'connected', schemaVersion: 'report_schema_v1',
  period: { start: '2026-11-23', end: '2026-11-29' }, ...over,
})
const manifestOf = (id: string, over: Partial<ReportManifest> = {}): ReportManifest => ({
  reportId: id, schemaVersion: 'report_schema_v1', generatorVersion: 'g1', reportType: 'weekly', dataMode: 'connected', sampleDataNotice: null,
  period: { start: '2026-11-23', end: '2026-11-29' }, generatedAt: '2026-12-01T10:00:00+00:00', contentHash: `hash-${id}`, sourceSnapshots: [],
  files: [], unavailableFiles: [], reproducible: true, reproducibleReason: null, ...over,
})
const rowsOf = (id: string, over: Partial<ReportRows> = {}): ReportRows => ({
  reportId: id, slice: 'report', columns: ['metric', 'value', 'status'], rowCount: 1, truncated: false, rows: [['clicks', '', 'unavailable']], ...over,
})
const httpError = (status: number, message?: string) =>
  new AxiosError('x', 'ERR', undefined, null, { status, statusText: '', headers: {}, data: message ? { error: { message } } : {}, config: {} as InternalAxiosRequestConfig })
const deferred = <T,>() => {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => { resolve = res })
  return { promise, resolve }
}

describe('ProjectReportsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.fetchReportManifest.mockImplementation(async (_p: string, id: string) => manifestOf(id))
    api.fetchReportRows.mockImplementation(async (_p: string, id: string) => rowsOf(id))
  })

  it('shows loading, then an empty state', async () => {
    api.fetchReports.mockResolvedValue([])
    render(<ProjectReportsTab projectId="p1" />)
    expect(screen.getByText('Загружаю отчёты…')).toBeInTheDocument()
    expect(await screen.findByText('Отчётов пока нет. Создайте первый выше.')).toBeInTheDocument()
  })

  it('shows a list failure with a retry and no retry for forbidden', async () => {
    api.fetchReports.mockRejectedValueOnce(httpError(503)).mockResolvedValueOnce([summary('r1')])
    render(<ProjectReportsTab projectId="p1" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Сервис временно недоступен')
    await userEvent.click(screen.getByRole('button', { name: 'Повторить' }))
    expect(await screen.findByRole('button', { name: /Открыть отчёт/ })).toBeInTheDocument()
  })

  it('does not offer a retry when access is forbidden', async () => {
    api.fetchReports.mockRejectedValue(httpError(403))
    render(<ProjectReportsTab projectId="p1" />)
    await screen.findByRole('alert')
    expect(screen.queryByRole('button', { name: 'Повторить' })).not.toBeInTheDocument()
  })

  it('opens a report: shows confirmed reproducibility, the hash and an empty value as a dash, not zero', async () => {
    api.fetchReports.mockResolvedValue([summary('r1')])
    render(<ProjectReportsTab projectId="p1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть отчёт/ }))
    expect(await screen.findByText(/Воспроизводимость подтверждена/)).toBeInTheDocument()
    expect(screen.getByText('hash-r1')).toBeInTheDocument()
    const row = screen.getByText('clicks').closest('tr') as HTMLElement
    expect(row).toHaveTextContent('—')
    expect(row).not.toHaveTextContent(/\b0\b/)
    expect(screen.queryByText(SAMPLE_BANNER)).not.toBeInTheDocument()
  })

  it.each([
    [false, 'hash_mismatch', 'не воспроизводятся'],
    [null, 'generator_version_differs', 'Воспроизводимость не проверена: отчёт собран другой версией генератора'],
  ])('does not present reproducible=%s as confirmed', async (reproducible, reason, expected) => {
    api.fetchReports.mockResolvedValue([summary('r1')])
    api.fetchReportManifest.mockResolvedValue(manifestOf('r1', { reproducible, reproducibleReason: reason }))
    render(<ProjectReportsTab projectId="p1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть отчёт/ }))
    expect(await screen.findByText(new RegExp(expected))).toBeInTheDocument()
    expect(screen.queryByText(/Воспроизводимость подтверждена/)).not.toBeInTheDocument()
  })

  it('keeps the sample banner on screen while the detail loads and when switching slice', async () => {
    api.fetchReports.mockResolvedValue([summary('s1', { dataMode: 'sample' })])
    const slow = deferred<ReportRows>()
    api.fetchReportManifest.mockResolvedValue(manifestOf('s1', { dataMode: 'sample', sampleDataNotice: 'sample_data_not_measured_values' }))
    api.fetchReportRows.mockImplementationOnce(async (_p: string, id: string) => rowsOf(id)).mockImplementationOnce(() => slow.promise)
    render(<ProjectReportsTab projectId="p1" />)
    expect(await screen.findByText('Пример')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /Открыть отчёт/ }))
    expect(await screen.findByText(SAMPLE_BANNER)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Журнал' }))
    expect(screen.getByText('Загружаю отчёт…')).toBeInTheDocument()
    expect(screen.getByText(SAMPLE_BANNER)).toBeInTheDocument()
    await act(async () => { slow.resolve(rowsOf('s1', { slice: 'journal', rows: [] })) })
    expect(await screen.findByText('В журнале нет записей за период.')).toBeInTheDocument()
    expect(screen.getByText(SAMPLE_BANNER)).toBeInTheDocument()
  })

  it('a late answer for a previously opened report does not replace the current one', async () => {
    api.fetchReports.mockResolvedValue([summary('r1'), summary('r2', { period: { start: '2026-11-16', end: '2026-11-22' } })])
    const late = deferred<ReportManifest>()
    api.fetchReportManifest.mockImplementation((_p: string, id: string) => (id === 'r1' ? late.promise : Promise.resolve(manifestOf(id))))
    render(<ProjectReportsTab projectId="p1" />)
    const buttons = await screen.findAllByRole('button', { name: /Открыть отчёт/ })
    await userEvent.click(buttons[0])
    await userEvent.click(buttons[1])
    await screen.findByText('hash-r2')
    await act(async () => { late.resolve(manifestOf('r1')) })
    expect(screen.queryByText('hash-r1')).not.toBeInTheDocument()
    expect(screen.getByText('hash-r2')).toBeInTheDocument()
  })

  it('creates a report, maps a period error to its own text, then reloads and opens the new one', async () => {
    api.fetchReports.mockResolvedValueOnce([]).mockResolvedValueOnce([summary('new')])
    api.createReport.mockRejectedValueOnce(httpError(422, 'period_not_complete')).mockResolvedValueOnce('new')
    render(<ProjectReportsTab projectId="p1" />)
    await screen.findByText('Отчётов пока нет. Создайте первый выше.')
    await userEvent.click(screen.getByRole('button', { name: 'Создать отчёт' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Период ещё не закончился')
    await userEvent.click(screen.getByRole('button', { name: 'Создать отчёт' }))
    expect(await screen.findByText('hash-new')).toBeInTheDocument()
    expect(api.createReport).toHaveBeenLastCalledWith('p1', { reportType: 'weekly', dataMode: 'connected', periodStart: undefined, periodEnd: undefined })
  })

  it('warns about sample mode in the form before creating', async () => {
    api.fetchReports.mockResolvedValue([])
    render(<ProjectReportsTab projectId="p1" />)
    await screen.findByText('Отчётов пока нет. Создайте первый выше.')
    await userEvent.selectOptions(screen.getByLabelText('Данные'), 'sample')
    expect(screen.getByText(SAMPLE_BANNER)).toBeInTheDocument()
  })

  it('shows a truncation notice and renders untrusted cell text inertly', async () => {
    api.fetchReports.mockResolvedValue([summary('r1')])
    api.fetchReportRows.mockResolvedValue(rowsOf('r1', { truncated: true, rowCount: 9000, rows: [['<img src=x onerror="window.__x=1">', '1', 'ok']] }))
    const { container } = render(<ProjectReportsTab projectId="p1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть отчёт/ }))
    expect(await screen.findByText(/всего 9000/)).toBeInTheDocument()
    expect(container.querySelector('img')).toBeNull()
  })

  it('reports a download failure', async () => {
    api.fetchReports.mockResolvedValue([summary('r1')])
    api.downloadReportCsv.mockRejectedValue(httpError(404, 'report_not_found'))
    render(<ProjectReportsTab projectId="p1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть отчёт/ }))
    await userEvent.click(await screen.findByRole('button', { name: 'Скачать CSV' }))
    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument())
  })

  it('aborts in-flight requests on unmount', async () => {
    let signal: AbortSignal | undefined
    api.fetchReports.mockImplementation((_p: string, s: AbortSignal) => { signal = s; return new Promise(() => {}) })
    const { unmount } = render(<ProjectReportsTab projectId="p1" />)
    expect(signal?.aborted).toBe(false)
    unmount()
    expect(signal?.aborted).toBe(true)
  })
})
