import api from './axiosConfig'
import { WireError, flag, list, optionalRecord, record, requiredInteger, requiredText, text } from './wire'
import type { CreateReportInput, ReportDataMode, ReportManifest, ReportRows, ReportSlice, ReportSummary, ReportType } from '../types/reports'

const reportType = (value: unknown): ReportType | null => (value === 'weekly' || value === 'monthly' ? value : null)

const dataMode = (value: unknown): ReportDataMode => {
  if (value === 'connected' || value === 'sample') return value
  // Режим данных определяет, показывать ли пометку «пример»: неизвестное значение нельзя считать «подключёнными» данными.
  throw new WireError(`data_mode: ${String(value)}`)
}

const period = (value: unknown) => {
  const raw = optionalRecord(value)
  const start = text(raw.start)
  const end = text(raw.end)
  return start && end ? { start, end } : null
}

export const normalizeReportList = (body: unknown): ReportSummary[] => {
  const root = record(body, 'reports')
  return list(root.items, 'items').map((item) => {
    const raw = record(item, 'report')
    return {
      reportId: requiredText(raw.report_id, 'report_id'),
      createdAt: text(raw.created_at),
      reportType: reportType(raw.report_type),
      dataMode: dataMode(raw.data_mode),
      schemaVersion: requiredText(raw.schema_version, 'schema_version'),
      period: period(raw.period),
    }
  })
}

export const normalizeManifest = (body: unknown): ReportManifest => {
  const raw = record(body, 'manifest')
  const verification = record(raw.verification, 'verification')
  return {
    reportId: requiredText(raw.report_id, 'report_id'),
    schemaVersion: requiredText(raw.schema_version, 'schema_version'),
    generatorVersion: requiredText(raw.generator_version, 'generator_version'),
    reportType: reportType(raw.report_type),
    dataMode: dataMode(raw.data_mode),
    sampleDataNotice: text(raw.sample_data_notice),
    period: period(raw.period),
    generatedAt: text(raw.generated_at),
    contentHash: requiredText(raw.content_hash, 'content_hash'),
    sourceSnapshots: list(raw.source_snapshots, 'source_snapshots').map((entry) => {
      const snap = record(entry, 'snapshot')
      return {
        source: requiredText(snap.source, 'source'),
        snapshotId: text(snap.snapshot_id),
        capturedAt: text(snap.captured_at),
        state: requiredText(snap.state, 'state'),
        reason: text(snap.reason),
      }
    }),
    files: list(raw.files, 'files').map((entry) => {
      const file = record(entry, 'file')
      return { name: requiredText(file.name, 'name'), sha256: requiredText(file.sha256, 'sha256'), bytes: requiredInteger(file.bytes, 'bytes'), rows: requiredInteger(file.rows, 'rows') }
    }),
    unavailableFiles: list(raw.unavailable_files, 'unavailable_files').map((entry) => {
      const file = record(entry, 'unavailable_file')
      return { name: requiredText(file.name, 'name'), reason: requiredText(file.reason, 'reason') }
    }),
    // Только явное true означает «воспроизводим»; всё остальное не выдаётся за подтверждение.
    reproducible: verification.reproducible === true ? true : verification.reproducible === false ? false : null,
    reproducibleReason: text(verification.reason),
  }
}

export const normalizeRows = (body: unknown): ReportRows => {
  const raw = record(body, 'rows')
  const slice = raw.slice
  if (slice !== 'report' && slice !== 'journal') throw new WireError(`slice: ${String(slice)}`)
  return {
    reportId: requiredText(raw.report_id, 'report_id'),
    slice,
    columns: list(raw.columns, 'columns').map((column) => requiredText(column, 'column')),
    rowCount: requiredInteger(raw.row_count, 'row_count'),
    truncated: flag(raw.truncated) === true,
    rows: list(raw.rows, 'rows').map((row) => list(row, 'row').map((cell) => (typeof cell === 'string' ? cell : cell == null ? '' : String(cell)))),
  }
}

const base = (projectId: string) => `/projects/${encodeURIComponent(projectId)}/reports`

export const fetchReports = async (projectId: string, signal?: AbortSignal): Promise<ReportSummary[]> =>
  normalizeReportList((await api.get(base(projectId), { params: { limit: 50 }, signal })).data)

export const fetchReportManifest = async (projectId: string, reportId: string, signal?: AbortSignal): Promise<ReportManifest> =>
  normalizeManifest((await api.get(`${base(projectId)}/${encodeURIComponent(reportId)}/manifest`, { signal })).data)

export const fetchReportRows = async (projectId: string, reportId: string, slice: ReportSlice, signal?: AbortSignal): Promise<ReportRows> =>
  normalizeRows((await api.get(`${base(projectId)}/${encodeURIComponent(reportId)}/rows`, { params: { slice }, signal })).data)

export const createReport = async (projectId: string, input: CreateReportInput): Promise<string> => {
  const body: Record<string, unknown> = { reportType: input.reportType, dataMode: input.dataMode }
  if (input.periodStart) body.periodStart = input.periodStart
  if (input.periodEnd) body.periodEnd = input.periodEnd
  const data = record((await api.post(base(projectId), body)).data, 'created')
  return requiredText(data.report_id, 'report_id')
}

export const downloadReportCsv = async (projectId: string, reportId: string, slice: ReportSlice): Promise<{ blob: Blob; filename: string }> => {
  const response = await api.get(`${base(projectId)}/${encodeURIComponent(reportId)}/csv`, { params: { slice }, responseType: 'blob' })
  const disposition = String(response.headers?.['content-disposition'] ?? '')
  const match = /filename="?([^";]+)"?/.exec(disposition)
  return { blob: response.data as Blob, filename: match?.[1] ?? `${reportId}-${slice}.csv` }
}
