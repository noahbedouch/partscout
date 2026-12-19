import { useMemo, useState } from 'react'
import type { Part } from './api'
import { formatUsd } from './format'

function powerSummary(part: Part): string {
  const input = part.specs.power_inputs[0]
  if (!input) return '—'
  return input.min_v === input.max_v ? `${input.min_v}V` : `${input.min_v}–${input.max_v}V`
}

export function Catalog({
  parts,
  error,
  slow,
}: {
  parts: Part[]
  error: string | null
  // The request has been pending long enough to say why.
  slow: boolean
}) {
  const [category, setCategory] = useState('all')
  const categories = useMemo(() => [...new Set(parts.map((p) => p.category))].sort(), [parts])
  const shownParts = category === 'all' ? parts : parts.filter((p) => p.category === category)

  return (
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
      {error && <p className="notice">Could not load the catalog: {error}</p>}
      {slow && !error && parts.length === 0 && (
        <p className="notice">
          Waking up the API: the free host sleeps when idle, so this can take up to a minute.
          The saved examples above work in the meantime.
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
  )
}
