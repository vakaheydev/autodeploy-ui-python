import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { ChatWorkspace } from '../components/ChatWorkspace'
import { EnvironmentProvider } from '../environment'

vi.mock('../components/Copilot', () => ({ Copilot: () => <div>Classic chat</div> }))
const address = 'http://127.0.0.1:4096'
function renderChat(native = true) {
  render(<MemoryRouter><EnvironmentProvider><ChatWorkspace native={native} address={address} /></EnvironmentProvider></MemoryRouter>)
}
afterEach(() => vi.unstubAllGlobals())

it('opens a native session only by user action and preserves the iframe across tabs', async () => {
  const fetch = vi.fn(async () => Response.json({ address, session_id: 'ses_test', pair: 'temporary', mcp: true }))
  vi.stubGlobal('fetch', fetch)
  renderChat()
  expect(fetch).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('Номер заявки'), { target: { value: ' INC123 ' } })
  fireEvent.click(screen.getByText('Открыть чат'))
  const frame = await screen.findByTitle('Чат OpenCode')
  expect(fetch).toHaveBeenCalledWith('/api/v1/ai/native', expect.objectContaining({
    method: 'POST', body: expect.stringContaining('"ticket_id":"INC123"'),
  }))
  const url = new URL(frame.getAttribute('src')!)
  expect(url.origin).toBe(address)
  expect(url.searchParams.get('session')).toBe('ses_test')
  expect(url.hash).toBe('#pair=temporary')
  expect(url.search).not.toContain('temporary')
  expect(screen.getByRole('link')).toHaveAttribute('href', '/forms?tab=drafts')
  fireEvent.click(screen.getByText('Copilot'))
  expect(screen.getByText('Classic chat')).toBeVisible()
  fireEvent.click(screen.getByText('OpenCode'))
  expect(screen.getByTitle('Чат OpenCode')).toBe(frame)
  expect(fetch).toHaveBeenCalledTimes(1)
})

it('does not send a pairing code to a stale server address', async () => {
  vi.stubGlobal('fetch', async () => Response.json({ address: 'http://127.0.0.1:7777', pair: 'temporary' }))
  renderChat()
  fireEvent.click(screen.getByText('Открыть чат'))
  expect(await screen.findByRole('alert')).toHaveTextContent('Сервер OpenCode изменился')
  expect(screen.queryByTitle('Чат OpenCode')).toBeNull()
})

it('keeps the existing chat for older versions', () => {
  renderChat(false)
  expect(screen.getByText('Classic chat')).toBeVisible()
  expect(screen.queryByText('Открыть чат')).toBeNull()
})
