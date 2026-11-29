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
          <EndpointList endpoints={endpoints} onDelete={handleDelete} />
        )}
      </main>
    </div>
  )
}
