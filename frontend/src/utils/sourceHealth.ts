// Состояния источников данных (ТЗ §8.1). Сохранённый ключ не означает доступ: подпись берётся из состояния последней синхронизации.
export type SourceTone = 'ok' | 'wait' | 'bad'

export const SOURCE_PLATFORMS: string[] = ['gsc', 'ga4', 'yandex']

export const SOURCE_NAMES: Record<string, string> = { gsc: 'Google Search Console', ga4: 'Google Analytics 4', yandex: 'Яндекс Вебмастер' }

export const SOURCE_STATE_LABELS: Record<string, { label: string; tone: SourceTone }> = {
  not_verified: { label: 'Ключ сохранён, доступ не проверен', tone: 'wait' },
  not_configured: { label: 'Не подключён', tone: 'wait' },
  consent_required: { label: 'Нужно согласие', tone: 'bad' },
  syncing: { label: 'Синхронизация', tone: 'wait' },
  healthy: { label: 'Данные получены', tone: 'ok' },
  no_data: { label: 'Нет данных за период', tone: 'wait' },
  stale: { label: 'Данные устарели', tone: 'bad' },
  quota_exceeded: { label: 'Превышена квота', tone: 'bad' },
  forbidden: { label: 'Нет доступа', tone: 'bad' },
  revoked: { label: 'Доступ отозван', tone: 'bad' },
  error: { label: 'Ошибка источника', tone: 'bad' },
}

// Неизвестное состояние не маскируется под «в порядке»: показывается как есть и считается требующим внимания.
export const describeSourceState = (state: string): { label: string; tone: SourceTone } =>
  SOURCE_STATE_LABELS[state] ?? { label: `Неизвестное состояние: ${state}`, tone: 'bad' }
