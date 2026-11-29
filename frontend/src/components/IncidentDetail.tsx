/**
 * The checks recorded during one incident.
 *
 * The timeline is the evidence for the verdict in the list above it. Showing
 * the actual failed checks, with their error detail, is what makes the
 * incident diagnosable rather than merely reported.
 */

import type { IncidentDetail as IncidentDetailData } from '../types'

interface Props {
  data: IncidentDetailData
  onClose: () => void
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function formatStamp(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function IncidentDetail({ data, onClose }: Props) {
  return (
    <section className="card">
      <div className="section-head">
        <h2>{data.title}</h2>
        <button className="ghost small" onClick={onClose}>
          Close
        </button>
      </div>

      <dl className="fact-grid">
        <div>
          <dt>Started</dt>
          <dd>{formatStamp(data.started_at)}</dd>
        </div>
        <div>
          <dt>Last failure</dt>
          <dd>{formatStamp(data.last_failure_at)}</dd>
        </div>
        <div>
          <dt>Recovered</dt>
          {/* Dashed rather than blank: an empty cell reads as missing data
              where the point is that recovery has not happened yet. */}
          <dd>{data.resolved_at ? formatStamp(data.resolved_at) : '—'}</dd>
        </div>
        <div>
          <dt>Failed checks</dt>
          <dd>{data.failure_count}</dd>
        </div>
      </dl>

      <h3 className="subhead">Timeline</h3>
      {data.results.length === 0 ? (
        <p className="muted">
          No checks are stored for this incident&rsquo;s window. The records may
          have been removed by a retention policy.
        </p>
      ) : (
        <table className="log">
          <thead>
            <tr>
              <th scope="col">Time</th>
              <th scope="col">Result</th>
              <th scope="col">Status</th>
              <th scope="col">Took</th>
              <th scope="col">Detail</th>
            </tr>
          </thead>
          <tbody>
            {data.results.map((row) => (
              <tr key={row.id}>
                <td>{formatTime(row.checked_at)}</td>
                <td>
                  <span className={`status status-${row.result}`}>
                    {row.result}
                  </span>
                </td>
                <td>{row.status_code ?? '—'}</td>
                <td>{Math.round(row.response_time_ms)} ms</td>
                {/* The error detail is the one field here written by the
                    monitored service rather than by this system, so it is
                    rendered as text content and never as markup. React
                    escapes it; this comment records that the escaping is
                    load-bearing and not incidental. */}
                <td className="detail-cell">{row.error_detail ?? '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
