/** Table of registered endpoints. */

import type { Endpoint } from '../types'

interface Props {
  endpoints: Endpoint[]
  onDelete: (id: number) => void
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

export function EndpointList({ endpoints, onDelete }: Props) {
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
            <th>Expected</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {endpoints.map((endpoint) => (
            <tr key={endpoint.id}>
              <td>
                <span className={statusClass(endpoint.last_status)}>
                  {endpoint.last_status}
                </span>
              </td>
              <td>
                {endpoint.name}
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
              <td>{endpoint.expected_status_codes.join(', ')}</td>
              <td>
                <button className="ghost" onClick={() => onDelete(endpoint.id)}>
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
