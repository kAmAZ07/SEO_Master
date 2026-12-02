import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import OutboundLinks from './OutboundLinks'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('../api/axiosConfig', () => ({ default: http }))

const scan = (over = {}) => ({
  pageUrl: 'https://site.example/p',
  fetchedAt: '2026-12-02T10:00:00Z',
  limit: 25,
  truncated: false,
  items: [{ id: '1', pageUrl: 'https://site.example/p', href: 'https://other.example/a', type: 'nofollow', anchorText: 'A' }],
  ...over,
})

const run = async () => {
  render(<MemoryRouter><OutboundLinks /></MemoryRouter>)
  await userEvent.type(screen.getByPlaceholderText('https://example.com'), 'https://site.example/p')
  await userEvent.click(screen.getByRole('button', { name: 'Сканировать ссылки' }))
}

describe('OutboundLinks', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('не запрашивает сохранённые «обратные» ссылки и называет себя аудитом исходящих', () => {
    render(<MemoryRouter><OutboundLinks /></MemoryRouter>)
    expect(http.get).not.toHaveBeenCalled()
    expect(screen.getByRole('heading', { name: 'Исходящие ссылки' })).toBeInTheDocument()
    expect(screen.getByText(/источник входящих ссылок не подключён/)).toBeInTheDocument()
  })

  it('отправляет скан на outbound-links и показывает, на какой странице стоит ссылка', async () => {
    http.post.mockResolvedValue({ data: scan() })
    await run()
    await waitFor(() => expect(screen.getByText('https://other.example/a')).toBeInTheDocument())
    expect(http.post).toHaveBeenCalledWith('/outbound-links/analyze', { url: 'https://site.example/p', projectId: undefined })
    expect(screen.getByText(/Стоит на странице: https:\/\/site\.example\/p/)).toBeInTheDocument()
  })

  it('предупреждает, что показана только часть ссылок', async () => {
    http.post.mockResolvedValue({ data: scan({ truncated: true }) })
    await run()
    await waitFor(() => expect(screen.getByText(/Показаны первые 25 внешних ссылок/)).toBeInTheDocument())
  })
})
