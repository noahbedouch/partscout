import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { api, type DesignResult, type Infeasibility, type Part, type RunStats } from './api'
import { EXAMPLE_PARTS, EXAMPLES, type Example } from './examples'

const EXAMPLE = 'A quadruped robot that walks and avoids obstacles, under $250'
// Matches the verifier's ESTIMATE_MARGIN: a peak above this share of an estimated limit
// is flagged as close to it.
const ESTIMATE_MARGIN = 0.8

function formatUsd(n: number): string {
  return `$${n.toFixed(2)}`
}

function formatAmps(ma: number): string {
  return ma >= 1000 ? `${(ma / 1000).toFixed(2)}A` : `${Math.round(ma)}mA`
}

function powerSummary(part: Part): string {
  const input = part.specs.power_inputs[0]
  if (!input) return '—'
  return input.min_v === input.max_v ? `${input.min_v}V` : `${input.min_v}–${input.max_v}V`
}

function StatsLine({ stats }: { stats: RunStats }) {
  const tokens =
    stats.input_tokens + stats.cache_read_tokens + stats.cache_write_tokens + stats.output_tokens
  return (
    <p className="stats">
      {stats.model} · {stats.iterations} model calls · {stats.tool_calls} tool calls ·{' '}
      {stats.power_checks
        ? `${stats.power_checks} power check${stats.power_checks === 1 ? '' : 's'} · `
        : ''}
      {tokens.toLocaleString()} tokens
    </p>
  )
}

function InfeasibleReport({
  report,
  name,
}: {
  report: Infeasibility
  name: (id: string) => string
}) {
  return (
    <div className="design">
      <h2>Can't build this from the catalog</h2>
      <p>{report.explanation}</p>
      {report.reason === 'over_budget' ? (
        <>
          <ul className="notes">
            {report.minimum_parts.map((p) => (
              <li key={p.part_id}>
                {p.quantity}× {name(p.part_id)}
              </li>
            ))}
          </ul>
          <p className="verified">
            ✓ Checked: these parts cost {formatUsd(report.minimum_cost_usd ?? 0)} at catalog
            prices, over your {formatUsd(report.budget_usd ?? 0)} budget.
          </p>
          <p className="stats">
            The price is checked; that the project needs these parts is the agent's judgment.
          </p>
        </>
      ) : (
        <>
          <h3>Not in the catalog</h3>
          <ul className="notes">
            {report.missing.map((m) => (
              <li key={m}>{m}</li>
            ))}
          </ul>
          <p className="stats">
            Not verified: a catalog keyword search found no match, but the agent's conclusion
            that nothing in the catalog would do can't be proven by code.
          </p>
        </>
      )}
    </div>
  )
}

export default function App() {
  const [prompt, setPrompt] = useState('')
  const [result, setResult] = useState<DesignResult | null>(null)
  const [designError, setDesignError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  // The saved example on show, if the result came from one rather than a live run.
  const [example, setExample] = useState<Example | null>(null)

  const [parts, setParts] = useState<Part[]>([])
  const [partsError, setPartsError] = useState<string | null>(null)
  const [category, setCategory] = useState('all')
  // The hosted API sleeps when idle; say so if the catalog takes a while to arrive.
  const [slow, setSlow] = useState(false)

  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), 4000)
    api
      .listParts()
      .then(setParts, (err: unknown) => {
        setPartsError(err instanceof Error ? err.message : String(err))
      })
      .finally(() => clearTimeout(timer))
    return () => clearTimeout(timer)
  }, [])

  // Example parts first, so saved examples render before the catalog loads.
  const partsById = useMemo(
    () => new Map([...EXAMPLE_PARTS, ...parts].map((p) => [p.id, p])),
    [parts],
  )
  const categories = useMemo(() => [...new Set(parts.map((p) => p.category))].sort(), [parts])
  const shownParts = category === 'all' ? parts : parts.filter((p) => p.category === category)
  const design = result?.design ?? null
  const infeasible = result?.infeasible ?? null
  const name = (id: string) => partsById.get(id)?.name ?? id
  // Loads whose units are split across several supplies on the same input (e.g. 6 + 6
  // servos on V+). A part with two separate inputs (logic and motor) isn't split.
  const splitLoads = [
    ...new Set(
      (design?.power_steps ?? [])
        .flatMap((s) => s.loads.map((l) => `${l.part_id}\u0000${l.input}`))
        .filter((key, i, all) => all.indexOf(key) !== i)
        .map((key) => key.split('\u0000')[0]),
    ),
  ]

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setSubmitting(true)
    setResult(null)
    setExample(null)
    setDesignError(null)
    try {
      setResult(await api.createDesign(prompt))
    } catch (err) {
      setDesignError(err instanceof Error ? err.message : String(err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <main className="page">
      <header className="header">
        <img src="/icon.svg" alt="" width={40} height={40} />
        <div>
          <h1>PartScout</h1>
          <p className="tagline">Describe a hardware project. Get a parts list you can trust.</p>
        </div>
      </header>

      <section className="card">
        <form onSubmit={onSubmit}>
          <label htmlFor="prompt">What are you building?</label>
          <textarea
            id="prompt"
            rows={4}
            placeholder={EXAMPLE}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
          />
          <div className="actions">
            <button type="submit" disabled={submitting || prompt.trim().length < 10}>
              {submitting ? 'Designing… (this can take a minute)' : 'Design it'}
            </button>
            {!prompt && (
              <button type="button" className="link" onClick={() => setPrompt(EXAMPLE)}>
                Use example
              </button>
            )}
          </div>
        </form>
        <div className="examples">
          <span className="stats">Or open a saved example (free, from a real run):</span>
          {EXAMPLES.map((ex) => (
            <button
              key={ex.id}
              type="button"
              className={example?.id === ex.id ? 'chip active' : 'chip'}
              disabled={submitting}
              onClick={() => {
                setPrompt(ex.prompt)
                setResult(ex.result)
                setExample(ex)
                setDesignError(null)
              }}
            >
              {ex.label}
            </button>
          ))}
        </div>
        {example && (
          <p className="stats">
            Saved result for this prompt from an eval run on {example.result.stats.model}. Edit
            the text and press Design it to run the agent live.
          </p>
        )}
        {designError && <p className="notice">{designError}</p>}
        {result && design && (
          <div className="design">
            <h2>Parts list</h2>
            <ul className="subsystems">
              {design.subsystems.map((s) => (
                <li key={s.name}>
                  <strong>{s.name}</strong>: {s.purpose}
                </li>
              ))}
            </ul>
            <table className="stack">
              <thead>
                <tr>
                  <th>Part</th>
                  <th>Qty</th>
                  <th>Subsystem</th>
                  <th>Why</th>
                  <th className="num">Cost</th>
                </tr>
              </thead>
              <tbody>
                {design.bom_lines.map((line) => {
                  const part = partsById.get(line.part_id)
                  return (
                    <tr key={line.part_id}>
                      <td className="part">
                        {part ? (
                          <a href={part.url} target="_blank" rel="noreferrer">
                            {part.name}
                          </a>
                        ) : (
                          line.part_id
                        )}
                      </td>
                      <td className="meta" data-label="Qty">
                        {line.quantity}
                      </td>
                      <td className="meta">{line.subsystem}</td>
                      <td className="why">{line.reason}</td>
                      <td className="num">
                        {part ? formatUsd(part.price_usd * line.quantity) : '—'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            <p className="total">Catalog parts total: {formatUsd(design.total_cost_usd)}</p>
            <p className="stats">
              Not included: anything the notes say to buy elsewhere, like wire, a chassis, or
              a charger. If you don't already have those, your build may cost more.
            </p>
            <p className="verified">
              ✓ Passed verification: power, voltages, interfaces, and logic levels checked
              against catalog specs
              {design.budget_usd !== null &&
                `; catalog parts within your ${formatUsd(design.budget_usd)} budget`}
              {result.stats.rejected_submissions > 0 &&
                ` (after ${result.stats.rejected_submissions} revision${
                  result.stats.rejected_submissions === 1 ? '' : 's'
                })`}
            </p>
            {design.output_settings.length > 0 && (
              <>
                <h3>Before you power up</h3>
                <ul className="notes">
                  {design.output_settings.map((s) => (
                    <li key={`${s.part_id}-${s.output}-${s.unit ?? 'all'}`}>
                      Set {name(s.part_id)}
                      {s.unit ? ` #${s.unit}` : ''} ({s.output}) to <strong>{s.voltage}V</strong>{' '}
                      with a multimeter before connecting anything to it. This is the voltage
                      the checks used.
                    </li>
                  ))}
                </ul>
              </>
            )}
            {design.warnings.length > 0 && (
              <>
                <h3>Warnings</h3>
                <ul className="warnings">
                  {design.warnings.map((w) => (
                    <li key={w.message}>{w.message}</li>
                  ))}
                </ul>
              </>
            )}
            {design.power_steps.length > 0 && (
              <>
                <h3>Power wiring</h3>
                <p className="stats">
                  Generated from the checked design: each supply feeds only the parts listed
                  under it.
                  {design.power_steps.some((s) => s.source_unit !== null) &&
                    ' Numbered supplies are separate: never connect their outputs together.'}
                </p>
                <ul className="wiring">
                  {design.power_steps.map((s) => (
                    <li key={`${s.source}-${s.source_output}-${s.source_unit ?? 1}`}>
                      <span className="tag">power</span>{' '}
                      <strong>
                        {name(s.source)}
                        {s.source_unit !== null ? ` #${s.source_unit}` : ''}
                      </strong>{' '}
                      ({s.source_output}, {s.voltage}) feeds{' '}
                      {s.loads
                        .map((l) => `${l.quantity > 1 ? `${l.quantity}× ` : ''}${name(l.part_id)} (${l.input})`)
                        .join(', ')}
                      . Peak {formatAmps(s.peak_ma)} of {formatAmps(s.max_ma)}
                      {s.max_estimated ? ' (estimated limit, not a rating)' : ''}.
                      {s.max_estimated && s.peak_ma > ESTIMATE_MARGIN * s.max_ma
                        ? ' Close to that estimate: consider splitting the load.'
                        : ''}
                    </li>
                  ))}
                </ul>
                {splitLoads.length > 0 && (
                  <p className="notice">
                    {splitLoads.map(name).join(', ')}{' '}
                    {splitLoads.length === 1 ? 'is' : 'are'} split across supplies. Wire each
                    group only to the supply listed for it. A group listed under a board's header
                    rail plugs into that board; the others must stay off it.
                  </p>
                )}
              </>
            )}
            {design.signal_connections.length > 0 && (
              <>
                <h3>Signal wiring</h3>
                <p className="stats">
                  As the agent declared it. Interfaces and pin counts are checked, but signals
                  routed through a level shifter aren't; see the warnings.
                </p>
                <ul className="wiring">
                  {design.signal_connections.map((c) => {
                    // No quantity means every unit of the consumer on the BOM.
                    const units =
                      c.quantity ??
                      design.bom_lines
                        .filter((line) => line.part_id === c.consumer)
                        .reduce((sum, line) => sum + line.quantity, 0)
                    return (
                      <li key={`s-${c.provider}-${c.consumer}-${c.interface}`}>
                        <span className="tag">{c.interface}</span> {name(c.provider)} →{' '}
                        {units > 1 || c.quantity ? `${units}× ` : ''}
                        {name(c.consumer)}
                      </li>
                    )
                  })}
                </ul>
              </>
            )}
            {design.notes.length > 0 && (
              <>
                <h3>Agent notes</h3>
                <p className="stats">
                  Written by the model and not checked. Where they disagree with the power
                  wiring above, follow the power wiring.
                </p>
                <ul className="notes">
                  {design.notes.map((n) => (
                    <li key={n}>{n}</li>
                  ))}
                </ul>
              </>
            )}
            <StatsLine stats={result.stats} />
          </div>
        )}
        {result && infeasible && (
          <>
            <InfeasibleReport report={infeasible} name={name} />
            <StatsLine stats={result.stats} />
          </>
        )}
      </section>

      <section className="card">
        <div className="catalog-head">
          <h2>Catalog ({shownParts.length} parts)</h2>
          <select
            aria-label="Filter by category"
            value={category}
            onChange={(e) => setCategory(e.target.value)}
          >
            <option value="all">All categories</option>
            {categories.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        </div>
        {partsError && <p className="notice">Could not load the catalog: {partsError}</p>}
        {slow && !partsError && parts.length === 0 && (
          <p className="notice">
            Waking up the API: the free host sleeps when idle, so this can take up to a
            minute. The saved examples above work in the meantime.
          </p>
        )}
        <div className="table-wrap">
          <table className="stack">
            <thead>
              <tr>
                <th>Part</th>
                <th>Category</th>
                <th>Power</th>
                <th>Logic</th>
                <th className="num">Price</th>
              </tr>
            </thead>
            <tbody>
              {shownParts.map((p) => (
                <tr key={p.id}>
                  <td className="part">
                    <a href={p.url} target="_blank" rel="noreferrer" title={p.description}>
                      {p.name}
                    </a>
                  </td>
                  <td className="meta">{p.category}</td>
                  <td className="meta" data-label="Power">
                    {powerSummary(p)}
                  </td>
                  <td className="meta" data-label="Logic">
                    {p.specs.logic_level}
                  </td>
                  <td className="num">{formatUsd(p.price_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </main>
  )
}
