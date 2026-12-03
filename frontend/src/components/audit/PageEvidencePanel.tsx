import { useCallback, useEffect, useRef, useState } from 'react'
import { fetchAuditPages, fetchPageEvidence } from '../../api/auditEvidenceAPI'
import type { AuditPageRow, AuditPagesPage, PageEvidence, PageFilter } from '../../types/evidence'
import { describeFailure, isAbort, type LoadFailure } from '../../utils/loadFailure'
import { formatDateTime } from '../../utils/format'
import Badge from '../ui/Badge'
import Button from '../ui/Button'
import Card from '../ui/Card'

const PAGE_SIZE = 25

const FILTER_LABELS: Record<PageFilter, string> = {
  all: 'Все страницы',
  with_evidence: 'С доказательством',
  no_evidence: 'Без доказательства',
  error: 'С ошибкой или не 200',
}

const LIST_CODES = { audit_not_found: 'Аудит не найден или недоступен для вашей учётной записи.' }
const EVIDENCE_CODES = {
  audit_not_found: 'Аудит не найден или недоступен для вашей учётной записи.',
  page_not_found: 'Такой страницы в этом аудите нет.',
  evidence_not_found: 'Для этой страницы доказательство не сохранено.',
}

type ListState =
  | { phase: 'loading' }
  | { phase: 'error'; failure: LoadFailure }
  | { phase: 'ready'; data: AuditPagesPage }

type DetailState =
  | { phase: 'idle' }
  | { phase: 'loading'; url: string }
  | { phase: 'error'; url: string; failure: LoadFailure }
  | { phase: 'ready'; data: PageEvidence }

const safeHref = (value: string): string | null => {
  try {
    const url = new URL(value)
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null
  } catch {
    return null
  }
}

// Почему у страницы нет снимка: причина названа, а не оставлена пустой ячейкой.
const missingEvidenceReason = (row: AuditPageRow): string => {
  if (row.error) return `Страница не загружена (${row.error})`
  if (row.statusCode !== null && (row.statusCode < 200 || row.statusCode > 299)) return `Ответ ${row.statusCode}: снимок не сохраняется`
  return 'Снимок не сохранён'
}

const when = (value: string | null): string => {
  if (!value) return 'не указано'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : formatDateTime(parsed)
}

const Field = ({ label, children }: { label: string; children: React.ReactNode }) => (
  <div className="grid gap-1 py-2 sm:grid-cols-[12rem_1fr]">
    <dt className="text-sm font-medium text-gray-500">{label}</dt>
    <dd className="min-w-0 break-words text-sm text-gray-900">{children}</dd>
  </div>
)

const Mono = ({ children }: { children: React.ReactNode }) => <code className="break-all font-mono text-xs">{children}</code>

// Всё содержимое чужого сайта выводится как обычный текст: React экранирует его, разметка не исполняется.
export const EvidenceDetails = ({ evidence, headingRef }: { evidence: PageEvidence; headingRef?: React.Ref<HTMLHeadingElement> }) => (
  <section aria-labelledby="evidence-heading" className="space-y-3">
    <h3 id="evidence-heading" ref={headingRef} tabIndex={-1} className="break-all text-lg font-semibold text-gray-900">
      Доказательство: {evidence.url}
    </h3>
    {evidence.verified ? (
      <p><Badge variant="success">Хеш подтверждён</Badge> <span className="text-sm text-gray-600">Сервер пересчитал хеш снимка, он совпал с сохранённым.</span></p>
    ) : (
      <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">
        <Badge variant="danger">Хеш не совпадает</Badge> Снимок мог быть изменён после записи. Не используйте его как доказательство.
      </div>
    )}
    <dl className="divide-y divide-gray-100">
      <Field label="Итоговый адрес">{evidence.finalUrl ?? 'не указан'}</Field>
      <Field label="Код ответа">{evidence.statusCode ?? 'не указан'}</Field>
      <Field label="Записано">{when(evidence.recordedAt)}</Field>
      <Field label="Идентификатор"><Mono>{evidence.evidenceId}</Mono></Field>
      <Field label="Хеш снимка"><Mono>{evidence.contentHash}</Mono></Field>
      <Field label="Хеш HTML">{evidence.htmlHash ? <Mono>{evidence.htmlHash}</Mono> : 'не указан'}</Field>
      <Field label="Язык страницы">{evidence.facts.lang ?? 'не указан'}</Field>
      <Field label="Title">{evidence.facts.title ?? 'нет'}</Field>
      <Field label="Description">{evidence.facts.description ?? 'нет'}</Field>
      <Field label="H1">{evidence.facts.h1.length ? evidence.facts.h1.map((h, i) => <span key={i} className="block">{h}</span>) : 'нет'}</Field>
      <Field label="JSON-LD">
        {evidence.facts.jsonldPresent === false ? 'нет' : evidence.facts.jsonld ? (
          <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded bg-gray-50 p-2 text-xs">{evidence.facts.jsonld}</pre>
        ) : `блоков: ${evidence.jsonldBlocks ?? 'неизвестно'}, одиночного блока для показа нет`}
      </Field>
      <Field label="Текст страницы">
        {evidence.facts.text ? (
          <>
            <pre tabIndex={0} aria-label="Текст страницы" className="max-h-64 overflow-auto whitespace-pre-wrap rounded bg-gray-50 p-2 text-xs">{evidence.facts.text}</pre>
            {evidence.textTruncated && <p className="mt-1 text-xs text-amber-700">Текст обрезан до 50 000 символов.</p>}
          </>
        ) : 'нет'}
      </Field>
    </dl>
  </section>
)

interface Props {
  auditUid: string
}

const PageEvidencePanel = ({ auditUid }: Props) => {
  const [filter, setFilter] = useState<PageFilter>('all')
  const [offset, setOffset] = useState(0)
  const [reloadKey, setReloadKey] = useState(0)
  const [list, setList] = useState<ListState>({ phase: 'loading' })
  const [detail, setDetail] = useState<DetailState>({ phase: 'idle' })
  const detailAbort = useRef<AbortController | null>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  // Смена аудита: прежний выбор и страница не переносятся.
  useEffect(() => {
    detailAbort.current?.abort()
    setFilter('all')
    setOffset(0)
    setDetail({ phase: 'idle' })
  }, [auditUid])

  useEffect(() => {
    const controller = new AbortController()
    setList({ phase: 'loading' })
    fetchAuditPages(auditUid, { offset, limit: PAGE_SIZE, filter }, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setList({ phase: 'ready', data })
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbort(error)) return
        setList({ phase: 'error', failure: describeFailure(error, 'список страниц', LIST_CODES) })
      })
    return () => controller.abort()
  }, [auditUid, offset, filter, reloadKey])

  useEffect(() => () => detailAbort.current?.abort(), [])

  const openEvidence = useCallback((url: string) => {
    detailAbort.current?.abort()
    const controller = new AbortController()
    detailAbort.current = controller
    setDetail({ phase: 'loading', url })
    fetchPageEvidence(auditUid, url, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return
        setDetail({ phase: 'ready', data })
        window.setTimeout(() => headingRef.current?.focus(), 0)
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isAbort(error)) return
        setDetail({ phase: 'error', url, failure: describeFailure(error, 'доказательство страницы', EVIDENCE_CODES) })
      })
  }, [auditUid])

  const changeFilter = (next: PageFilter) => {
    detailAbort.current?.abort()
    setDetail({ phase: 'idle' })
    setOffset(0)
    setFilter(next)
  }

  const data = list.phase === 'ready' ? list.data : null
  const from = data && data.items.length ? data.offset + 1 : 0
  const to = data ? data.offset + data.items.length : 0

  return (
    <Card className="p-6" aria-labelledby="evidence-panel-title">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 id="evidence-panel-title" className="text-xl font-semibold text-gray-900">Доказательства страниц</h2>
          <p className="mt-1 text-sm text-gray-600">
            Снимок фактов страницы на момент обхода: title, description, H1, язык, JSON-LD, текст и хеши. HTML не показывается.
          </p>
        </div>
        <div>
          <label htmlFor="evidence-filter" className="block text-sm font-medium text-gray-700">Показать</label>
          <select
            id="evidence-filter"
            value={filter}
            onChange={(event) => changeFilter(event.target.value as PageFilter)}
            className="mt-1 rounded-md border border-gray-300 px-3 py-2 text-sm"
          >
            {(Object.keys(FILTER_LABELS) as PageFilter[]).map((key) => <option key={key} value={key}>{FILTER_LABELS[key]}</option>)}
          </select>
        </div>
      </div>

      <div className="mt-4" aria-live="polite" aria-busy={list.phase === 'loading'}>
        {list.phase === 'loading' && <p className="text-sm text-gray-600">Загружаю страницы…</p>}
        {list.phase === 'error' && (
          <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800">
            <p>{list.failure.text}</p>
            {list.failure.kind !== 'not_found' && (
              <Button type="button" variant="outline" size="sm" className="mt-3" onClick={() => setReloadKey((n) => n + 1)}>Повторить</Button>
            )}
          </div>
        )}
        {data && data.pagesTotal === 0 && <p className="text-sm text-gray-600">В этом аудите нет сохранённых страниц.</p>}
        {data && data.pagesTotal > 0 && data.total === 0 && <p className="text-sm text-gray-600">Под выбранный фильтр страниц нет.</p>}
        {data && data.items.length > 0 && (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <caption className="sr-only">Страницы аудита и их доказательства</caption>
                <thead>
                  <tr className="border-b border-gray-200 text-gray-600">
                    <th scope="col" className="px-3 py-2">№</th>
                    <th scope="col" className="px-3 py-2">Адрес</th>
                    <th scope="col" className="px-3 py-2">Код</th>
                    <th scope="col" className="px-3 py-2">Title</th>
                    <th scope="col" className="px-3 py-2">Доказательство</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((row) => {
                    const href = safeHref(row.url)
                    return (
                      <tr key={row.position} className="border-b border-gray-100 align-top">
                        <td className="px-3 py-2 text-gray-500">{row.position}</td>
                        <td className="max-w-xs break-all px-3 py-2">
                          {row.url}
                          {href && <> <a href={href} target="_blank" rel="noopener noreferrer nofollow" className="text-blue-700 underline" aria-label={`Открыть ${row.url} в новой вкладке`}>↗</a></>}
                        </td>
                        <td className="px-3 py-2">{row.statusCode ?? 'нет ответа'}</td>
                        <td className="max-w-xs break-words px-3 py-2">{row.title ?? <span className="text-gray-400">нет</span>}</td>
                        <td className="px-3 py-2">
                          {row.evidence ? (
                            <Button type="button" variant="outline" size="sm" onClick={() => openEvidence(row.url)} aria-label={`Открыть доказательство ${row.url}`}>
                              Открыть
                            </Button>
                          ) : (
                            <span className="text-gray-600">{missingEvidenceReason(row)}</span>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <nav aria-label="Страницы списка" className="mt-3 flex flex-wrap items-center justify-between gap-2 text-sm text-gray-700">
              <span>Показаны {from}–{to} из {data.total}</span>
              <span className="flex gap-2">
                <Button type="button" variant="outline" size="sm" disabled={data.offset === 0} onClick={() => setOffset(Math.max(0, data.offset - PAGE_SIZE))}>Назад</Button>
                <Button type="button" variant="outline" size="sm" disabled={data.offset + data.items.length >= data.total} onClick={() => setOffset(data.offset + PAGE_SIZE)}>Вперёд</Button>
              </span>
            </nav>
          </>
        )}
      </div>

      <div className="mt-6" aria-live="polite">
        {detail.phase === 'loading' && <p className="text-sm text-gray-600">Загружаю доказательство…</p>}
        {detail.phase === 'error' && (
          <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800">
            <p className="break-all">{detail.url}</p>
            <p>{detail.failure.text}</p>
            {detail.failure.kind !== 'not_found' && (
              <Button type="button" variant="outline" size="sm" className="mt-3" onClick={() => openEvidence(detail.url)}>Повторить</Button>
            )}
          </div>
        )}
        {detail.phase === 'ready' && <EvidenceDetails evidence={detail.data} headingRef={headingRef} />}
      </div>
    </Card>
  )
}

export default PageEvidencePanel
