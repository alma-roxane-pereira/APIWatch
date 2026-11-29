/**
 * Incidents panel.
 *
 * Unresolved incidents are listed first and never collapsed behind a filter,
 * because the question this panel exists to answer is "is anything broken
 * right now". Resolved ones are kept visible but recessive: the history is
 * what makes a recurring fault recognisable as recurring.
 */

import { useState } from 'react'
import type { Endpoint, Incident, IncidentStatus } from '../types'

interface Props {
  incidents: Incident[]
  endpoints: Endpoint[]
  onStatusChange: (id: number, status: IncidentStatus) => void
  onSelect: (id: number) => void
  selectedId: number | null
  busy: ReadonlySet<number>
}

/**
 * A duration in the largest unit that keeps it readable.
 *
 * Outages span seconds to days, and a figure in seconds throughout would make
 * the long ones unreadable while a figure in minutes would round the short
 * ones away to nothing.
 */
function formatDuration(seconds: number | null): string {
  if (seconds === null) return 'ongoing'
  if (seconds < 60) return `${Math.round(seconds)}s`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`
  if (seconds < 86400) {
    const hours = Math.floor(seconds / 3600)
    const minutes = Math.round((seconds % 3600) / 60)
    return minutes === 0 ? `${hours}h` : `${hours}h ${minutes}m`
  }
  const days = Math.floor(seconds / 86400)
  const hours = Math.round((seconds % 86400) / 3600)
  return hours === 0 ? `${days}d` : `${days}d ${hours}h`
}

/** How long ago something happened, phrased relatively. */
function timeAgo(iso: string): string {
  const seconds = (Date.now() - new Date(iso).getTime()) / 1000
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`
  return `${Math.round(seconds / 86400)}d ago`
}

/**
 * The status pill.
 *
 * Carries a word as well as a colour. An incident list read by someone who
 * cannot distinguish the two unresolved colours from the resolved one would
 * otherwise convey nothing.
 */
function StatusPill({ incident }: { incident: Incident }) {
  const label =
    incident.status === 'investigating'
      ? 'Investigating'
      : incident.status === 'resolved'
        ? 'Resolved'
        : 'Open'

  return (
    <span className={`pill pill-${incident.status}`}>
      <span aria-hidden="true" className="pill-dot" />
      {label}
    </span>
  )
}

export function IncidentList({
  incidents,
  endpoints,
  onStatusChange,
  onSelect,
  selectedId,
  busy,
}: Props) {
  const [showResolved, setShowResolved] = useState(true)

  const names = new Map(endpoints.map((item) => [item.id, item.name]))

  const unresolved = incidents.filter((item) => !item.is_resolved)
  const resolved = incidents.filter((item) => item.is_resolved)
  const visible = showResolved ? [...unresolved, ...resolved] : unresolved

  return (
    <section className="card">
      <div className="section-head">
        <h2>
          Incidents
          {unresolved.length > 0 && (
            <span className="count-badge">{unresolved.length} open</span>
          )}
        </h2>
        {resolved.length > 0 && (
          <label className="inline-toggle">
            <input
              type="checkbox"
              checked={showResolved}
              onChange={(event) => setShowResolved(event.target.checked)}
            />
            Show resolved ({resolved.length})
          </label>
        )}
      </div>

      {incidents.length === 0 ? (
        <p className="muted">
          No incidents recorded. An incident opens after an endpoint fails
          three checks in a row.
        </p>
      ) : visible.length === 0 ? (
        <p className="muted ok-text">Nothing is currently failing.</p>
      ) : (
        <ul className="incident-list">
          {visible.map((incident) => (
            <li
              key={incident.id}
              className={[
                'incident',
                incident.is_resolved ? 'incident-resolved' : 'incident-active',
                selectedId === incident.id ? 'selected' : '',
              ]
                .filter(Boolean)
                .join(' ')}
            >
              <button
                className="incident-main"
                onClick={() => onSelect(incident.id)}
                aria-expanded={selectedId === incident.id}
              >
                <div className="incident-head">
                  <StatusPill incident={incident} />
                  <span className="incident-title">{incident.title}</span>
                </div>
                <div className="incident-meta muted">
                  <span>{names.get(incident.endpoint_id) ?? 'Deleted endpoint'}</span>
                  <span aria-hidden="true">·</span>
                  <span>
                    {incident.failure_count} failed{' '}
                    {incident.failure_count === 1 ? 'check' : 'checks'}
                  </span>
                  <span aria-hidden="true">·</span>
                  <span>
                    {incident.is_resolved
                      ? `lasted ${formatDuration(incident.duration_seconds)}`
                      : `started ${timeAgo(incident.started_at)}`}
                  </span>
                </div>
              </button>

              {!incident.is_resolved && (
                <div className="incident-actions">
                  {incident.status === 'open' && (
                    <button
                      className="ghost small"
                      disabled={busy.has(incident.id)}
                      onClick={() => onStatusChange(incident.id, 'investigating')}
                    >
                      Investigating
                    </button>
                  )}
                  <button
                    className="ghost small"
                    disabled={busy.has(incident.id)}
                    onClick={() => onStatusChange(incident.id, 'resolved')}
                    title="Close this incident without waiting for a successful check"
                  >
                    Close
                  </button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
