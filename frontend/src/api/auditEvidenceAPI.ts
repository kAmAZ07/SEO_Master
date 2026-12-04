import api from './axiosConfig'
import { WireError, flag, integer, list, optionalRecord, record, requiredInteger, requiredText, text } from './wire'
import type { AuditPageRow, AuditPagesPage, PageEvidence, PageFilter } from '../types/evidence'

const FILTERS: PageFilter[] = ['all', 'error', 'no_evidence', 'with_evidence']

export const normalizePageRow = (value: unknown): AuditPageRow => {
  const row = record(value, 'страница')
  const evidence = row.evidence === null || row.evidence === undefined ? null : record(row.evidence, 'доказательство')
  return {
    position: requiredInteger(row.position, 'position'),
    url: requiredText(row.url, 'url'),
    finalUrl: text(row.final_url),
    statusCode: integer(row.status_code),
    title: text(row.title),
    h1Count: integer(row.h1_count),
    error: text(row.error),
    evidence: evidence && {
      evidenceId: requiredText(evidence.evidence_id, 'evidence_id'),
      contentHash: requiredText(evidence.content_hash, 'content_hash'),
      recordedAt: text(evidence.recorded_at),
      htmlHash: text(evidence.html_hash),
      textTruncated: flag(evidence.text_truncated) === true,
    },
  }
}

export const normalizePagesPage = (value: unknown): AuditPagesPage => {
  const body = record(value, 'список страниц')
  const filter = body.filter as PageFilter
  if (!FILTERS.includes(filter)) throw new WireError('список страниц: неизвестный фильтр')
  return {
    auditId: requiredText(body.audit_id, 'audit_id'),
    projectId: requiredText(body.project_id, 'project_id'),
    status: text(body.status) ?? 'unknown',
    filter,
    offset: requiredInteger(body.offset, 'offset'),
    limit: requiredInteger(body.limit, 'limit'),
    total: requiredInteger(body.total, 'total'),
    pagesTotal: requiredInteger(body.pages_total, 'pages_total'),
    items: list(body.items, 'items').map(normalizePageRow),
  }
}

export const normalizeEvidence = (value: unknown): PageEvidence => {
  const body = record(value, 'доказательство страницы')
  const sealed = record(body.evidence, 'evidence')
  const snapshot = record(sealed.snapshot, 'snapshot')
  const facts = optionalRecord(snapshot.facts)
  return {
    auditId: requiredText(body.audit_id, 'audit_id'),
    projectId: requiredText(body.project_id, 'project_id'),
    url: requiredText(body.url, 'url'),
    // Только явное true считается подтверждением.
    verified: body.verified === true,
    evidenceId: requiredText(sealed.evidence_id, 'evidence_id'),
    contentHash: requiredText(sealed.content_hash, 'content_hash'),
    schemaVersion: text(snapshot.schema_version),
    finalUrl: text(snapshot.final_url),
    statusCode: integer(snapshot.status_code),
    recordedAt: text(snapshot.recorded_at),
    htmlHash: text(snapshot.html_hash),
    textTruncated: flag(snapshot.text_truncated) === true,
    jsonldBlocks: integer(snapshot.jsonld_blocks),
    facts: {
      title: text(facts.title),
      description: text(facts.description),
      h1: Array.isArray(facts.h1) ? facts.h1.filter((item): item is string => typeof item === 'string') : [],
      lang: text(facts.lang),
      jsonldPresent: flag(facts.jsonld_present),
      jsonld: text(facts.jsonld),
      text: text(facts.text),
    },
  }
}

export const fetchAuditPages = async (
  uid: string,
  query: { offset: number; limit: number; filter: PageFilter },
  signal?: AbortSignal,
): Promise<AuditPagesPage> => {
  const response = await api.get(`/audit/${encodeURIComponent(uid)}/pages`, { params: query, signal })
  return normalizePagesPage(response.data)
}

export const fetchPageEvidence = async (uid: string, url: string, signal?: AbortSignal): Promise<PageEvidence> => {
  const response = await api.get(`/audit/${encodeURIComponent(uid)}/evidence`, { params: { url }, signal })
  return normalizeEvidence(response.data)
}
