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
        signal_connections: [
          // No quantity: every unit on the BOM, shown as 4x.
          { provider: 'some-driver', consumer: 'towerpro-sg90', interface: 'pwm', quantity: null },
        ],
        output_settings: [
          { part_id: 'lm2596-buck-module', output: 'OUT+ (adjustable)', voltage: 5, unit: null },
        ],
        notes: ['Power servos from a separate 5V supply.'],
        warnings: [{ check: 'i2c_address', severity: 'warning', message: 'Two sensors share 0x29' }],
        power_steps: [
          {
            source: 'some-regulator',
            source_output: 'VOUT',
            source_unit: 2,
            voltage: '5V',
            loads: [{ part_id: 'towerpro-sg90', input: 'V+', quantity: 4 }],
            peak_ma: 2600,
            max_ma: 5500,
            max_estimated: false,
          },
          {
            source: 'some-regulator',
            source_output: 'VOUT',
            source_unit: 1,
            voltage: '5V',
            loads: [
              { part_id: 'towerpro-sg90', input: 'V+', quantity: 2 },
              // One driver, two different inputs on two supplies: not a split.
              { part_id: 'pololu-a4988', input: 'VMOT', quantity: 1 },
            ],
            peak_ma: 1300,
            max_ma: 1500,
            max_estimated: true,
          },
          {
            source: 'some-board',
            source_output: '3V3',
            source_unit: null,
            voltage: '3.3V',
            loads: [{ part_id: 'pololu-a4988', input: 'VDD', quantity: 1 }],
            peak_ma: 8,
            max_ma: 300,
            max_estimated: false,
          },
        ],
        total_cost_usd: 12,
        budget_usd: 50,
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
      infeasible: null,
    }
    mockFetch((url) => (url.endsWith('/designs') ? json(result) : json([servo])))
    render(<App />)
    await screen.findByText('Catalog (1 parts)')
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('What are you building?'), 'a robot arm with four joints')
    await user.click(screen.getByRole('button', { name: 'Design it' }))

    expect(await screen.findByText('Parts list')).toBeInTheDocument()
    expect(screen.getByText('cheap and light')).toBeInTheDocument()
    expect(screen.getByText('Catalog parts total: $12.00')).toBeInTheDocument()
    expect(screen.getByText(/Not included:/)).toBeInTheDocument()
    expect(screen.getByText('Power servos from a separate 5V supply.')).toBeInTheDocument()
    expect(screen.getByText(/3 model calls/)).toBeInTheDocument()
    expect(screen.getByText(/Passed verification/)).toHaveTextContent('after 1 revision')
    expect(screen.getByText(/Passed verification/)).toHaveTextContent(
      'catalog parts within your $50.00 budget',
    )
    expect(screen.getByText('Two sensors share 0x29')).toBeInTheDocument()
    // Power wiring comes from the generated steps, with catalog names where known.
    const step = screen.getByText(/feeds 4×/)
    expect(step).toHaveTextContent('some-regulator #2 (VOUT, 5V) feeds 4× TowerPro SG90 Micro Servo (V+)')
    expect(step).toHaveTextContent('Peak 2.60A of 5.50A.')
    expect(screen.getByText(/feeds 2×/)).toHaveTextContent('(estimated limit, not a rating)')
    // 1.30A of an estimated 1.50A is over the margin; 2.60A of a rated 5.50A isn't flagged.
    expect(screen.getByText(/feeds 2×/)).toHaveTextContent('Close to that estimate')
    expect(step).not.toHaveTextContent('Close to that estimate')
    expect(screen.getByText(/never connect their outputs together/)).toBeInTheDocument()
    expect(screen.getByText(/split across supplies/)).toHaveTextContent(
      /^TowerPro SG90 Micro Servo is split across supplies/,
    )
    expect(screen.getByText(/split across supplies/)).toHaveTextContent('only to the supply listed')
    expect(screen.getByText(/not checked/)).toHaveTextContent('follow the power wiring')
    expect(screen.getByText(/Set lm2596-buck-module/)).toHaveTextContent('to 5V')
    expect(screen.getByText(/some-driver →/)).toHaveTextContent(
      'pwm some-driver → 4× TowerPro SG90 Micro Servo',
    )
  })

  it('explains an over-budget request instead of showing a parts list', async () => {
    const result: DesignResult = {
      design: null,
      infeasible: {
        reason: 'over_budget',
        explanation: 'Twelve servos cost more than the budget.',
        minimum_parts: [{ part_id: 'towerpro-sg90', quantity: 12 }],
        minimum_cost_usd: 36,
        budget_usd: 20,
        missing: [],
      },
      stats: {
        model: 'claude-haiku-5-5',
        iterations: 2,
        tool_calls: 3,
        input_tokens: 100,
        output_tokens: 50,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        rejected_submissions: 0,
        verification_rounds: 0,
      },
    }
    mockFetch((url) => (url.endsWith('/designs') ? json(result) : json([servo])))
    render(<App />)
    await screen.findByText('Catalog (1 parts)')
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('What are you building?'), 'twelve servos for $20')
    await user.click(screen.getByRole('button', { name: 'Design it' }))

    expect(await screen.findByText("Can't build this from the catalog")).toBeInTheDocument()
    expect(screen.getByText(/12× TowerPro SG90 Micro Servo/)).toBeInTheDocument()
    expect(screen.getByText(/Checked:/)).toHaveTextContent('cost $36.00')
    expect(screen.getByText(/agent's judgment/)).toBeInTheDocument()
    expect(screen.queryByText('Parts list')).not.toBeInTheDocument()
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

  it('opens a saved example without calling the design API', async () => {
    const calls: string[] = []
    mockFetch((url) => {
      calls.push(url)
      return json([])
    })
    render(<App />)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: '4-servo robot arm' }))

    expect(screen.getByText('Parts list')).toBeInTheDocument()
    expect(screen.getByText(/Saved result for this prompt/)).toBeInTheDocument()
    // Part names come from the bundled example parts, even with an empty catalog.
    expect(screen.getAllByText('TowerPro MG996R High-Torque Servo').length).toBeGreaterThan(0)
    const box = screen.getByLabelText<HTMLTextAreaElement>('What are you building?')
    expect(box.value).toContain('MG996R')
    await user.click(screen.getByRole('button', { name: 'Missing part' }))
    expect(screen.getByText("Can't build this from the catalog")).toBeInTheDocument()
    expect(calls.some((u) => u.endsWith('/designs'))).toBe(false)
  })
})
