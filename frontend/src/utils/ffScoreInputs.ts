import type { FFScore, FFScoreInput } from '@/types/dashboard'
import { serializeAuditCsv } from './auditCsv'

const INPUT_LABELS: Record<string, string> = {
  freshness_days_since_update: 'Дней с последнего обновления',
  serp_shift: 'Сдвиг в выдаче',
  link_velocity: 'Скорость ссылок',
  semantic_distance: 'Семантическое расстояние',
  keyword_coverage: 'Покрытие ключей',
  eeat_score: 'E-E-A-T (эвристика)',
  cwv_grade: 'Core Web Vitals (LCP, INP, CLS)',
  broken_links_count: 'Битые ссылки',
  schema_errors_count: 'Ошибки разметки',
}

const UNIT_LABELS: Record<string, string> = {
  days: 'дн.',
  positions: 'поз.',
  links_per_period: 'ссылок за период',
  percent: '%',
  score_0_100: 'из 100',
  count: 'шт.',
  grade: 'оценка',
}

const AVAILABILITY_LABELS: Record<string, string> = {
  measured: 'измерено',
  provided: 'передано',
  derived: 'вычислено',
  estimated: 'оценка, не входит в балл',
  proxy: 'прокси, не входит в балл',
  mock: 'тестовое, не входит в балл',
  sample: 'образец, не входит в балл',
  unavailable: 'нет данных',
}

const CSV_HEADER = ['Вход', 'Значение', 'Единица', 'Статус', 'В балле', 'Источник', 'Наблюдение', 'Причина']

export const inputLabel = (name: string): string => INPUT_LABELS[name] ?? name
export const unitLabel = (unit: string | null): string => (unit ? UNIT_LABELS[unit] ?? unit : '')
export const availabilityLabel = (availability: string): string => AVAILABILITY_LABELS[availability] ?? availability

// Значение входа: недоступное — «нет данных», а не 0.
export const formatInputValue = (input: FFScoreInput): string => {
  if (input.availability === 'unavailable' || input.value === null) {
    return 'нет данных'
  }
  const unit = unitLabel(input.unit)
  return unit ? `${input.value} ${unit}` : String(input.value)
}

// CSV повторяет таблицу на экране: первая строка — итог с версией формулы и пометкой «эвристика».
export const buildFFScoreCsv = (score: FFScore): string => {
  const total = [
    'FF-Score',
    score.total === null ? 'нет данных' : String(score.total),
    'из 100',
    score.status,
    '',
    score.formulaVersion,
    score.timestamp,
    score.heuristic ? 'эвристика, не прогноз' : '',
  ]
  const inputs = (score.inputs ?? []).map((input) => [
    inputLabel(input.name),
    input.value === null ? 'нет данных' : String(input.value),
    unitLabel(input.unit),
    availabilityLabel(input.availability),
    input.counted ? 'да' : 'нет',
    input.source ?? '',
    input.observedAt ?? '',
    input.reason ?? '',
  ])
  return serializeAuditCsv([CSV_HEADER, total, ...inputs])
}

export const downloadFFScoreCsv = (score: FFScore, fileName: string): void => {
  const blob = new Blob([buildFFScoreCsv(score)], { type: 'text/csv;charset=utf-8;' })
  const objectUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = fileName
  anchor.click()
  URL.revokeObjectURL(objectUrl)
}
