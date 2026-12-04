// Разбор ответов сервера. Чужие данные не доверяются: неверная форма даёт `WireError`, а не «пустой успех».
export class WireError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'WireError'
  }
}

export const record = (value: unknown, what: string): Record<string, unknown> => {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new WireError(`${what}: ожидался объект`)
  return value as Record<string, unknown>
}

export const list = (value: unknown, what: string): unknown[] => {
  if (!Array.isArray(value)) throw new WireError(`${what}: ожидался список`)
  return value
}

export const text = (value: unknown): string | null => (typeof value === 'string' ? value : null)

export const requiredText = (value: unknown, what: string): string => {
  if (typeof value !== 'string' || value === '') throw new WireError(`${what}: ожидалась строка`)
  return value
}

export const integer = (value: unknown): number | null =>
  typeof value === 'number' && Number.isInteger(value) ? value : null

export const requiredInteger = (value: unknown, what: string): number => {
  const result = integer(value)
  if (result === null) throw new WireError(`${what}: ожидалось целое число`)
  return result
}

export const flag = (value: unknown): boolean | null => (typeof value === 'boolean' ? value : null)

export const optionalRecord = (value: unknown): Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
