import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import type { Part } from './api'

const servo: Part = {
  id: 'towerpro-sg90',
  name: 'TowerPro SG90 Micro Servo',
  manufacturer: 'TowerPro',
  mpn: 'SG90',
  category: 'servo',
  price_usd: 3,
  url: 'https://example.com/sg90',
  description: 'Micro servo',
  specs: {
    power_inputs: [{ name: 'V+', min_v: 4.8, max_v: 6 }],
    logic_level: '3.3V/5V',
    current_typical_ma: 150,
    current_peak_ma: 650,
    interfaces_provided: [],
    interfaces_required: [{ type: 'pwm', count: 1 }],
  },
}

function mockFetch(handler: (url: string, init?: RequestInit) => Response) {
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string, init?: RequestInit) => Promise.resolve(handler(url, init))),
  )
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('App', () => {
  it('shows the catalog from the API', async () => {
    mockFetch(() => json([servo]))
    render(<App />)
    expect(await screen.findByText('TowerPro SG90 Micro Servo')).toBeInTheDocument()
    expect(screen.getByText('4.8–6V')).toBeInTheDocument()
    expect(screen.getByText('Catalog (1 parts)')).toBeInTheDocument()
  })

  it('explains that the agent is not built yet when the API returns 501', async () => {
    mockFetch((url) =>
      url.endsWith('/designs') ? json({ detail: 'agent loop not built yet' }, 501) : json([servo]),
    )
    render(<App />)
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('What are you building?'), 'a robot car that avoids walls')
    await user.click(screen.getByRole('button', { name: 'Design it' }))
    await waitFor(() => {
      expect(screen.getByText(/design agent is not built yet/i)).toBeInTheDocument()
    })
  })
})
