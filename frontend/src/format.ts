export function formatUsd(n: number): string {
  return `$${n.toFixed(2)}`
}

export function formatAmps(ma: number): string {
  return ma >= 1000 ? `${(ma / 1000).toFixed(2)}A` : `${Math.round(ma)}mA`
}

// The word to use for `count` things: plural(2, 'revision') is 'revisions'.
export function plural(count: number, one: string, many = `${one}s`): string {
  return count === 1 ? one : many
}

export function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}
