/**
 * Platform-wide figures at the top of the dashboard.
 *
 * These are stat tiles rather than charts. Each number is a single current
 * value with no series and no time axis, and a chart of one value is harder
 * to read than the value itself.
 */

import type { Overview as OverviewData } from '../types'

interface Props {
  data: OverviewData
}

function formatPercent(value: number | null): string {
  // Distinct from 100%: null means nothing has been checked yet, so
  // availability is unknown rather than perfect.
  if (value === null) return '—'
  return `${value.toFixed(value >= 99.9 && value < 100 ? 2 : 1)}%`
}

function formatMs(value: number | null): string {
  if (value === null) return '—'
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`
  return `${Math.round(value)} ms`
}

/** Readable names for the stored error categories. */
const ERROR_LABELS: Record<string, string> = {
  timeout: 'Timeout',
  dns_failure: 'DNS failure',
  connection_error: 'Connection refused',
  ssl_error: 'Certificate error',
  too_many_redirects: 'Too many redirects',
  request_error: 'Request error',
  http_client_error: 'HTTP 4xx',
  http_server_error: 'HTTP 5xx',
  unexpected_status: 'Unexpected status',
  invalid_url: 'Invalid URL',
  blocked_destination: 'Blocked destination',
  internal_error: 'Internal error',
}

export function Overview({ data }: Props) {
  const errors = Object.entries(data.error_counts)
  const totalErrors = errors.reduce((sum, [, count]) => sum + count, 0)

  return (
    <section className="overview">
      <div className="tiles">
        <div className="tile">
          <span className="tile-label">Uptime</span>
          <span className="tile-value">
            {formatPercent(data.uptime_percent)}
          </span>
          <span className="tile-note muted">
            {data.total_checks} check{data.total_checks === 1 ? '' : 's'} in{' '}
            {data.window_hours}h
          </span>
        </div>

        <div className="tile">
          <span className="tile-label">Average response</span>
          <span className="tile-value">
            {formatMs(data.average_response_ms)}
          </span>
          <span className="tile-note muted">
            {data.minimum_response_ms !== null
              ? `${formatMs(data.minimum_response_ms)} – ${formatMs(
                  data.maximum_response_ms,
                )}`
              : 'no measurements'}
          </span>
        </div>

        <div className="tile">
          <span className="tile-label">Endpoints</span>
          <span className="tile-value">{data.total_endpoints}</span>
          <span className="tile-note muted">
            {data.active_endpoints} monitored
          </span>
        </div>

        <div className="tile">
          <span className="tile-label">Failing now</span>
          <span className="tile-value">{data.status_counts.failed ?? 0}</span>
          <span className="tile-note muted">
            {data.status_counts.degraded ?? 0} degraded,{' '}
            {data.status_counts.operational ?? 0} operational
          </span>
        </div>
      </div>

      {totalErrors > 0 && (
        <div className="card">
          <h2>
            Failures by category{' '}
            <span className="muted">· last {data.window_hours}h</span>
          </h2>
          <p className="muted small">
            The same uptime figure can come from very different problems, so
            failures are broken down by what went wrong.
          </p>

          <ul className="breakdown">
            {errors.map(([type, count]) => (
              <li key={type}>
                <span className="breakdown-label">
                  {ERROR_LABELS[type] ?? type}
                </span>
                <span className="breakdown-bar" aria-hidden="true">
                  {/* Width encodes share of all failures; the count beside it
                      carries the actual value, so the bar is never the only
                      way to read the number. */}
                  <span
                    style={{ width: `${(count / totalErrors) * 100}%` }}
                  />
                </span>
                <span className="breakdown-count">{count}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {data.slowest_endpoints.length > 1 && (
        <div className="card">
          <h2>
            Slowest endpoints{' '}
            <span className="muted">· last {data.window_hours}h</span>
          </h2>
          <ul className="breakdown">
            {data.slowest_endpoints.map((item) => (
              <li key={item.endpoint_id}>
                <span className="breakdown-label">{item.name}</span>
                <span className="breakdown-bar" aria-hidden="true">
                  <span
                    style={{
                      width: `${
                        (item.average_response_ms /
                          data.slowest_endpoints[0].average_response_ms) *
                        100
                      }%`,
                    }}
                  />
                </span>
                <span className="breakdown-count">
                  {formatMs(item.average_response_ms)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
