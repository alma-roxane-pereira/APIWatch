/**
 * Dashboard shell.
 *
 * Holds the data the panels share and the one id that decides which endpoint
 * is expanded. Each panel receives what it needs and reports what the user
 * did; none of them fetches on its own, so there is a single place where a
 * reload happens and a single place where an error is recorded.
 */

import { useCallback, useEffect, useState } from 'react'
import { api, setUnauthenticatedHandler, storedToken } from './api'
import { EndpointDetail } from './components/EndpointDetail'
import { EndpointForm } from './components/EndpointForm'
import { DiagnosisPanel } from './components/DiagnosisPanel'
import { EndpointList } from './components/EndpointList'
import { IncidentDetail } from './components/IncidentDetail'
import { IncidentList } from './components/IncidentList'
import { Login } from './components/Login'
import type { LogFilters } from './components/LogTable'
import { LogTable } from './components/LogTable'
import { Overview } from './components/Overview'
import type {
  Diagnosis,
  Endpoint,
  EndpointAnalytics,
  EndpointCreate,
  Incident,
  IncidentDetail as IncidentDetailData,
  IncidentStatus,
  MonitoringResult,
  Overview as OverviewData,
} from './types'

const EMPTY_FILTERS: LogFilters = { endpointId: '', result: '', errorType: '' }

export default function App() {
  // Seeded from storage so a reload does not bounce the operator back to the
  // login form while a valid token is still held. If the token turns out to
  // be expired, the first request fails with a 401 and the handler below
  // clears it, which is one wasted request rather than a login every reload.
  const [signedIn, setSignedIn] = useState(() => storedToken() !== null)

  const [endpoints, setEndpoints] = useState<Endpoint[]>([])
  const [overview, setOverview] = useState<OverviewData | null>(null)
  const [logs, setLogs] = useState<MonitoringResult[]>([])
  const [filters, setFilters] = useState<LogFilters>(EMPTY_FILTERS)
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [analytics, setAnalytics] = useState<EndpointAnalytics | null>(null)
  const [incidents, setIncidents] = useState<Incident[]>([])
  const [selectedIncidentId, setSelectedIncidentId] = useState<number | null>(
    null,
  )
  const [incidentDetail, setIncidentDetail] =
    useState<IncidentDetailData | null>(null)
  // Per incident rather than global, for the same reason as `checking`: acting
  // on one incident must not disable the buttons on the others.
  const [incidentBusy, setIncidentBusy] = useState<ReadonlySet<number>>(
    new Set(),
  )
  const [diagnosis, setDiagnosis] = useState<Diagnosis | null>(null)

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
      const [nextEndpoints, nextOverview, nextIncidents] = await Promise.all([
        api.listEndpoints(),
        api.getOverview(),
        api.listIncidents(),
      ])
      setEndpoints(nextEndpoints)
      setOverview(nextOverview)
      setIncidents(nextIncidents)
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

  const loadIncidentDetail = useCallback(async (id: number) => {
    try {
      // Both are fetched together, and getDiagnosis is the read-only route:
      // it returns whatever is stored and never runs a billed analysis, so
      // expanding an incident costs nothing.
      const [detail, stored] = await Promise.all([
        api.getIncident(id),
        api.getDiagnosis(id),
      ])
      setIncidentDetail(detail)
      setDiagnosis(stored)
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Could not load the incident.',
      )
    }
  }, [])

  useEffect(() => {
    // Registered once. Any request that meets a rejected token clears the
    // dashboard and returns to the login form, rather than leaving stale data
    // on screen under a cascade of errors.
    setUnauthenticatedHandler(() => {
      setSignedIn(false)
      setEndpoints([])
      setOverview(null)
      setLogs([])
      setIncidents([])
      setSelectedId(null)
      setSelectedIncidentId(null)
      setError(null)
    })
  }, [])

  useEffect(() => {
    if (!signedIn) return
    void load()
  }, [load, signedIn])

  useEffect(() => {
    if (selectedIncidentId === null) {
      setIncidentDetail(null)
      setDiagnosis(null)
      return
    }
    void loadIncidentDetail(selectedIncidentId)
  }, [selectedIncidentId, loadIncidentDetail])

  useEffect(() => {
    if (!signedIn) return
    void loadLogs(filters)
  }, [filters, loadLogs, signedIn])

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
    // The expanded incident is refreshed as well, so that a check run from
    // this screen is reflected in the timeline the user is looking at rather
    // than leaving it stale until they reopen it.
    if (selectedIncidentId !== null) {
      await loadIncidentDetail(selectedIncidentId)
    }
  }, [
    load,
    loadLogs,
    loadAnalytics,
    loadIncidentDetail,
    filters,
    selectedId,
    selectedIncidentId,
  ])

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

  async function handleIncidentStatus(id: number, status: IncidentStatus) {
    setIncidentBusy((current) => new Set(current).add(id))
    try {
      await api.updateIncident(id, status)
      await refreshAll()
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Could not update the incident.',
      )
    } finally {
      setIncidentBusy((current) => {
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
      // An endpoint's incidents are deleted with it, so an expanded incident
      // belonging to it would otherwise be refetched and 404.
      if (incidentDetail?.endpoint_id === id) setSelectedIncidentId(null)
      await refreshAll()
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Could not delete endpoint.',
      )
    }
  }

  // The login screen replaces the dashboard rather than covering it, so
  // monitoring data is never on screen behind a form asking who you are.
  if (!signedIn) {
    return (
      <Login
        onSignedIn={() => {
          setSignedIn(true)
          setLoading(true)
        }}
      />
    )
  }

  return (
    <div className="app">
      <header>
        <div>
          <h1>APIWatch</h1>
          <p className="muted">Monitor. Detect. Diagnose.</p>
        </div>
        <div className="header-actions">
          <button className="ghost" onClick={() => void refreshAll()}>
            Refresh
          </button>
          <button
            className="ghost"
            onClick={() => {
              api.logout()
              setSignedIn(false)
            }}
          >
            Sign out
          </button>
        </div>
      </header>

      <main>
        {error && <p className="card error">{error}</p>}

        {overview && <Overview data={overview} />}

        <IncidentList
          incidents={incidents}
          endpoints={endpoints}
          onStatusChange={handleIncidentStatus}
          onSelect={(id) =>
            setSelectedIncidentId(id === selectedIncidentId ? null : id)
          }
          selectedId={selectedIncidentId}
          busy={incidentBusy}
        />

        {incidentDetail && (
          <>
            <IncidentDetail
              data={incidentDetail}
              onClose={() => setSelectedIncidentId(null)}
            />
            <DiagnosisPanel
              incidentId={incidentDetail.id}
              diagnosis={diagnosis}
              onDiagnosed={setDiagnosis}
            />
          </>
        )}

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
