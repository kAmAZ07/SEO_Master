import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ContentOptimization from './ContentOptimization'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('../api/axiosConfig', () => ({ default: http }))

const base = { wordCount: 3, keywordDensity: 0, recommendations: [], issues: [], source: 'semantic_service' }

const analyze = async () => {
  render(<MemoryRouter><ContentOptimization /></MemoryRouter>)
  await userEvent.type(screen.getByLabelText('URL страницы'), 'https://s.test/')
  await userEvent.type(screen.getByLabelText('Целевой запрос'), 'два')
  await userEvent.type(screen.getByLabelText('Текст страницы'), 'один два три')
  await userEvent.click(screen.getByRole('button', { name: 'Анализировать' }))
}

describe('ContentOptimization', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    http.get.mockResolvedValue({ data: [{ id: 'h', url: 'https://s.test/', keyword: '', score: null, analyzedAt: '2026-12-02T10:00:00Z' }] })
  })

  it('без данных показывает причину вместо нулевой оценки, а уникальность не выдумывает', async () => {
    http.post.mockResolvedValue({ data: { ...base, score: null, scoreReason: 'keywords_missing', uniqueness: null,
      contentGap: { status: 'unavailable', gap: null, missingKeywords: [] } } })
    await analyze()
    await waitFor(() => expect(screen.getByText('Нет данных')).toBeInTheDocument())
    expect(screen.getByText('Причина: не заданы ключевые фразы')).toBeInTheDocument()
    expect(screen.getByText('Не измеряется')).toBeInTheDocument()
    expect(screen.getByText(/не загружен эталонный корпус/)).toBeInTheDocument()
    expect(screen.queryByText('0/100')).not.toBeInTheDocument()
  })

  it('показывает Content Gap с долей эталонов и предупреждает о неполном происхождении', async () => {
    http.post.mockResolvedValue({ data: { ...base, score: 67, uniqueness: null, referenceProvenanceComplete: false,
      contentGap: { status: 'ok', gap: 50, missingKeywords: [{ phrase: 'цены', referenceDocs: 2, referenceShare: 1 }] } } })
    await analyze()
    await waitFor(() => expect(screen.getByText('67/100')).toBeInTheDocument())
    expect(screen.getByText('50 п. п.')).toBeInTheDocument()
    expect(screen.getByText(/цены: есть в 2 эталонных текстах \(100 %\)/)).toBeInTheDocument()
    expect(screen.getByText(/нет адреса, даты или права использования/)).toBeInTheDocument()
  })

  it('пустая оценка в истории показывается прочерком', async () => {
    render(<MemoryRouter><ContentOptimization /></MemoryRouter>)
    await waitFor(() => expect(screen.getByText('—')).toBeInTheDocument())
  })
})
