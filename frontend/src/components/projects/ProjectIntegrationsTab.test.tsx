import { render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ProjectIntegrationsTab from './ProjectIntegrationsTab'

const api = vi.hoisted(() => ({
  fetchProjectIntegrations: vi.fn(),
  generateWordpressSecret: vi.fn(),
  revokeIntegration: vi.fn(),
  rotateWordpressSecret: vi.fn(),
  saveGA4Integration: vi.fn(),
  saveGSCIntegration: vi.fn(),
  saveTildaIntegration: vi.fn(),
  saveYandexIntegration: vi.fn(),
  verifyWordpressIntegration: vi.fn(),
}))
vi.mock('@/api/integrationsAPI', () => api)

const item = (platform: string, status: string, health: unknown = null) => ({ platform, connected: true, status, health })

describe('ProjectIntegrationsTab: состояния источников', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('сохранённый ключ GSC не показывается как «Подключено»', async () => {
    api.fetchProjectIntegrations.mockResolvedValue({
      projectId: 'p1',
      items: [item('gsc', 'not_verified', { state: 'not_verified', reason: 'no_sync_yet' })],
    })
    render(<ProjectIntegrationsTab projectId="p1" projectUrl="https://example.com" />)
    await waitFor(() => expect(screen.getAllByText('Ключ сохранён, доступ не проверен').length).toBeGreaterThan(0))
    expect(screen.queryByText('Подключено')).not.toBeInTheDocument()
  })

  it('показывает причину отказа источника', async () => {
    api.fetchProjectIntegrations.mockResolvedValue({
      projectId: 'p1',
      items: [item('ga4', 'forbidden', { state: 'forbidden', reason: 'access_forbidden' })],
    })
    render(<ProjectIntegrationsTab projectId="p1" projectUrl="https://example.com" />)
    await waitFor(() => expect(screen.getAllByText('Нет доступа').length).toBeGreaterThan(0))
  })

  it('данные получены — единственное состояние с зелёным «healthy»', async () => {
    api.fetchProjectIntegrations.mockResolvedValue({
      projectId: 'p1',
      items: [item('yandex', 'healthy', { state: 'healthy', reason: null })],
    })
    render(<ProjectIntegrationsTab projectId="p1" projectUrl="https://example.com" />)
    await waitFor(() => expect(screen.getAllByText('Данные получены').length).toBeGreaterThan(0))
  })
})
