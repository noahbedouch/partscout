import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { api, type DesignResult, type Part } from './api'

const EXAMPLE = 'A quadruped robot that walks and avoids obstacles, under $250'

function formatUsd(n: number): string {
  return `$${n.toFixed(2)}`
}

function powerSummary(part: Part): string {
  const input = part.specs.power_inputs[0]
  if (!input) return '—'
  return input.min_v === input.max_v ? `${input.min_v}V` : `${input.min_v}–${input.max_v}V`
}

export default function App() {
  const [prompt, setPrompt] = useState('')
  const [result, setResult] = useState<DesignResult | null>(null)
  const [designError, setDesignError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  const [parts, setParts] = useState<Part[]>([])
  const [partsError, setPartsError] = useState<string | null>(null)
  const [category, setCategory] = useState('all')

  useEffect(() => {
    api.listParts().then(setParts, (err: unknown) => {
      setPartsError(err instanceof Error ? err.message : String(err))
    })
  }, [])

  const partsById = useMemo(() => new Map(parts.map((p) => [p.id, p])), [parts])
  const categories = useMemo(() => [...new Set(parts.map((p) => p.category))].sort(), [parts])
  const shownParts = category === 'all' ? parts : parts.filter((p) => p.category === category)
  const design = result?.design
  const name = (id: string) => partsById.get(id)?.name ?? id

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setSubmitting(true)
    setResult(null)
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
            <table>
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
                      <td>
                        {part ? (
                          <a href={part.url} target="_blank" rel="noreferrer">
                            {part.name}
                          </a>
                        ) : (
                          line.part_id
                        )}
                      </td>
                      <td>{line.quantity}</td>
                      <td>{line.subsystem}</td>
                      <td>{line.reason}</td>
                      <td className="num">
                        {part ? formatUsd(part.price_usd * line.quantity) : '—'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            <p className="total">Total: {formatUsd(design.total_cost_usd)}</p>
            <p className="verified">
              ✓ Passed verification: power, voltages, interfaces, logic levels, and budget
              checked against catalog specs
              {result.stats.rejected_submissions > 0 &&
                ` (after ${result.stats.rejected_submissions} revision${
                  result.stats.rejected_submissions === 1 ? '' : 's'
                })`}
            </p>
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
            {(design.power_connections.length > 0 || design.signal_connections.length > 0) && (
              <>
                <h3>Wiring</h3>
                <ul className="wiring">
                  {design.power_connections.map((c) => (
                    <li
                      key={`p-${c.source}-${c.source_unit ?? 1}-${c.source_output}-${c.load}-${c.load_input}`}
                    >
                      <span className="tag">power</span> {name(c.source)}
                      {c.source_unit ? ` #${c.source_unit}` : ''} ({c.source_output}) →{' '}
                      {c.quantity ? `${c.quantity}× ` : ''}
                      {name(c.load)} ({c.load_input})
                    </li>
                  ))}
                  {design.signal_connections.map((c) => (
                    <li key={`s-${c.provider}-${c.consumer}-${c.interface}`}>
                      <span className="tag">{c.interface}</span> {name(c.provider)} →{' '}
                      {c.quantity ? `${c.quantity}× ` : ''}
                      {name(c.consumer)}
                    </li>
                  ))}
                </ul>
              </>
            )}
            {design.notes.length > 0 && (
              <>
                <h3>Notes</h3>
                <ul className="notes">
                  {design.notes.map((n) => (
                    <li key={n}>{n}</li>
                  ))}
                </ul>
              </>
            )}
            <p className="stats">
              {result.stats.model} · {result.stats.iterations} model calls ·{' '}
              {result.stats.tool_calls} tool calls ·{' '}
              {(
                result.stats.input_tokens +
                result.stats.cache_read_tokens +
                result.stats.cache_write_tokens +
                result.stats.output_tokens
              ).toLocaleString()}{' '}
              tokens
            </p>
          </div>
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
        <div className="table-wrap">
          <table>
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
                  <td>
                    <a href={p.url} target="_blank" rel="noreferrer" title={p.description}>
                      {p.name}
                    </a>
                  </td>
                  <td>{p.category}</td>
                  <td>{powerSummary(p)}</td>
                  <td>{p.specs.logic_level}</td>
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
