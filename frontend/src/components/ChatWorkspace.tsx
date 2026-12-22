import { useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { useEnvironment } from '../environment'
import { Copilot } from './Copilot'
import { Code2, Sparkles } from './Icons'

interface NativeChat {
  address: string
  session_id: string
  pair: string | null
  mcp: boolean
  provider: string
  model: string
}

function NativePanel({ address, environment }: { address: string; environment: string }) {
  const [ticket, setTicket] = useState('')
  const [chat, setChat] = useState<(Omit<NativeChat, 'pair'> & { src: string; paired: boolean }) | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function connect() {
    if (loading) return
    setError('')
    setLoading(true)
    try {
      if (!/^http:\/\/127\.0\.0\.1:\d{1,5}$/.test(address) || address === location.origin)
        throw new Error('Проверьте локальный адрес OpenCode в настройках.')
      const result = await api<NativeChat>('/api/v1/ai/native', {
        method: 'POST', headers: { 'X-AutoDeploy-Native': '1' },
        body: JSON.stringify({ environment, ticket_id: ticket.trim() }),
      })
      const { pair, ...session } = result
      if (session.address !== address) throw new Error('Сервер OpenCode изменился. Откройте чат ещё раз.')
      const url = new URL(address)
      url.searchParams.set('session', session.session_id)
      url.searchParams.set('language', 'ru')
      url.searchParams.set('theme', document.documentElement.dataset.theme || 'dark')
      if (pair) url.hash = 'pair=' + encodeURIComponent(pair)
      setChat({ ...session, src: url.href, paired: !!pair })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Не удалось открыть OpenCode')
    } finally {
      setLoading(false)
    }
  }

  if (!chat) return (
    <form className="native-start" onSubmit={event => { event.preventDefault(); void connect() }}>
      <h2>Чат OpenCode</h2>
      <p>Откроется локальный интерфейс OpenCode с доступом к серверу. Для работы с формами оставайтесь в созданной сессии агента AutoDeploy.</p>
      <div className="native-controls">
        <input aria-label="Номер заявки" placeholder="Номер заявки (необязательно)" value={ticket}
          maxLength={200} disabled={loading} onChange={event => setTicket(event.target.value)} />
        <button className="button primary" disabled={loading}>{loading ? 'Подключение…' : 'Открыть чат'}</button>
      </div>
      {error && <p role="alert">{error}</p>}
    </form>
  )

  return (
    <section className="native-chat">
      <div className="native-controls">
        <strong>AutoDeploy{ticket.trim() && ' · ' + ticket.trim()}</strong>
        <span>При запуске · {chat.provider} / {chat.model}</span>
        {chat.mcp ? <Link className="button secondary small" to="/forms?tab=drafts" target="_blank" rel="noreferrer">Черновики форм ↗</Link>
          : <span>Для черновиков включите AutoDeploy MCP в настройках.</span>}
        <button className="button ghost small" onClick={() => { setChat(null); setTicket('') }}>Новый чат</button>
      </div>
      {!chat.paired && <p>Для внешнего сервера войдите через интерфейс OpenCode.</p>}
      <iframe title="Чат OpenCode" src={chat.src} referrerPolicy="no-referrer"
        sandbox="allow-scripts allow-same-origin allow-forms allow-downloads" />
    </section>
  )
}

export function ChatWorkspace({ address, native }: { address: string; native?: boolean }) {
  const { environment } = useEnvironment()
  const [showNative, setShowNative] = useState(true)
  const [copilotOpened, setCopilotOpened] = useState(false)
  if (!native) return <Copilot />
  return (
    <div className="chat-workspace">
      <div className="native-controls" role="group" aria-label="Интерфейс чата">
        <button className="button secondary small" aria-pressed={showNative} onClick={() => setShowNative(true)}><Code2 /> OpenCode</button>
        <button className="button secondary small" aria-pressed={!showNative} onClick={() => { setCopilotOpened(true); setShowNative(false) }}><Sparkles /> Copilot</button>
      </div>
      {copilotOpened && <div hidden={showNative}><Copilot /></div>}
      <div hidden={!showNative}><NativePanel key={address + ':' + environment} address={address} environment={environment} /></div>
    </div>
  )
}
