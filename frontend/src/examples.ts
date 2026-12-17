// Saved designs from a real eval run, built by `uv run python -m evals.examples <run>`
// in backend/. Bundled into the page so they show without the API, which sleeps when
// idle on the free host, and cost nothing to view.
import data from './examples.json'
import type { DesignResult, Part } from './api'

export interface Example {
  id: string
  label: string
  prompt: string
  result: DesignResult
}

interface ExamplesFile {
  source_run: string
  examples: Example[]
  parts: Part[]
}

const file = data as unknown as ExamplesFile

export const EXAMPLES: Example[] = file.examples
export const EXAMPLE_PARTS: Part[] = file.parts
