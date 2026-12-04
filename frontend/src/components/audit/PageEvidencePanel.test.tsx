import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import PageEvidencePanel from './PageEvidencePanel'
import { WireError } from '../../api/wire'
import type { AuditPageRow, AuditPagesPage, PageEvidence } from '../../types/evidence'

const api = vi.hoisted(() => ({ fetchAuditPages: vi.fn(), fetchPageEvidence: vi.fn() }))
vi.mock('../../api/auditEvidenceAPI', () => api)

const row = (n: number, over: Partial<AuditPageRow> = {}): AuditPageRow => ({
  position: n, url: `https://a.test/p${n}`, finalUrl: null, statusCode: 200, title: `Title ${n}`, h1Count: 1, error: null,
  evidence: { evidenceId: `e${n}`, contentHash: `h${n}`, recordedAt: '2026-12-03T10:00:00+00:00', htmlHash: 'x', textTruncated: false }, ...over,
})
const pageOf = (items: AuditPageRow[], over: Partial<AuditPagesPage> = {}): AuditPagesPage => ({
  auditId: 'a1', projectId: 'p1', status: 'completed', filter: 'all', offset: 0, limit: 25, total: items.length, pagesTotal: items.length, items, ...over,
})
const evidenceOf = (url: string, over: Partial<PageEvidence> = {}): PageEvidence => ({
  auditId: 'a1', projectId: 'p1', url, verified: true, evidenceId: 'e1', contentHash: 'hash-1', schemaVersion: 'page_evidence_v1', finalUrl: url,
  statusCode: 200, recordedAt: '2026-12-03T10:00:00+00:00', htmlHash: 'html-hash', textTruncated: false, jsonldBlocks: 0,
  facts: { title: 'Fact title', description: 'Fact description', h1: ['Fact h1'], lang: 'ru', jsonldPresent: false, jsonld: null, text: 'Fact text' }, ...over,
})
const httpError = (status: number, data: unknown = {}) =>
  new AxiosError('x', 'ERR', undefined, null, { status, statusText: '', headers: {}, data, config: {} as InternalAxiosRequestConfig })
const deferred = <T,>() => {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

describe('PageEvidencePanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('shows rows, an open button for evidence and a named reason when there is none', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([
      row(1), row(2, { statusCode: 404, evidence: null }), row(3, { statusCode: null, error: 'timeout', evidence: null }), row(4, { evidence: null }),
    ]))
    render(<PageEvidencePanel auditUid="a1" />)
    expect(screen.getByText('Загружаю страницы…')).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'Открыть доказательство https://a.test/p1' })).toBeInTheDocument()
    expect(screen.getByText('Ответ 404: снимок не сохраняется')).toBeInTheDocument()
    expect(screen.getByText('Страница не загружена (timeout)')).toBeInTheDocument()
    expect(screen.getByText('Снимок не сохранён')).toBeInTheDocument()
    expect(screen.getByText('нет ответа')).toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Страницы аудита и их доказательства' })).toBeInTheDocument()
  })

  it('tells an audit without pages from a filter without matches', async () => {
    api.fetchAuditPages.mockResolvedValueOnce(pageOf([], { pagesTotal: 0 }))
    const { unmount } = render(<PageEvidencePanel auditUid="a1" />)
    expect(await screen.findByText('В этом аудите нет сохранённых страниц.')).toBeInTheDocument()
    unmount()
    api.fetchAuditPages.mockResolvedValueOnce(pageOf([], { pagesTotal: 9, filter: 'error' }))
    render(<PageEvidencePanel auditUid="a2" />)
    expect(await screen.findByText('Под выбранный фильтр страниц нет.')).toBeInTheDocument()
  })

  it('reports failures in distinct words and retries', async () => {
    api.fetchAuditPages.mockRejectedValueOnce(new AxiosError('net', 'ERR_NETWORK')).mockResolvedValueOnce(pageOf([row(1)]))
    render(<PageEvidencePanel auditUid="a1" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Нет связи с сервером')
    await userEvent.click(screen.getByRole('button', { name: 'Повторить' }))
    expect(await screen.findByText('https://a.test/p1', { exact: false })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it.each([
    [new WireError('x'), 'неожиданном виде'],
    [httpError(404, { error: { message: 'audit_not_found' } }), 'Аудит не найден или недоступен'],
    [httpError(503), 'Сервис временно недоступен'],
    [new AxiosError('t', 'ECONNABORTED'), 'не ответил вовремя'],
  ])('maps a list failure to its own text', async (error, expected) => {
    api.fetchAuditPages.mockRejectedValue(error)
    render(<PageEvidencePanel auditUid="a1" />)
    expect(await screen.findByRole('alert')).toHaveTextContent(expected)
  })

  it('does not offer a retry for a missing audit', async () => {
    api.fetchAuditPages.mockRejectedValue(httpError(404, { error: { message: 'audit_not_found' } }))
    render(<PageEvidencePanel auditUid="a1" />)
    await screen.findByRole('alert')
    expect(screen.queryByRole('button', { name: 'Повторить' })).not.toBeInTheDocument()
  })

  it('pages forward and back and disables the edges', async () => {
    api.fetchAuditPages.mockImplementation(async (_uid: string, query: { offset: number }) =>
      pageOf([row(query.offset + 1)], { offset: query.offset, total: 40, pagesTotal: 40 }))
    render(<PageEvidencePanel auditUid="a1" />)
    await screen.findByText('Показаны 1–1 из 40')
    expect(screen.getByRole('button', { name: 'Назад' })).toBeDisabled()
    await userEvent.click(screen.getByRole('button', { name: 'Вперёд' }))
    await screen.findByText('Показаны 26–26 из 40')
    expect(api.fetchAuditPages).toHaveBeenLastCalledWith('a1', { offset: 25, limit: 25, filter: 'all' }, expect.any(AbortSignal))
    await userEvent.click(screen.getByRole('button', { name: 'Назад' }))
    await screen.findByText('Показаны 1–1 из 40')
  })

  it('a filter change returns to the first page and asks for the new filter', async () => {
    api.fetchAuditPages.mockImplementation(async (_uid: string, query: { offset: number; filter: string }) =>
      pageOf([row(query.offset + 1)], { offset: query.offset, filter: query.filter as never, total: 60, pagesTotal: 60 }))
    render(<PageEvidencePanel auditUid="a1" />)
    await screen.findByText('Показаны 1–1 из 60')
    await userEvent.click(screen.getByRole('button', { name: 'Вперёд' }))
    await screen.findByText('Показаны 26–26 из 60')
    await userEvent.selectOptions(screen.getByLabelText('Показать'), 'no_evidence')
    await waitFor(() => expect(api.fetchAuditPages).toHaveBeenLastCalledWith('a1', { offset: 0, limit: 25, filter: 'no_evidence' }, expect.any(AbortSignal)))
    await screen.findByText('Показаны 1–1 из 60')
  })

  it('a late answer for the previous audit does not replace the current one', async () => {
    const late = deferred<AuditPagesPage>()
    api.fetchAuditPages.mockImplementation((uid: string) => (uid === 'old' ? late.promise : Promise.resolve(pageOf([row(7)], { auditId: 'new' }))))
    const { rerender } = render(<PageEvidencePanel auditUid="old" />)
    rerender(<PageEvidencePanel auditUid="new" />)
    await screen.findByText('https://a.test/p7', { exact: false })
    await act(async () => { late.resolve(pageOf([row(1)], { auditId: 'old' })) })
    expect(screen.queryByText('https://a.test/p1', { exact: false })).not.toBeInTheDocument()
    expect(screen.getByText('https://a.test/p7', { exact: false })).toBeInTheDocument()
  })

  it('aborts the request on unmount', async () => {
    const pending = deferred<AuditPagesPage>()
    let signal: AbortSignal | undefined
    api.fetchAuditPages.mockImplementation((_u: string, _q: unknown, s: AbortSignal) => { signal = s; return pending.promise })
    const { unmount } = render(<PageEvidencePanel auditUid="a1" />)
    expect(signal?.aborted).toBe(false)
    unmount()
    expect(signal?.aborted).toBe(true)
  })

  it('opens evidence from the keyboard, shows the confirmed hash and moves focus to the heading', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1)]))
    api.fetchPageEvidence.mockResolvedValue(evidenceOf('https://a.test/p1'))
    const user = userEvent.setup()
    render(<PageEvidencePanel auditUid="a1" />)
    const button = await screen.findByRole('button', { name: 'Открыть доказательство https://a.test/p1' })
    button.focus()
    await user.keyboard('{Enter}')
    const heading = await screen.findByRole('heading', { name: /Доказательство: https:\/\/a.test\/p1/ })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(screen.getByText('Хеш подтверждён')).toBeInTheDocument()
    expect(screen.getByText('hash-1')).toBeInTheDocument()
    expect(screen.getByText('html-hash')).toBeInTheDocument()
    expect(api.fetchPageEvidence).toHaveBeenCalledWith('a1', 'https://a.test/p1', expect.any(AbortSignal))
  })

  it('an unverified snapshot is flagged as an alert and not presented as proof', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1)]))
    api.fetchPageEvidence.mockResolvedValue(evidenceOf('https://a.test/p1', { verified: false }))
    render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть доказательство/ }))
    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText('Хеш не совпадает')).toBeInTheDocument()
    expect(screen.queryByText('Хеш подтверждён')).not.toBeInTheDocument()
  })

  it('renders untrusted page content as inert text', async () => {
    const payload = '<img src=x onerror="window.__pwned=1"><script>window.__pwned=1</script>'
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1, { title: payload })]))
    api.fetchPageEvidence.mockResolvedValue(evidenceOf('https://a.test/p1', {
      facts: { title: payload, description: payload, h1: [payload], lang: payload, jsonldPresent: true, jsonld: payload, text: payload },
    }))
    const { container } = render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть доказательство/ }))
    await screen.findByRole('heading', { name: /Доказательство/ })
    expect(container.querySelector('img, script')).toBeNull()
    expect(screen.getAllByText(payload, { exact: false }).length).toBeGreaterThanOrEqual(5)
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined()
  })

  it('says when the text was truncated', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1)]))
    api.fetchPageEvidence.mockResolvedValue(evidenceOf('https://a.test/p1', { textTruncated: true }))
    render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть доказательство/ }))
    expect(await screen.findByText('Текст обрезан до 50 000 символов.')).toBeInTheDocument()
  })

  it('a late evidence answer for a previously opened page is dropped', async () => {
    const first = deferred<PageEvidence>()
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1), row(2)]))
    api.fetchPageEvidence.mockImplementation((_u: string, url: string) => (url.endsWith('p1') ? first.promise : Promise.resolve(evidenceOf(url, { contentHash: 'hash-2' }))))
    render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: 'Открыть доказательство https://a.test/p1' }))
    await userEvent.click(screen.getByRole('button', { name: 'Открыть доказательство https://a.test/p2' }))
    await screen.findByText('hash-2')
    await act(async () => { first.resolve(evidenceOf('https://a.test/p1', { contentHash: 'hash-1' })) })
    expect(screen.queryByText('hash-1')).not.toBeInTheDocument()
    expect(screen.getByText('hash-2')).toBeInTheDocument()
  })

  it('names why evidence is missing and does not offer a retry for it', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1)]))
    api.fetchPageEvidence.mockRejectedValue(httpError(404, { error: { message: 'evidence_not_found' } }))
    render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть доказательство/ }))
    const alerts = await screen.findAllByRole('alert')
    expect(alerts[0]).toHaveTextContent('Для этой страницы доказательство не сохранено.')
    expect(screen.queryByRole('button', { name: 'Повторить' })).not.toBeInTheDocument()
  })

  it('changing the audit clears the opened evidence', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1)]))
    api.fetchPageEvidence.mockResolvedValue(evidenceOf('https://a.test/p1'))
    const { rerender } = render(<PageEvidencePanel auditUid="a1" />)
    await userEvent.click(await screen.findByRole('button', { name: /Открыть доказательство/ }))
    await screen.findByRole('heading', { name: /Доказательство:/ })
    rerender(<PageEvidencePanel auditUid="a2" />)
    await waitFor(() => expect(screen.queryByRole('heading', { name: /Доказательство:/ })).not.toBeInTheDocument())
  })

  it('does not make a link out of a non-http address', async () => {
    api.fetchAuditPages.mockResolvedValue(pageOf([row(1, { url: 'javascript:alert(1)' }), row(2)]))
    render(<PageEvidencePanel auditUid="a1" />)
    await screen.findByText('javascript:alert(1)')
    const links = screen.getAllByRole('link')
    expect(links).toHaveLength(1)
    expect(links[0]).toHaveAttribute('href', 'https://a.test/p2')
    expect(links[0]).toHaveAttribute('rel', expect.stringContaining('noopener'))
  })
})
