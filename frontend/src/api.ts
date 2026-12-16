// Types mirror backend/app/models.py. Keep them in sync by hand for now.

export interface Interface {
  type: string
  count: number
}

export interface PowerInput {
  name: string
  min_v: number
  max_v: number
}

export interface Part {
  id: string
  name: string
  manufacturer: string
  mpn: string
  category: string
  price_usd: number
  url: string
  description: string
  specs: {
    power_inputs: PowerInput[]
    logic_level: string
    current_typical_ma: number | null
    current_peak_ma: number | null
    interfaces_provided: Interface[]
    interfaces_required: Interface[]
  }
}

export interface BOMLine {
  part_id: string
  quantity: number
  subsystem: string
  reason: string
}

export interface PowerConnection {
  source: string
  source_output: string
  load: string
  load_input: string
  quantity: number | null
  source_unit: number | null
}

export interface SignalConnection {
  provider: string
  consumer: string
  interface: string
  quantity: number | null
}

export interface OutputSetting {
  part_id: string
  output: string
  voltage: number
  unit: number | null
}

export interface Issue {
  check: string
  severity: 'error' | 'warning'
  message: string
}

export interface Design {
  project: string
  subsystems: { name: string; purpose: string }[]
  bom_lines: BOMLine[]
  power_connections: PowerConnection[]
  signal_connections: SignalConnection[]
  output_settings: OutputSetting[]
  notes: string[]
  warnings: Issue[]
  total_cost_usd: number // catalog parts only
  budget_usd: number | null // the budget it was checked against, if any
}

export interface RunStats {
  model: string
  iterations: number
  tool_calls: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  rejected_submissions: number
  verification_rounds: number
}

export interface PartQuantity {
  part_id: string
  quantity: number
}

export interface Infeasibility {
  reason: 'over_budget' | 'not_in_catalog'
  explanation: string
  minimum_parts: PartQuantity[]
  minimum_cost_usd: number | null
  budget_usd: number | null
  missing: string[]
}

// Exactly one of design and infeasible is set.
export interface DesignResult {
  design: Design | null
  infeasible: Infeasibility | null
  stats: RunStats
}

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`/api${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers },
  })
  if (!resp.ok) {
    let detail = resp.statusText
    try {
      const body: unknown = await resp.json()
      if (body && typeof body === 'object' && 'detail' in body) {
        detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
      }
    } catch {
      // response had no JSON body; keep statusText
    }
    throw new ApiError(resp.status, detail)
  }
  return (await resp.json()) as T
}

export const api = {
  listParts: () => request<Part[]>('/parts'),
  createDesign: (prompt: string) =>
    request<DesignResult>('/designs', { method: 'POST', body: JSON.stringify({ prompt }) }),
}
