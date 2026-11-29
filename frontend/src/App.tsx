/** Dashboard shell: loads endpoints, registers new ones, deletes them. */

import { useCallback, useEffect, useState } from 'react'
import { api } from './api'
import { EndpointForm } from './components/EndpointForm'
import { EndpointList } from './components/EndpointList'
import type { Endpoint, EndpointCreate } from './types'

export default function App() {
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  // Tracked per endpoint rather than as one global flag, so checking one row
  // does not disable the buttons on every other row.
  const [checking, setChecking] = useState<ReadonlySet<number>>(new Set())

  const load = useCallback(async () => {
    try {
      setEndpoints(await api.listEndpoints())
      setError(null)
    } catch (err) {
      setError(
        err instanceof Error
          ? `Could not reach the API: ${err.message}`
          : 'Could not reach the API.',
      )
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  /**
   * Register an endpoint, then reload the list.
   *
   * The error is deliberately not caught here: the form awaits this call and
   * displays the failure next to its own fields, which is where the user is
   * looking.
   */
  async function handleCreate(payload: EndpointCreate) {
    await api.createEndpoint(payload)
    await load()
  }

  /**
   * Run a check immediately and refresh the list.
   *
   * The endpoint id is added to the in-flight set before the request and
   * removed in a finally block, so a failed check cannot leave a row stuck
   * showing progress.
   */
  async function handleCheck(id: number) {
    setChecking((current) => new Set(current).add(id))
    try {
      const result = await api.checkEndpoint(id)
      setError(
        result.result === 'failed'
          ? `Check failed: ${result.error_detail ?? result.error_type}`
          : null,
      )
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not run the check.')
    } finally {
      setChecking((current) => {
        const next = new Set(current)
        next.delete(id)
        return next
      })
    }
  }

  async function handleDelete(id: number) {
    try {
      await api.deleteEndpoint(id)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not delete endpoint.')
    }
  }

  return (
    <div className="app">
      <header>
        <h1>APIWatch</h1>
        <p className="muted">Monitor. Detect. Diagnose.</p>
      </header>

      <main>
        <EndpointForm onSubmit={handleCreate} />

        {error && <p className="card error">{error}</p>}

        {loading ? (
          <p className="card muted">Loading endpoints…</p>
        ) : (
          <EndpointList
            endpoints={endpoints}
            onDelete={handleDelete}
            onCheck={handleCheck}
            checking={checking}
          />
        )}
      </main>
    </div>
  )
}
