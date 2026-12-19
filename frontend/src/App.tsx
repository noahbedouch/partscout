import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { api, type DesignResult, type Part } from './api'
import { Catalog } from './Catalog'
import { EXAMPLE_PARTS, EXAMPLES, type Example } from './examples'
import { errorMessage } from './format'
import { ResultReport } from './ResultReport'

// The textarea's placeholder, and what "Use example" fills in.
const SAMPLE_PROMPT = 'A quadruped robot that walks and avoids obstacles, under $250'
// The backend's DesignRequest rejects shorter prompts (prompt min_length in models.py).
const MIN_PROMPT_LENGTH = 10

export default function App() {
  const [prompt, setPrompt] = useState('')
  const [result, setResult] = useState<DesignResult | null>(null)
  const [designError, setDesignError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  // The saved example on show, if the result came from one rather than a live run.
  const [openExample, setOpenExample] = useState<Example | null>(null)

  const [parts, setParts] = useState<Part[]>([])
  const [partsError, setPartsError] = useState<string | null>(null)
  // The hosted API sleeps when idle; say so if the catalog takes a while to arrive.
  const [slow, setSlow] = useState(false)

  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), 4000)
    api
      .listParts()
      .then(setParts, (err: unknown) => {
        setPartsError(errorMessage(err))
      })
      .finally(() => clearTimeout(timer))
    return () => clearTimeout(timer)
  }, [])

  // Example parts first, so saved examples render before the catalog loads.
  const partsById = useMemo(
    () => new Map([...EXAMPLE_PARTS, ...parts].map((p) => [p.id, p])),
    [parts],
  )

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setSubmitting(true)
    setResult(null)
    setOpenExample(null)
    setDesignError(null)
    try {
      setResult(await api.createDesign(prompt))
    } catch (err) {
      setDesignError(errorMessage(err))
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
            placeholder={SAMPLE_PROMPT}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
          />
          <div className="actions">
            <button
              type="submit"
              disabled={submitting || prompt.trim().length < MIN_PROMPT_LENGTH}
            >
              {submitting ? 'Designing… (this can take a minute)' : 'Design it'}
            </button>
            {!prompt && (
              <button type="button" className="link" onClick={() => setPrompt(SAMPLE_PROMPT)}>
                Use example
              </button>
            )}
          </div>
        </form>
        <div className="examples">
          <span className="caption">Or open a saved example (free, from a real run):</span>
          {EXAMPLES.map((ex) => {
            const open = openExample?.id === ex.id
            return (
              <button
                key={ex.id}
                type="button"
                className={open ? 'chip active' : 'chip'}
                aria-pressed={open}
                disabled={submitting}
                onClick={() => {
                  setPrompt(ex.prompt)
                  setResult(ex.result)
                  setOpenExample(ex)
                  setDesignError(null)
                }}
              >
                {ex.label}
              </button>
            )
          })}
        </div>
        {openExample && (
          <p className="caption">
            Saved result for this prompt from an eval run on {openExample.result.stats.model}.
            Edit the text and press Design it to run the agent live.
          </p>
        )}
        {designError && <p className="notice">{designError}</p>}
        {result && <ResultReport result={result} partsById={partsById} />}
      </section>

      <Catalog parts={parts} error={partsError} slow={slow} />
    </main>
  )
}
