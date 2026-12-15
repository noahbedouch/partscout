import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import type { DesignResult, Part } from './api'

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

  it('submits a project and renders the returned parts list', async () => {
    const result: DesignResult = {
      design: {
        project: 'a robot arm',
        subsystems: [{ name: 'actuation', purpose: 'moves the joints' }],
        bom_lines: [
          { part_id: 'towerpro-sg90', quantity: 4, subsystem: 'actuation', reason: 'cheap and light' },
        ],
        power_connections: [
          {
            source: 'some-regulator',
            source_output: 'VOUT',
            load: 'towerpro-sg90',
            load_input: 'V+',
            quantity: null,
            source_unit: 2,
          },
        ],
        signal_connections: [],
        notes: ['Power servos from a separate 5V supply.'],
        warnings: [{ check: 'i2c_address', severity: 'warning', message: 'Two sensors share 0x29' }],
        total_cost_usd: 12,
      },
      stats: {
        model: 'claude-haiku-5-5',
        iterations: 3,
        tool_calls: 4,
        input_tokens: 1000,
        output_tokens: 200,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        rejected_submissions: 1,
        verification_rounds: 2,
      },
    }
    mockFetch((url) => (url.endsWith('/designs') ? json(result) : json([servo])))
    render(<App />)
    await screen.findByText('Catalog (1 parts)')
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('What are you building?'), 'a robot arm with four joints')
    await user.click(screen.getByRole('button', { name: 'Design it' }))

    expect(await screen.findByText('Parts list')).toBeInTheDocument()
    expect(screen.getByText('cheap and light')).toBeInTheDocument()
    expect(screen.getByText('Total: $12.00')).toBeInTheDocument()
    expect(screen.getByText('Power servos from a separate 5V supply.')).toBeInTheDocument()
    expect(screen.getByText(/3 model calls/)).toBeInTheDocument()
    expect(screen.getByText(/Passed verification/)).toHaveTextContent('after 1 revision')
    expect(screen.getByText('Two sensors share 0x29')).toBeInTheDocument()
    // Wiring uses catalog names where known, ids otherwise.
    expect(screen.getByText(/some-regulator #2 \(VOUT\)/)).toHaveTextContent(
      'TowerPro SG90 Micro Servo (V+)',
    )
  })

  it('shows the error message when the design request fails', async () => {
    mockFetch((url) =>
      url.endsWith('/designs')
        ? json({ detail: 'Anthropic API key is missing or invalid; check .env' }, 503)
        : json([servo]),
    )
    render(<App />)
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('What are you building?'), 'a robot car that avoids walls')
    await user.click(screen.getByRole('button', { name: 'Design it' }))
    await waitFor(() => {
      expect(screen.getByText(/API key is missing/)).toBeInTheDocument()
    })
  })
})
