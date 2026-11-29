/**
 * The monitoring log with filters.
 *
 * Filters sit in one row above the table and apply on change rather than on
 * submit, because the question being asked is usually "show me only the
 * failures" and an extra click between the thought and the answer is noise.
 */

import type { Endpoint, MonitoringResult } from '../types'

export interface LogFilters {
  endpointId: string
  result: string
  errorType: string
}

interface Props {
  rows: MonitoringResult[]
  endpoints: Endpoint[]
  filters: LogFilters
  onFiltersChange: (filters: LogFilters) => void
  loading: boolean
}

const RESULTS = ['operational', 'degraded', 'failed']

const ERROR_TYPES = [
  'timeout',
  'dns_failure',
  'connection_error',
  'ssl_error',
  'http_client_error',
  'http_server_error',
  'unexpected_status',
  'blocked_destination',
]

function statusClass(result: string): string {
  switch (result) {
    case 'operational':
      return 'badge operational'
    case 'degraded':
      return 'badge degraded'
    case 'failed':
      return 'badge failed'
    default:
      return 'badge unknown'
  }
}

function formatDuration(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`
  return `${Math.round(ms)} ms`
}

export function LogTable({
  rows,
  endpoints,
  filters,
  onFiltersChange,
  loading,
}: Props) {
  const nameFor = (id: number) =>
    endpoints.find((endpoint) => endpoint.id === id)?.name ?? `#${id}`

  function update(change: Partial<LogFilters>) {
    onFiltersChange({ ...filters, ...change })
  }

  const isFiltered = Boolean(
    filters.endpointId || filters.result || filters.errorType,
  )

  return (
    <div className="card">
      <h2>Monitoring log</h2>

      <div className="filters">
        <label>
          Endpoint
          <select
            value={filters.endpointId}
            onChange={(event) => update({ endpointId: event.target.value })}
          >
            <option value="">All</option>
            {endpoints.map((endpoint) => (
              <option key={endpoint.id} value={String(endpoint.id)}>
                {endpoint.name}
              </option>
            ))}
          </select>
        </label>

        <label>
          Result
          <select
            value={filters.result}
            onChange={(event) => update({ result: event.target.value })}
          >
            <option value="">All</option>
            {RESULTS.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>

        <label>
          Error type
          <select
            value={filters.errorType}
            onChange={(event) => update({ errorType: event.target.value })}
          >
            <option value="">All</option>
            {ERROR_TYPES.map((value) => (
              <option key={value} value={value}>
                {value.replace(/_/g, ' ')}
              </option>
            ))}
          </select>
        </label>

        {isFiltered && (
          <button
            className="ghost"
            onClick={() =>
              onFiltersChange({ endpointId: '', result: '', errorType: '' })
            }
          >
            Clear filters
          </button>
        )}
      </div>

      {loading ? (
        <p className="muted">Loading log…</p>
      ) : rows.length === 0 ? (
        <p className="muted">
          {isFiltered
            ? 'No checks match these filters.'
            : 'No checks recorded yet.'}
        </p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Time</th>
              <th>Endpoint</th>
              <th>Result</th>
              <th>Status</th>
              <th>Duration</th>
              <th>Error</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.id}>
                <td className="muted mono small">
                  {new Date(row.checked_at).toLocaleTimeString()}
                </td>
                <td>{nameFor(row.endpoint_id)}</td>
                <td>
                  <span className={statusClass(row.result)}>{row.result}</span>
                </td>
                <td className="mono">{row.status_code ?? '—'}</td>
                <td className="mono">{formatDuration(row.response_time_ms)}</td>
                <td
                  className="muted small error-cell"
                  title={row.error_detail ?? ''}
                >
                  {row.error_type?.replace(/_/g, ' ') ?? '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}
