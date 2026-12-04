export type PageFilter = 'all' | 'error' | 'no_evidence' | 'with_evidence'

export interface EvidenceRef {
  evidenceId: string
  contentHash: string
  recordedAt: string | null
  htmlHash: string | null
  textTruncated: boolean
}

export interface AuditPageRow {
  position: number
  url: string
  finalUrl: string | null
  statusCode: number | null
  title: string | null
  h1Count: number | null
  error: string | null
  evidence: EvidenceRef | null
}

export interface AuditPagesPage {
  auditId: string
  projectId: string
  status: string
  filter: PageFilter
  offset: number
  limit: number
  total: number
  pagesTotal: number
  items: AuditPageRow[]
}

export interface PageEvidence {
  auditId: string
  projectId: string
  url: string
  // Результат пересчёта хеша на сервере: false означает, что снимок изменён после записи.
  verified: boolean
  evidenceId: string
  contentHash: string
  schemaVersion: string | null
  finalUrl: string | null
  statusCode: number | null
  recordedAt: string | null
  htmlHash: string | null
  textTruncated: boolean
  jsonldBlocks: number | null
  facts: {
    title: string | null
    description: string | null
    h1: string[]
    lang: string | null
    jsonldPresent: boolean | null
    jsonld: string | null
    text: string | null
  }
}
