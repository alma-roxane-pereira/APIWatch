/**
 * Response-time trend as an inline SVG line chart.
 *
 * Hand-drawn rather than pulled from a charting library: one series on a time
 * axis needs a path, a few ticks and a hover layer, and a dependency for that
 * would be larger than the component.
 *
 * Design decisions worth knowing:
 *
 * - A bucket with no measurements leaves a gap in the line. Interpolating
 *   across it would draw a confident line through a period when nothing was
 *   measured, which is the one thing a monitoring chart must not do.
 * - One series, so there is no legend; the heading names it.
 * - Failures are drawn as marks along the baseline rather than as a second
 *   line, because a failed check has no response time to plot.
 */

import { useId, useState } from 'react'
import type { TrendPoint } from '../types'

interface Props {
  points: TrendPoint[]
  windowHours: number
}

// A viewBox gives a responsive chart without measuring the DOM: the SVG
// scales to its container while the geometry below stays in fixed units.
const VIEW_WIDTH = 720
const VIEW_HEIGHT = 220
const PADDING = { top: 16, right: 16, bottom: 28, left: 48 }

const PLOT_WIDTH = VIEW_WIDTH - PADDING.left - PADDING.right
const PLOT_HEIGHT = VIEW_HEIGHT - PADDING.top - PADDING.bottom

/** Round a maximum up to a readable axis bound. */
function axisMaximum(values: number[]): number {
  const highest = Math.max(...values)
  if (highest <= 0) return 1

  const magnitude = 10 ** Math.floor(Math.log10(highest))
  return Math.ceil(highest / magnitude) * magnitude
}

function formatMs(value: number | null): string {
  if (value === null) return 'no data'
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`
  return `${Math.round(value)} ms`
}

function formatClock(iso: string): string {
  return new Date(iso).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function TrendChart({ points, windowHours }: Props) {
  const gradientId = useId()
  const [hovered, setHovered] = useState<number | null>(null)

  const measured = points
    .map((point) => point.average_ms)
    .filter((value): value is number => value !== null)

  if (measured.length === 0) {
    return (
      <div className="chart-empty muted">
        No response times recorded in the last {windowHours} hours.
      </div>
    )
  }

  const maximum = axisMaximum(measured)

  const xFor = (index: number) =>
    PADDING.left +
    (points.length === 1
      ? PLOT_WIDTH / 2
      : (index / (points.length - 1)) * PLOT_WIDTH)

  const yFor = (value: number) =>
    PADDING.top + PLOT_HEIGHT - (value / maximum) * PLOT_HEIGHT

  /**
   * Build one path per unbroken run of measured buckets.
   *
   * Separate paths are what produce real gaps. A single path with the empty
   * buckets skipped would join across them and invent data.
   */
  const segments: string[] = []
  let current: string[] = []

  points.forEach((point, index) => {
    if (point.average_ms === null) {
      if (current.length) segments.push(current.join(' '))
      current = []
      return
    }
    const command = current.length === 0 ? 'M' : 'L'
    current.push(`${command}${xFor(index)} ${yFor(point.average_ms)}`)
  })
  if (current.length) segments.push(current.join(' '))

  const ticks = [0, 0.5, 1].map((fraction) => ({
    value: maximum * fraction,
    y: yFor(maximum * fraction),
  }))

  const hoveredPoint = hovered === null ? null : points[hovered]

  return (
    <div className="chart">
      <svg
        viewBox={`0 0 ${VIEW_WIDTH} ${VIEW_HEIGHT}`}
        role="img"
        aria-label={`Average response time over the last ${windowHours} hours`}
        onMouseLeave={() => setHovered(null)}
      >
        <defs>
          <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--accent)" stopOpacity="0.22" />
            <stop offset="100%" stopColor="var(--accent)" stopOpacity="0" />
          </linearGradient>
        </defs>

        {/* Grid and axis labels stay recessive so the data reads first. */}
        {ticks.map((tick) => (
          <g key={tick.value}>
            <line
              x1={PADDING.left}
              y1={tick.y}
              x2={VIEW_WIDTH - PADDING.right}
              y2={tick.y}
              className="grid-line"
            />
            <text x={PADDING.left - 8} y={tick.y + 4} className="axis-label end">
              {Math.round(tick.value)}
            </text>
          </g>
        ))}

        {/* Area fill under the first segment only when the series is unbroken,
            so a shaded region never spans a gap. */}
        {segments.length === 1 && (
          <path
            d={`${segments[0]} L${xFor(points.length - 1)} ${
              PADDING.top + PLOT_HEIGHT
            } L${xFor(0)} ${PADDING.top + PLOT_HEIGHT} Z`}
            fill={`url(#${gradientId})`}
            stroke="none"
          />
        )}

        {segments.map((segment, index) => (
          <path key={index} d={segment} className="series-line" />
        ))}

        {/* Single measured points would be invisible as a zero-length path, so
            they are drawn as markers. */}
        {points.map((point, index) => {
          if (point.average_ms === null) return null
          const isolated =
            (points[index - 1]?.average_ms ?? null) === null &&
            (points[index + 1]?.average_ms ?? null) === null
          if (!isolated && hovered !== index) return null

          return (
            <circle
              key={`marker-${index}`}
              cx={xFor(index)}
              cy={yFor(point.average_ms)}
              r={4.5}
              className="series-marker"
            />
          )
        })}

        {/* Failures sit on the baseline: a failed check has no latency to plot,
            but hiding it would make an outage look like missing data. */}
        {points.map((point, index) =>
          point.failures > 0 ? (
            <rect
              key={`fail-${index}`}
              x={xFor(index) - 2}
              y={PADDING.top + PLOT_HEIGHT - 4}
              width={4}
              height={8}
              rx={2}
              className="failure-mark"
            />
          ) : null,
        )}

        {hovered !== null && (
          <line
            x1={xFor(hovered)}
            y1={PADDING.top}
            x2={xFor(hovered)}
            y2={PADDING.top + PLOT_HEIGHT}
            className="crosshair"
          />
        )}

        <line
          x1={PADDING.left}
          y1={PADDING.top + PLOT_HEIGHT}
          x2={VIEW_WIDTH - PADDING.right}
          y2={PADDING.top + PLOT_HEIGHT}
          className="axis-line"
        />

        <text
          x={PADDING.left}
          y={VIEW_HEIGHT - 8}
          className="axis-label start"
        >
          {formatClock(points[0].start)}
        </text>
        <text
          x={VIEW_WIDTH - PADDING.right}
          y={VIEW_HEIGHT - 8}
          className="axis-label end"
        >
          {formatClock(points[points.length - 1].end)}
        </text>

        {/* Invisible hit areas, each wider than the mark it selects, so the
            tooltip is reachable without precise aiming. */}
        {points.map((_, index) => (
          <rect
            key={`hit-${index}`}
            x={xFor(index) - PLOT_WIDTH / points.length / 2}
            y={PADDING.top}
            width={PLOT_WIDTH / points.length}
            height={PLOT_HEIGHT}
            fill="transparent"
            onMouseEnter={() => setHovered(index)}
          />
        ))}
      </svg>

      {hoveredPoint && (
        <div
          className="chart-tooltip"
          style={{ left: `${(xFor(hovered!) / VIEW_WIDTH) * 100}%` }}
        >
          <strong>{formatMs(hoveredPoint.average_ms)}</strong>
          <span className="muted">
            {formatClock(hoveredPoint.start)} – {formatClock(hoveredPoint.end)}
          </span>
          <span className="muted">
            {hoveredPoint.checks} check{hoveredPoint.checks === 1 ? '' : 's'}
            {hoveredPoint.failures > 0 && `, ${hoveredPoint.failures} failed`}
          </span>
        </div>
      )}
    </div>
  )
}
