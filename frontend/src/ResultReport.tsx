import type { Design, DesignResult, Infeasibility, Part, RunStats } from './api'
import { formatAmps, formatUsd, plural } from './format'

// Matches the verifier's ESTIMATE_MARGIN: a peak above this share of an estimated limit
// is flagged as close to it.
const ESTIMATE_MARGIN = 0.8

type PartName = (id: string) => string

export function ResultReport({
  result,
  partsById,
}: {
  result: DesignResult
  partsById: Map<string, Part>
}) {
  const name = (id: string) => partsById.get(id)?.name ?? id
  return (
    <>
      {result.design ? (
        <DesignReport
          design={result.design}
          stats={result.stats}
          partsById={partsById}
          name={name}
        />
      ) : (
        <InfeasibleReport report={result.infeasible} name={name} />
      )}
      <StatsLine stats={result.stats} />
    </>
  )
}

function DesignReport({
  design,
  stats,
  partsById,
  name,
}: {
  design: Design
  stats: RunStats
  partsById: Map<string, Part>
  name: PartName
}) {
  return (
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
                <td className="num">{part ? formatUsd(part.price_usd * line.quantity) : '—'}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
      <p className="total">Catalog parts total: {formatUsd(design.total_cost_usd)}</p>
      <p className="stats">
        Not included: anything the notes say to buy elsewhere, like wire, a chassis, or a
        charger. If you don't already have those, your build may cost more.
      </p>
      <p className="verified">
        ✓ Passed verification: power, voltages, interfaces, and logic levels checked against
        catalog specs
        {design.budget_usd !== null &&
          `; catalog parts within your ${formatUsd(design.budget_usd)} budget`}
        {stats.rejected_submissions > 0 &&
          ` (after ${stats.rejected_submissions} ${plural(stats.rejected_submissions, 'revision')})`}
      </p>
      {design.output_settings.length > 0 && (
        <>
          <h3>Before you power up</h3>
          <ul className="notes">
            {design.output_settings.map((s) => (
              <li key={`${s.part_id}-${s.output}-${s.unit ?? 'all'}`}>
                Set {name(s.part_id)}
                {s.unit ? ` #${s.unit}` : ''} ({s.output}) to <strong>{s.voltage}V</strong>{' '}
                with a multimeter before connecting anything to it. This is the voltage the
                checks used.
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
      {design.power_steps.length > 0 && <PowerWiring design={design} name={name} />}
      {design.signal_connections.length > 0 && <SignalWiring design={design} name={name} />}
      {design.notes.length > 0 && (
        <>
          <h3>Agent notes</h3>
          <p className="stats">
            Written by the model and not checked. Where they disagree with the power wiring
            above, follow the power wiring.
          </p>
          <ul className="notes">
            {design.notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}

function PowerWiring({ design, name }: { design: Design; name: PartName }) {
  // Loads whose units are split across several supplies on the same input (e.g. 6 + 6
  // servos on V+). A part with two separate inputs (logic and motor) isn't split.
  const splitLoads = [
    ...new Set(
      design.power_steps
        .flatMap((s) => s.loads.map((l) => `${l.part_id}\u0000${l.input}`))
        .filter((key, i, all) => all.indexOf(key) !== i)
        .map((key) => key.split('\u0000')[0]),
    ),
  ]
  return (
    <>
      <h3>Power wiring</h3>
      <p className="stats">
        Generated from the checked design: each supply feeds only the parts listed under it.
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
          {splitLoads.map(name).join(', ')} {plural(splitLoads.length, 'is', 'are')} split
          across supplies. Wire each group only to the supply listed for it. A group listed
          under a board's header rail plugs into that board; the others must stay off it.
        </p>
      )}
    </>
  )
}

function SignalWiring({ design, name }: { design: Design; name: PartName }) {
  return (
    <>
      <h3>Signal wiring</h3>
      <p className="stats">
        As the agent declared it. Interfaces and pin counts are checked, but signals routed
        through a level shifter aren't; see the warnings.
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
  )
}

function InfeasibleReport({ report, name }: { report: Infeasibility; name: PartName }) {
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

function StatsLine({ stats }: { stats: RunStats }) {
  const tokens =
    stats.input_tokens + stats.cache_read_tokens + stats.cache_write_tokens + stats.output_tokens
  return (
    <p className="stats">
      {stats.model} · {stats.iterations} model calls · {stats.tool_calls} tool calls ·{' '}
      {stats.power_checks
        ? `${stats.power_checks} ${plural(stats.power_checks, 'power check')} · `
        : ''}
      {tokens.toLocaleString()} tokens
    </p>
  )
}
