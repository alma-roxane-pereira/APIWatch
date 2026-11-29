/**
 * Analytics for one selected endpoint: availability, latency, the
 * response-time trend, the failure breakdown, and the degradation verdict.
 */

import type { EndpointAnalytics } from '../types'
import { TrendChart } from './TrendChart'

interface Props {
  data: EndpointAnalytics
  onClose: () => void
}

function formatMs(value: number | null): string {
  if (value === null) return '—'
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`
  return `${Math.round(value)} ms`
}

function formatPercent(value: number | null): string {
  if (value === null) return '—'
  return `${value.toFixed(2)}%`
}

export function EndpointDetail({ data, onClose }: Props) {
  const { degradation } = data

  return (
    <div className="card detail">
      <div className="detail-head">
        <div>
          <h2>{data.name}</h2>
          <p className="muted small mono">{data.url}</p>
        </div>
        <button className="ghost" onClick={onClose}>
          Close
        </button>
      </div>

      <div className="detail-stats">
        <div>
          <span className="tile-label">Uptime</span>
          <span className="detail-value">
            {formatPercent(data.uptime_percent)}
          </span>
          <span className="muted small">
            {data.up_checks} up / {data.total_checks} checks
          </span>
        </div>
        <div>
          <span className="tile-label">Average</span>
          <span className="detail-value">
            {formatMs(data.average_response_ms)}
          </span>
          <span className="muted small">
            {data.latency_samples} measurement
            {data.latency_samples === 1 ? '' : 's'}
          </span>
        </div>
        <div>
          <span className="tile-label">Fastest</span>
          <span className="detail-value">
            {formatMs(data.minimum_response_ms)}
          </span>
        </div>
        <div>
          <span className="tile-label">Slowest</span>
          <span className="detail-value">
            {formatMs(data.maximum_response_ms)}
          </span>
        </div>
        <div>
          <span className="tile-label">Failing streak</span>
          <span className="detail-value">{data.consecutive_failures}</span>
          <span className="muted small">consecutive</span>
        </div>
      </div>

      {/* The verdict carries its reasoning, including when there was too
          little data to judge. A bare "healthy" would invite the reader to
          assume the comparison was made. */}
      <p
        className={
          degradation.is_degrading ? 'notice degrading' : 'notice muted small'
        }
      >
        {degradation.is_degrading && <strong>Performance degrading. </strong>}
        {degradation.reason}
      </p>

      <h3>
        Average response time{' '}
        <span className="muted">· last {data.window_hours}h</span>
      </h3>
      <TrendChart points={data.trend} windowHours={data.window_hours} />

      {Object.keys(data.error_counts).length > 0 && (
        <>
          <h3>Failures by category</h3>
          <ul className="chips">
            {Object.entries(data.error_counts).map(([type, count]) => (
              <li key={type} className="chip">
                {type.replace(/_/g, ' ')} <strong>{count}</strong>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}
