/** Table of registered endpoints. */

import type { Endpoint } from '../types'

interface Props {
  endpoints: Endpoint[]
  onDelete: (id: number) => void
  onCheck: (id: number) => void
  /** Ids of endpoints with a check in flight, so each row can show progress. */
  checking: ReadonlySet<number>
  selectedId: number | null
  onSelect: (id: number) => void
}

/** Format a timestamp as a short local time, or a dash when absent. */
function formatTime(iso: string | null): string {
  if (!iso) return '—'
  return new Date(iso).toLocaleTimeString()
}

/** Map a health status onto a CSS class, falling back for unknown values. */
function statusClass(status: string): string {
  switch (status) {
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

export function EndpointList({
  endpoints,
  onDelete,
  onCheck,
  checking,
  selectedId,
  onSelect,
}: Props) {
  if (endpoints.length === 0) {
    return (
      <div className="card empty">
        <p>No endpoints registered yet.</p>
        <p className="muted">Register one above to begin monitoring it.</p>
      </div>
    )
  }

  return (
    <div className="card">
      <h2>
        Endpoints <span className="muted">({endpoints.length})</span>
      </h2>

      <table>
        <thead>
          <tr>
            <th>Status</th>
            <th>Name</th>
            <th>Method</th>
            <th>URL</th>
            <th>Interval</th>
            <th>Next check</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {endpoints.map((endpoint) => (
            <tr
              key={endpoint.id}
              className={selectedId === endpoint.id ? 'selected' : undefined}
            >
              <td>
                <span className={statusClass(endpoint.last_status)}>
                  {endpoint.last_status}
                </span>
              </td>
              <td>
                {/* A button rather than a clickable row: a row is not
                    focusable or announced as interactive, so keyboard and
                    screen-reader users could not open the analytics. */}
                <button
                  className="link"
                  onClick={() => onSelect(endpoint.id)}
                  aria-expanded={selectedId === endpoint.id}
                >
                  {endpoint.name}
                </button>
                {endpoint.has_headers && (
                  <span className="tag" title="Custom headers are configured">
                    headers
                  </span>
                )}
              </td>
              <td>
                <code>{endpoint.method}</code>
              </td>
              <td className="url" title={endpoint.url}>
                {endpoint.url}
              </td>
              <td>{endpoint.interval_seconds}s</td>
              <td className="muted">{formatTime(endpoint.next_check_at)}</td>
              <td className="actions">
                <button
                  className="ghost"
                  onClick={() => onCheck(endpoint.id)}
                  disabled={checking.has(endpoint.id)}
                >
                  {checking.has(endpoint.id) ? 'Checking…' : 'Check now'}
                </button>
                <button
                  className="ghost danger"
                  onClick={() => onDelete(endpoint.id)}
                >
                  Delete
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
