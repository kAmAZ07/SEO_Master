export type ReportType = 'weekly' | 'monthly'
export type ReportDataMode = 'connected' | 'sample'
export type ReportSlice = 'report' | 'journal'

export interface ReportPeriod { start: string; end: string }

export interface ReportSummary {
  reportId: string
  createdAt: string | null
  reportType: ReportType | null
  dataMode: ReportDataMode
  schemaVersion: string
  period: ReportPeriod | null
}

export interface ReportSourceSnapshot { source: string; snapshotId: string | null; capturedAt: string | null; state: string; reason: string | null }

export interface ReportManifest {
  reportId: string
  schemaVersion: string
  generatorVersion: string
  reportType: ReportType | null
  dataMode: ReportDataMode
  sampleDataNotice: string | null
  period: ReportPeriod | null
  generatedAt: string | null
  contentHash: string
  sourceSnapshots: ReportSourceSnapshot[]
  files: Array<{ name: string; sha256: string; bytes: number; rows: number }>
  unavailableFiles: Array<{ name: string; reason: string }>
  // true — хеши пересобранных файлов совпали; false — не совпали; null — проверить нельзя (reason говорит почему).
  reproducible: boolean | null
  reproducibleReason: string | null
}

export interface ReportRows { reportId: string; slice: ReportSlice; columns: string[]; rowCount: number; truncated: boolean; rows: string[][] }

export interface CreateReportInput { reportType: ReportType; periodStart?: string; periodEnd?: string; dataMode: ReportDataMode }
