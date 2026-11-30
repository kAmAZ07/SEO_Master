import { describe, expect, it } from 'vitest'

import type { FFScore } from '../types/dashboard'
import { buildFFScoreCsv, formatInputValue } from './ffScoreInputs'

const base: FFScore = {
  total: null, status: 'insufficient_data', formulaVersion: 'ff_score_v1', heuristic: true, legacyEstimated: false,
  freshness: null, familiarity: null, quality: null, timestamp: '2026-11-30T10:00:00Z',
  inputs: [
    { name: 'freshness_days_since_update', value: 12, unit: 'days', availability: 'provided', counted: true, source: 'request', observedAt: null, reason: null },
    { name: 'link_velocity', value: null, unit: 'links_per_period', availability: 'unavailable', counted: false, source: null, observedAt: null, reason: '=HYPERLINK("x")' },
  ],
}

describe('ffScoreInputs', () => {
  it('недоступное значение — «нет данных», а не 0', () => {
    expect(formatInputValue(base.inputs![1])).toBe('нет данных')
    expect(formatInputValue(base.inputs![0])).toBe('12 дн.')
  })

  it('CSV содержит версию формулы, единицы, статус и экранирует формулы', () => {
    const csv = buildFFScoreCsv(base)
    expect(csv).toContain('"ff_score_v1"')
    expect(csv).toContain('"эвристика, не прогноз"')
    expect(csv).toContain('"12","дн."')
    expect(csv).toContain('"нет данных","ссылок за период","нет данных","нет"')
    expect(csv).toContain(`"'=HYPERLINK(""x"")"`)
  })
})
