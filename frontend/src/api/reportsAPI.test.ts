import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('./axiosConfig', () => ({ default: apiMock }))

import { createReport, downloadReportCsv, fetchReportRows, fetchReports, normalizeManifest, normalizeReportList, normalizeRows } from './reportsAPI'
import { WireError } from './wire'

const item = (over: Record<string, unknown> = {}) => ({
  report_id: 'r1', created_at: '2026-12-01T10:00:00+00:00', report_type: 'weekly', data_mode: 'connected', schema_version: 'report_schema_v1',
  period: { start: '2026-11-23', end: '2026-11-29' }, ...over,
})
const manifest = (over: Record<string, unknown> = {}) => ({
  report_id: 'r1', schema_version: 'report_schema_v1', generator_version: 'g1', report_type: 'weekly', data_mode: 'sample',
  sample_data_notice: 'sample_data_not_measured_values', period: { start: '2026-11-23', end: '2026-11-29' }, generated_at: '2026-12-01T10:00:00+00:00',
  content_hash: 'abc', source_snapshots: [{ source: 'gsc', snapshot_id: null, captured_at: null, state: 'not_provided', reason: null }],
  files: [{ name: 'report.csv', sha256: 'x', bytes: 10, rows: 2 }], unavailable_files: [{ name: 'journal.csv', reason: 'journal_not_provided' }],
  verification: { reproducible: true, reason: null }, ...over,
})

describe('reportsAPI', () => {
  beforeEach(() => vi.clearAllMocks())

  it('maps the list and keeps the data mode', () => {
    const [first] = normalizeReportList({ items: [item({ data_mode: 'sample' })] })
    expect(first).toMatchObject({ reportId: 'r1', dataMode: 'sample', reportType: 'weekly', period: { start: '2026-11-23', end: '2026-11-29' } })
  })

  it.each([
    ['unknown data mode', { items: [item({ data_mode: 'live' })] }],
    ['missing data mode', { items: [item({ data_mode: undefined })] }],
    ['no items list', { items: null }],
    ['row without id', { items: [item({ report_id: '' })] }],
    ['not an object', 'x'],
  ])('rejects malformed list: %s', (_n, body) => {
    expect(() => normalizeReportList(body)).toThrow(WireError)
  })

  it('maps a manifest and counts only an explicit true as reproducible', () => {
    expect(normalizeManifest(manifest())).toMatchObject({ dataMode: 'sample', reproducible: true, contentHash: 'abc', sampleDataNotice: 'sample_data_not_measured_values' })
    for (const value of [false, null, 'true', 1, undefined]) {
      const result = normalizeManifest(manifest({ verification: { reproducible: value, reason: 'hash_mismatch' } }))
      expect(result.reproducible).not.toBe(true)
    }
    expect(normalizeManifest(manifest({ verification: { reproducible: false, reason: 'hash_mismatch' } })).reproducible).toBe(false)
    expect(normalizeManifest(manifest({ verification: { reproducible: null, reason: 'generator_version_differs' } })).reproducible).toBeNull()
  })

  it('rejects a manifest without hash or verification', () => {
    expect(() => normalizeManifest(manifest({ content_hash: '' }))).toThrow(WireError)
    expect(() => normalizeManifest(manifest({ verification: undefined }))).toThrow(WireError)
    expect(() => normalizeManifest(manifest({ files: [{ name: 'a', sha256: 'x', bytes: 1.5, rows: 1 }] }))).toThrow(WireError)
  })

  it('keeps empty cells empty instead of turning them into zero', () => {
    const rows = normalizeRows({ report_id: 'r1', slice: 'report', columns: ['metric', 'value'], row_count: 1, truncated: false, rows: [['clicks', '']] })
    expect(rows.rows[0]).toEqual(['clicks', ''])
    expect(() => normalizeRows({ report_id: 'r1', slice: 'other', columns: [], row_count: 0, rows: [] })).toThrow(WireError)
  })

  it('builds requests with an encoded project id and slice', async () => {
    apiMock.get.mockResolvedValue({ data: { items: [] } })
    await fetchReports('p/1')
    expect(apiMock.get).toHaveBeenCalledWith('/projects/p%2F1/reports', { params: { limit: 50 }, signal: undefined })
    apiMock.get.mockResolvedValue({ data: { report_id: 'r', slice: 'journal', columns: [], row_count: 0, truncated: false, rows: [] } })
    await fetchReportRows('p', 'r 1', 'journal')
    expect(apiMock.get).toHaveBeenLastCalledWith('/projects/p/reports/r%201/rows', { params: { slice: 'journal' }, signal: undefined })
  })

  it('sends only the filled period dates when creating', async () => {
    apiMock.post.mockResolvedValue({ data: { report_id: 'new' } })
    await expect(createReport('p', { reportType: 'weekly', dataMode: 'sample' })).resolves.toBe('new')
    expect(apiMock.post).toHaveBeenCalledWith('/projects/p/reports', { reportType: 'weekly', dataMode: 'sample' })
    await createReport('p', { reportType: 'monthly', dataMode: 'connected', periodStart: '2026-10-01', periodEnd: '2026-10-31' })
    expect(apiMock.post).toHaveBeenLastCalledWith('/projects/p/reports', { reportType: 'monthly', dataMode: 'connected', periodStart: '2026-10-01', periodEnd: '2026-10-31' })
  })

  it('takes the file name from the header and has a safe fallback', async () => {
    apiMock.get.mockResolvedValueOnce({ data: new Blob(['a']), headers: { 'content-disposition': 'attachment; filename="r1-report-sample.csv"' } })
    expect((await downloadReportCsv('p', 'r1', 'report')).filename).toBe('r1-report-sample.csv')
    apiMock.get.mockResolvedValueOnce({ data: new Blob(['a']), headers: {} })
    expect((await downloadReportCsv('p', 'r1', 'journal')).filename).toBe('r1-journal.csv')
  })
})
