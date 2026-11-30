import type { FFScore } from '../../types/dashboard'
import { describeFFScore } from '../../utils/ffScore'
import { availabilityLabel, downloadFFScoreCsv, formatInputValue, inputLabel } from '../../utils/ffScoreInputs'
import Card from '../ui/Card'

const COMPONENTS: Array<{ key: 'freshness' | 'familiarity' | 'quality'; label: string }> = [
  { key: 'freshness', label: 'Свежесть' },
  { key: 'familiarity', label: 'Известность' },
  { key: 'quality', label: 'Качество' },
]

const formatDate = (value: string | null) => (value ? value.slice(0, 10) : 'не указано')

const formatComponent = (value: number | null) => (value === null ? 'нет данных' : `${Math.round(value)}/100`)

// Карточка FF-Score проекта. Полный балл — эвристика; недоступное значение показывается словами, а не нулём,
// частичная оценка подписана отдельно и не выдаётся за полный балл.
const ProjectFFScore = ({ score }: { score?: FFScore | null }) => {
  const partialScore = typeof score?.partial?.score === 'number' ? Math.round(score.partial.score) : null

  return (
    <Card className="p-6">
      <section aria-labelledby="ffscore-title">
        <h2 id="ffscore-title" className="text-xl font-semibold text-gray-900">FF-Score</h2>
        <p className="mt-3 text-2xl font-bold text-gray-900">{describeFFScore(score)}</p>

        {score && (
          <>
            <dl className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-3">
              {COMPONENTS.map((item) => (
                <div key={item.key} className="rounded-lg bg-gray-50 p-3">
                  <dt className="text-xs uppercase tracking-wide text-gray-500">{item.label}</dt>
                  <dd className="mt-1 text-lg font-semibold text-gray-900">{formatComponent(score[item.key])}</dd>
                </div>
              ))}
            </dl>

            {partialScore !== null && (
              <p className="mt-3 text-sm text-gray-700">
                Частичная оценка по доступным данным: {partialScore}/100. Она не сопоставима с полным баллом.
              </p>
            )}

            {score.inputs && score.inputs.length > 0 && (
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-left text-sm" aria-label="Входы FF-Score">
                  <thead>
                    <tr className="text-xs uppercase tracking-wide text-gray-500">
                      <th className="py-1 pr-3">Вход</th>
                      <th className="py-1 pr-3">Значение</th>
                      <th className="py-1 pr-3">Статус</th>
                      <th className="py-1 pr-3">Источник</th>
                      <th className="py-1">Наблюдение</th>
                    </tr>
                  </thead>
                  <tbody>
                    {score.inputs.map((input) => (
                      <tr key={input.name} className="border-t border-gray-100">
                        <td className="py-1 pr-3 text-gray-900">{inputLabel(input.name)}</td>
                        <td className="py-1 pr-3 text-gray-900">{formatInputValue(input)}</td>
                        <td className="py-1 pr-3 text-gray-700">{availabilityLabel(input.availability)}</td>
                        <td className="py-1 pr-3 text-gray-700">{input.source ?? input.reason ?? 'нет'}</td>
                        <td className="py-1 text-gray-700">{formatDate(input.observedAt)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            <p className="mt-3 text-xs text-gray-500">Версия формулы: {score.formulaVersion || 'не указана'}</p>
            <p className="mt-1 text-xs text-gray-500">Рассчитан: {formatDate(score.timestamp)}</p>
            {score.note && <p className="mt-1 text-xs text-gray-500">{score.note}</p>}
            {score.inputs && score.inputs.length > 0 && (
              <button
                type="button"
                className="mt-3 text-sm text-blue-700 underline"
                onClick={() => downloadFFScoreCsv(score, `ff-score-${score.scoreId ?? 'latest'}.csv`)}
              >
                Скачать CSV
              </button>
            )}
          </>
        )}
      </section>
    </Card>
  )
}

export default ProjectFFScore
