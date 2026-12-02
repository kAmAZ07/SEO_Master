import { useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import api from '../api/axiosConfig'
import { getApiErrorMessage } from '../api/authAPI'
import Card from '../components/ui/Card'
import Button from '../components/ui/Button'
import Input from '../components/ui/Input'
import Loader from '../components/ui/Loader'

interface OutboundLinkRecord {
  id: string
  pageUrl: string
  href: string
  type: 'dofollow' | 'nofollow' | string
  anchorText?: string
}

interface OutboundScan {
  pageUrl: string
  fetchedAt: string
  limit: number
  truncated: boolean
  items: OutboundLinkRecord[]
}

const OutboundLinks = () => {
  const [searchParams] = useSearchParams()
  const projectId = searchParams.get('project') || undefined

  const [url, setUrl] = useState('')
  const [scan, setScan] = useState<OutboundScan | null>(null)
  const [filterType, setFilterType] = useState<'all' | 'dofollow' | 'nofollow'>('all')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const handleAnalyze = async (event: React.FormEvent) => {
    event.preventDefault()
    setLoading(true)
    setError('')

    try {
      const response = await api.post('/outbound-links/analyze', { url, projectId })
      setScan(response.data)
    } catch (requestError) {
      setError(getApiErrorMessage(requestError, 'Не удалось проанализировать исходящие ссылки для этого URL.'))
    } finally {
      setLoading(false)
    }
  }

  const links = useMemo(() => scan?.items ?? [], [scan])
  const filteredLinks = useMemo(() => (filterType === 'all' ? links : links.filter((item) => item.type === filterType)), [links, filterType])

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-bold text-gray-900">Исходящие ссылки</h1>
        <p className="mt-1 text-gray-600">
          Аудит внешних ссылок, которые стоят на выбранной странице. Это не обратные (входящие) ссылки: источник входящих ссылок не подключён,
          поэтому данных о них нет.
        </p>
      </div>

      {error && <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}

      <Card className="p-6">
        <h2 className="text-xl font-semibold text-gray-900">Сканирование страницы</h2>
        <form onSubmit={handleAnalyze} className="mt-4 flex flex-col gap-3 md:flex-row">
          <Input
            type="url"
            value={url}
            onChange={(event) => setUrl(event.target.value)}
            placeholder="https://example.com"
            className="flex-1"
            required
          />
          <Button type="submit" disabled={loading || !url.trim()}>
            {loading ? 'Анализируем...' : 'Сканировать ссылки'}
          </Button>
        </form>
      </Card>

      {loading && <Loader />}

      <Card className="p-6">
        <div className="mb-6 flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
          <div>
            <h2 className="text-xl font-semibold text-gray-900">Найденные исходящие ссылки</h2>
            <p className="mt-1 text-sm text-gray-600">Фильтры позволяют быстро отделить dofollow- от nofollow-ссылок.</p>
          </div>
          <div className="flex flex-wrap gap-2">
            {(['all', 'dofollow', 'nofollow'] as const).map((type) => (
              <button
                key={type}
                type="button"
                onClick={() => setFilterType(type)}
                className={`rounded-lg px-4 py-2 text-sm font-medium transition-colors ${
                  filterType === type ? 'bg-blue-600 text-white' : 'bg-gray-100 text-gray-700 hover:bg-gray-200'
                }`}
              >
                {type === 'all' ? 'Все ссылки' : type}
              </button>
            ))}
          </div>
        </div>

        {scan?.truncated && (
          <div className="mb-4 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            Показаны первые {scan.limit} внешних ссылок, на странице их больше.
          </div>
        )}

        {filteredLinks.length ? (
          <div className="space-y-3">
            {filteredLinks.map((item) => (
              <div key={item.id} className="rounded-lg border border-gray-200 p-4">
                <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
                  <div className="space-y-2">
                    <a href={item.href} target="_blank" rel="noreferrer" className="font-medium text-blue-600 hover:text-blue-700">
                      {item.href}
                    </a>
                    <p className="text-sm text-gray-600">Стоит на странице: {item.pageUrl}</p>
                    <p className="text-sm text-gray-600">Анкор: {item.anchorText || 'Не указан'}</p>
                  </div>
                  <div className="rounded-lg bg-gray-50 px-4 py-3 text-center text-sm">
                    <p className="text-xs uppercase tracking-wide text-gray-400">Тип</p>
                    <p className="mt-2 font-semibold text-gray-900">{item.type}</p>
                  </div>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-sm text-gray-500">{scan ? 'Внешних ссылок на странице не найдено.' : 'Введите URL страницы и запустите сканирование.'}</p>
        )}
        {scan && <p className="mt-4 text-xs text-gray-400">Страница загружена: {new Date(scan.fetchedAt).toLocaleString('ru-RU')}</p>}
      </Card>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <Card className="p-4 text-center">
          <p className="text-xs uppercase tracking-wide text-gray-400">Всего ссылок</p>
          <p className="mt-2 text-3xl font-bold text-gray-900">{links.length}</p>
        </Card>
        <Card className="p-4 text-center">
          <p className="text-xs uppercase tracking-wide text-gray-400">Dofollow</p>
          <p className="mt-2 text-3xl font-bold text-gray-900">{links.filter((item) => item.type === 'dofollow').length}</p>
        </Card>
        <Card className="p-4 text-center">
          <p className="text-xs uppercase tracking-wide text-gray-400">Nofollow</p>
          <p className="mt-2 text-3xl font-bold text-gray-900">{links.filter((item) => item.type === 'nofollow').length}</p>
        </Card>
      </div>
    </div>
  )
}

export default OutboundLinks
