// Board mutations answer HTTP 200 with {ok: false, error} when they change nothing: the canvas store returns
// "canvas not found" for a delete or archive of a board it does not have (canvas/storage.py, canvas/api.py). Their
// callers must see that as a failure, never as success (W100: a failed delete looked done, and the board "came back").
// The operations endpoint keys each result by its alias: {"canvas_delete": {...}}.
export function unwrapOperationResponse<T>(alias: string, payload: unknown): T {
  if (payload && typeof payload === 'object' && alias in payload) {
    return (payload as Record<string, unknown>)[alias] as T
  }
  return payload as T
}

export const MUTATIONS_REQUIRING_OK: ReadonlySet<string> = new Set(['canvas_delete', 'canvas_archive', 'canvas_set_active'])

export function requireOperationOk<T>(alias: string, result: T): T {
  if (!MUTATIONS_REQUIRING_OK.has(alias)) return result
  if (result && typeof result === 'object' && (result as Record<string, unknown>).ok === false) {
    const error = (result as Record<string, unknown>).error
    throw new Error(error ? String(error) : `${alias} did not apply`)
  }
  return result
}
