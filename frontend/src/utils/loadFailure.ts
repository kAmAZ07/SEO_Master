import axios from 'axios'
import { WireError } from '../api/wire'
import { parseApiError } from './apiError'

// Разные причины неудачной загрузки показываются разными текстами (ТЗ §14.4): отмена, таймаут, нет связи,
// нет доступа, не найдено, лимит, сбой сервиса, неожиданный ответ.
export type FailureKind = 'timeout' | 'network' | 'forbidden' | 'not_found' | 'rate_limited' | 'conflict' | 'invalid' | 'server' | 'contract' | 'unknown'

export interface LoadFailure {
  kind: FailureKind
  text: string
  code?: string
  retryAfter?: number
}

export type CodeTexts = Record<string, string>

export const isAbort = (error: unknown): boolean =>
  axios.isCancel(error) || (error instanceof Error && (error.name === 'CanceledError' || error.name === 'AbortError'))

// `subject` вставляется в общие тексты («Не удалось загрузить {subject}»). `codes` переопределяет текст по коду ошибки сервера.
export const describeFailure = (error: unknown, subject: string, codes: CodeTexts = {}): LoadFailure => {
  if (error instanceof WireError) {
    return { kind: 'contract', text: `Сервер вернул ${subject} в неожиданном виде. Данные не показаны, чтобы не ввести в заблуждение.` }
  }
  const parsed = parseApiError(error)
  const code = parsed.message ?? parsed.code
  const withCode = <T extends LoadFailure>(failure: T): T => (code && codes[code] ? { ...failure, code, text: codes[code] } : { ...failure, code })

  if (axios.isAxiosError(error) && !error.response) {
    return error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT'
      ? { kind: 'timeout', text: 'Сервер не ответил вовремя. Попробуйте ещё раз.' }
      : { kind: 'network', text: 'Нет связи с сервером. Проверьте подключение и повторите.' }
  }
  switch (parsed.status) {
    case 403:
      return withCode({ kind: 'forbidden', text: 'Недостаточно прав для этого действия в проекте.' })
    case 404:
      return withCode({ kind: 'not_found', text: `Не найдено или недоступно: ${subject}.` })
    case 409:
      return withCode({ kind: 'conflict', text: 'Запрошенные данные нельзя показать в этом виде.' })
    case 400:
    case 422:
      return withCode({ kind: 'invalid', text: 'Запрос отклонён: проверьте введённые данные.' })
    case 429:
      return withCode({ kind: 'rate_limited', text: 'Слишком много запросов. Подождите и повторите.', retryAfter: parsed.retryAfter })
    default:
      if (parsed.status !== undefined && parsed.status >= 500) {
        return withCode({ kind: 'server', text: 'Сервис временно недоступен. Повторите позже.' })
      }
      return withCode({ kind: 'unknown', text: `Не удалось загрузить ${subject}.` })
  }
}
