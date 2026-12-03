import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import SourceHealthPanel from './SourceHealthPanel'
import { describeSourceState } from '../../utils/sourceHealth'

const api = vi.hoisted(() => ({ fetchProjectIntegrations: vi.fn() }))
vi.mock('../../api/integrationsAPI', () => api)

const item = (platform: string, health: { state: string; reason?: string | null; providerCode?: string | null; checkedAt?: string | null } | null, status = 'connected') => ({
  platform, connected: true, status, health,
})

describe('SourceHealthPanel', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows each source with its own state, reason and provider code', async () => {
    api.fetchProjectIntegrations.mockResolvedValue({ projectId: 'p', items: [
      item('gsc', { state: 'healthy', checkedAt: '2026-12-01T10:00:00+00:00' }),
      item('ga4', { state: 'quota_exceeded', reason: 'daily_limit', providerCode: '429' }),
    ] })
    render(<SourceHealthPanel projectId="p" />)
    expect(screen.getByText('Загружаю состояние источников…')).toBeInTheDocument()
    expect(await screen.findByText('Данные получены')).toBeInTheDocument()
    expect(screen.getByText('Превышена квота')).toBeInTheDocument()
    expect(screen.getByText(/Причина: daily_limit/)).toBeInTheDocument()
    expect(screen.getByText(/код провайдера: 429/)).toBeInTheDocument()
    expect(screen.getByText('Не подключён')).toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Источники данных' }).children).toHaveLength(3)
    expect(screen.getByText(/Источников, требующих внимания: 1/)).toBeInTheDocument()
  })

  it('does not call a saved key a working source', async () => {
    api.fetchProjectIntegrations.mockResolvedValue({ projectId: 'p', items: [item('gsc', null, 'not_verified')] })
    render(<SourceHealthPanel projectId="p" />)
    expect(await screen.findByText('Ключ сохранён, доступ не проверен')).toBeInTheDocument()
    expect(screen.queryByText('Данные получены')).not.toBeInTheDocument()
  })

  it('treats an unknown state as needing attention instead of healthy', () => {
    expect(describeSourceState('brand_new')).toEqual({ label: 'Неизвестное состояние: brand_new', tone: 'bad' })
  })

  it('shows a failure and retries', async () => {
    api.fetchProjectIntegrations.mockRejectedValueOnce(new Error('boom')).mockResolvedValueOnce({ projectId: 'p', items: [] })
    render(<SourceHealthPanel projectId="p" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось загрузить состояние источников')
    await userEvent.click(screen.getByRole('button', { name: 'Повторить' }))
    expect(await screen.findAllByText('Не подключён')).toHaveLength(3)
  })

  it('a late answer for the previous project does not replace the current one', async () => {
    let resolveOld!: (v: unknown) => void
    api.fetchProjectIntegrations.mockImplementation((id: string) => id === 'old'
      ? new Promise((r) => { resolveOld = r })
      : Promise.resolve({ projectId: 'new', items: [item('gsc', { state: 'revoked' })] }))
    const { rerender } = render(<SourceHealthPanel projectId="old" />)
    rerender(<SourceHealthPanel projectId="new" />)
    expect(await screen.findByText('Доступ отозван')).toBeInTheDocument()
    resolveOld({ projectId: 'old', items: [item('gsc', { state: 'healthy' })] })
    await Promise.resolve()
    expect(screen.queryByText('Данные получены')).not.toBeInTheDocument()
  })
})
