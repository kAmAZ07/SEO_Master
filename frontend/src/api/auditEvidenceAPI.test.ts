import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMock = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('./axiosConfig', () => ({ default: apiMock }))

import { fetchAuditPages, fetchPageEvidence, normalizeEvidence, normalizePagesPage } from './auditEvidenceAPI'
import { WireError } from './wire'

const row = (over: Record<string, unknown> = {}) => ({
  position: 1, url: 'https://a.test/p', final_url: 'https://a.test/p', status_code: 200, title: 'T', h1_count: 1, error: null,
  evidence: { evidence_id: 'e1', content_hash: 'h1', recorded_at: '2026-12-03T10:00:00+00:00', html_hash: 'x', text_truncated: false },
  ...over,
})
const page = (over: Record<string, unknown> = {}) => ({
  audit_id: 'a1', project_id: 'p1', status: 'completed', filter: 'all', offset: 0, limit: 25, total: 1, pages_total: 1, items: [row()], ...over,
})
const evidence = (over: Record<string, unknown> = {}) => ({
  audit_id: 'a1', project_id: 'p1', url: 'https://a.test/p', verified: true,
  evidence: { evidence_id: 'e1', content_hash: 'h1', snapshot: { schema_version: 'page_evidence_v1', final_url: 'https://a.test/p', status_code: 200,
    recorded_at: '2026-12-03T10:00:00+00:00', html_hash: 'x', text_truncated: true, jsonld_blocks: 0,
    facts: { title: 'T', description: null, h1: ['H', 7], lang: 'ru', jsonld_present: false, jsonld: null, text: 'body' } } },
  ...over,
})

describe('auditEvidenceAPI', () => {
  beforeEach(() => vi.clearAllMocks())

  it('maps pages and keeps rows without evidence as null', () => {
    const result = normalizePagesPage(page({ items: [row(), row({ position: 2, status_code: 404, evidence: null, title: null, h1_count: null })] }))
    expect(result.items[0].evidence).toEqual({ evidenceId: 'e1', contentHash: 'h1', recordedAt: '2026-12-03T10:00:00+00:00', htmlHash: 'x', textTruncated: false })
    expect(result.items[1]).toMatchObject({ statusCode: 404, evidence: null, title: null, h1Count: null })
    expect(result).toMatchObject({ total: 1, pagesTotal: 1, projectId: 'p1' })
  })

  it.each([
    ['not an object', 'text'],
    ['unknown filter', page({ filter: 'drop' })],
    ['items not a list', page({ items: {} })],
    ['missing total', page({ total: undefined })],
    ['fractional total', page({ total: 1.5 })],
    ['row without url', page({ items: [row({ url: '' })] })],
    ['evidence without hash', page({ items: [row({ evidence: { evidence_id: 'e' } })] })],
  ])('rejects a malformed list: %s', (_name, body) => {
    expect(() => normalizePagesPage(body)).toThrow(WireError)
  })

  it('maps evidence, drops non-string h1 items and counts only an explicit true as verified', () => {
    const mapped = normalizeEvidence(evidence())
    expect(mapped).toMatchObject({ verified: true, evidenceId: 'e1', contentHash: 'h1', textTruncated: true, statusCode: 200 })
    expect(mapped.facts).toMatchObject({ title: 'T', description: null, h1: ['H'], lang: 'ru', text: 'body' })
    for (const value of [false, 'true', 1, null, undefined]) {
      expect(normalizeEvidence(evidence({ verified: value })).verified).toBe(false)
    }
  })

  it('rejects evidence without a sealed snapshot', () => {
    expect(() => normalizeEvidence(evidence({ evidence: { evidence_id: 'e', content_hash: 'h' } }))).toThrow(WireError)
    expect(() => normalizeEvidence({ audit_id: 'a', project_id: 'p', url: 'u' })).toThrow(WireError)
  })

  it('requests pages with paging params and an encoded id', async () => {
    apiMock.get.mockResolvedValue({ data: page() })
    const controller = new AbortController()
    await fetchAuditPages('a/../b', { offset: 25, limit: 25, filter: 'error' }, controller.signal)
    expect(apiMock.get).toHaveBeenCalledWith('/audit/a%2F..%2Fb/pages', { params: { offset: 25, limit: 25, filter: 'error' }, signal: controller.signal })
  })

  it('requests evidence by url as a query parameter, not as a path', async () => {
    apiMock.get.mockResolvedValue({ data: evidence() })
    await fetchPageEvidence('a1', 'https://a.test/p?x=1&y=2')
    expect(apiMock.get).toHaveBeenCalledWith('/audit/a1/evidence', { params: { url: 'https://a.test/p?x=1&y=2' }, signal: undefined })
  })
})
