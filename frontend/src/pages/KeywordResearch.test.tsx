import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import KeywordResearch from './KeywordResearch'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }))
vi.mock('../api/axiosConfig', () => ({ default: http }))

const found = {
  id: '1', keyword: 'seo аудит', volume: null, volumeSource: null, impressions: 1500, clicks: 91, position: 3,
}

const search = async () => {
  render(<MemoryRouter><KeywordResearch /></MemoryRouter>)
  await userEvent.type(screen.getByRole('textbox'), 'аудит')
  await userEvent.click(screen.getByRole('button', { name: 'Найти' }))
}

describe('KeywordResearch', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    http.get.mockResolvedValue({ data: [] })
  })

  it('показывает показы GSC и не называет их объёмом', async () => {
    http.post.mockResolvedValue({ data: [found] })
    await search()
    await waitFor(() => expect(screen.getByText(/Показы GSC: 1\D500/)).toBeInTheDocument())
    expect(screen.queryByText(/Объём:/)).not.toBeInTheDocument()
    expect(screen.getByText(/Позиция \(взвешена показами\): 3/)).toBeInTheDocument()
  })

  it('не отправляет выдуманный объём при добавлении в отслеживаемые', async () => {
    http.post.mockResolvedValueOnce({ data: [found] }).mockResolvedValueOnce({ data: {} })
    await search()
    await userEvent.click(await screen.findByRole('button', { name: 'Отслеживать' }))
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(2))
    expect(http.post.mock.calls[1][1].volume ?? null).toBeNull()
  })

  it('помечает прежний объём без подтверждённого источника', async () => {
    http.get.mockResolvedValue({ data: [{ id: '2', keyword: 'старый', volume: 700, volumeSource: 'legacy_unverified', impressions: null }] })
    render(<MemoryRouter><KeywordResearch /></MemoryRouter>)
    await waitFor(() => expect(screen.getByText(/700 \(источник не подтверждён\)/)).toBeInTheDocument())
  })
})
