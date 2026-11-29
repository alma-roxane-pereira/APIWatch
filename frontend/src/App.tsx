/**
 * Dashboard shell.
 *
 * Holds the data the panels share and the one id that decides which endpoint
 * is expanded. Each panel receives what it needs and reports what the user
 * did; none of them fetches on its own, so there is a single place where a
 * reload happens and a single place where an error is recorded.
 */

import { useCallback, useEffect, useState } from 'react'
import { api } from './api'
import { EndpointDetail } from './components/EndpointDetail'
import { EndpointForm } from './components/EndpointForm'
import { EndpointList } from './components/EndpointList'
import type { LogFilters } from './components/LogTable'
import { LogTable } from './components/LogTable'
import { Overview } from './components/Overview'
import type {
  Endpoint,
  EndpointAnalytics,
  EndpointCreate,
  MonitoringResult,
  Overview as OverviewData,
} from './types'

const EMPTY_FILTERS: LogFilters = { endpointId: '', result: '', errorType: '' }

export default function App() {
  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [overview, setOverview] = useState<OverviewData | null>(null)
  const [logs, setLogs] = useState<MonitoringResult[]>([])
  const [filters, setFilters] = useState<LogFilters>(EMPTY_FILTERS)
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [analytics, setAnalytics] = useState<EndpointAnalytics | null>(null)

  const [loading, setLoading] = useState(true)
  const [logsLoading, setLogsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Tracked per endpoint rather than as one global flag, so checking one row
  // does not disable the buttons on every other row.
  const [checking, setChecking] = useState<ReadonlySet<number>>(new Set())

  /** Reload the endpoint list and the overview figures together. */
  const load = useCallback(async () => {
    try {
      // Requested in parallel: they are independent, and awaiting them in
      // sequence would make the dashboard as slow as the sum of both.
      const [nextEndpoints, nextOverview] = await Promise.all([
        api.listEndpoints(),
        api.getOverview(),
      ])
      setEndpoints(nextEndpoints)
      setOverview(nextOverview)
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

  const loadLogs = useCallback(async (active: LogFilters) => {
    setLogsLoading(true)
    try {
      setLogs(await api.getLogs(active))
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load the log.')
    } finally {
      setLogsLoading(false)
    }
  }, [])

  const loadAnalytics = useCallback(async (id: number) => {
    try {
      setAnalytics(await api.getEndpointAnalytics(id))
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Could not load analytics.',
      )
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    void loadLogs(filters)
  }, [filters, loadLogs])

  useEffect(() => {
    if (selectedId === null) {
      setAnalytics(null)
      return
    }
    void loadAnalytics(selectedId)
  }, [selectedId, loadAnalytics])

  /** Refresh everything currently on screen. */
  const refreshAll = useCallback(async () => {
    await load()
    await loadLogs(filters)
    if (selectedId !== null) await loadAnalytics(selectedId)
  }, [load, loadLogs, loadAnalytics, filters, selectedId])

  /**
   * Register an endpoint.
   *
   * The error is deliberately not caught: the form awaits this call and shows
   * the failure beside its own fields, which is where the user is looking.
   */
  async function handleCreate(payload: EndpointCreate) {
    await api.createEndpoint(payload)
    await refreshAll()
  }

  async function handleCheck(id: number) {
    setChecking((current) => new Set(current).add(id))
    try {
      const result = await api.checkEndpoint(id)
      setError(
        result.result === 'failed'
          ? `Check failed: ${result.error_detail ?? result.error_type}`
          : null,
      )
      await refreshAll()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not run the check.')
    } finally {
      // Cleared in a finally block so a failed check cannot leave a row stuck
      // showing progress.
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
      if (selectedId === id) setSelectedId(null)
      await refreshAll()
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Could not delete endpoint.',
      )
    }
  }

  return (
    <div className="app">
      <header>
        <div>
          <h1>APIWatch</h1>
          <p className="muted">Monitor. Detect. Diagnose.</p>
        </div>
        <button className="ghost" onClick={() => void refreshAll()}>
          Refresh
        </button>
      </header>

      <main>
        {error && <p className="card error">{error}</p>}

        {overview && <Overview data={overview} />}

        {loading ? (
          <p className="card muted">Loading endpoints…</p>
        ) : (
          <EndpointList
            endpoints={endpoints}
            onDelete={handleDelete}
            onCheck={handleCheck}
            checking={checking}
            selectedId={selectedId}
            onSelect={(id) => setSelectedId(id === selectedId ? null : id)}
          />
        )}

        {analytics && (
          <EndpointDetail
            data={analytics}
            onClose={() => setSelectedId(null)}
          />
        )}

        <EndpointForm onSubmit={handleCreate} />

        <LogTable
          rows={logs}
          endpoints={endpoints}
          filters={filters}
          onFiltersChange={setFilters}
          loading={logsLoading}
        />
      </main>
    </div>
  )
}
