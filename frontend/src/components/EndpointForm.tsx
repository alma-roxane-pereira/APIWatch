/** Form for registering a new endpoint. */

import { useState } from 'react'
import type { EndpointCreate, HttpMethod } from '../types'

const METHODS: HttpMethod[] = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD']

interface Props {
  onSubmit: (payload: EndpointCreate) => Promise<void>
}

export function EndpointForm({ onSubmit }: Props) {
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [method, setMethod] = useState<HttpMethod>('GET')
  const [timeoutSeconds, setTimeoutSeconds] = useState(10)
  const [intervalSeconds, setIntervalSeconds] = useState(300)
  const [expected, setExpected] = useState('200')
  const [threshold, setThreshold] = useState(1000)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  /**
   * Parse the comma-separated status code field into a list of numbers.
   *
   * Returns null when the input cannot be parsed, so the caller can report a
   * problem rather than silently submitting an empty list.
   */
  function parseExpected(raw: string): number[] | null {
    const parts = raw
      .split(',')
      .map((part) => part.trim())
      .filter((part) => part.length > 0)

    if (parts.length === 0) return null

    const codes = parts.map(Number)
    if (codes.some((code) => !Number.isInteger(code) || code < 100 || code > 599)) {
      return null
    }
    return codes
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    setError(null)

    const codes = parseExpected(expected)
    if (codes === null) {
      setError('Expected status codes must be numbers between 100 and 599.')
      return
    }

    setSubmitting(true)
    try {
      await onSubmit({
        name: name.trim(),
        url: url.trim(),
        method,
        timeout_seconds: timeoutSeconds,
        interval_seconds: intervalSeconds,
        expected_status_codes: codes,
        latency_threshold_ms: threshold,
        is_active: true,
      })
      // Reset only on success, so a rejected submission keeps the user's input.
      setName('')
      setUrl('')
      setExpected('200')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not register endpoint.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <form className="card form" onSubmit={handleSubmit}>
      <h2>Register an endpoint</h2>

      <div className="grid">
        <label>
          Name
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Payment Service"
            required
            maxLength={100}
          />
        </label>

        <label>
          Method
          <select value={method} onChange={(e) => setMethod(e.target.value as HttpMethod)}>
            {METHODS.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </label>

        <label className="span-2">
          URL
          <input
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://example.com/api/payment"
            required
          />
        </label>

        <label>
          Timeout (seconds)
          <input
            type="number"
            min={1}
            max={120}
            value={timeoutSeconds}
            onChange={(e) => setTimeoutSeconds(Number(e.target.value))}
          />
        </label>

        <label>
          Interval (seconds)
          <input
            type="number"
            min={30}
            max={86400}
            value={intervalSeconds}
            onChange={(e) => setIntervalSeconds(Number(e.target.value))}
          />
        </label>

        <label>
          Expected status codes
          <input
            value={expected}
            onChange={(e) => setExpected(e.target.value)}
            placeholder="200, 201"
          />
        </label>

        <label>
          Degraded above (ms)
          <input
            type="number"
            min={1}
            max={120000}
            value={threshold}
            onChange={(e) => setThreshold(Number(e.target.value))}
          />
        </label>
      </div>

      {error && <p className="error">{error}</p>}

      <button type="submit" disabled={submitting}>
        {submitting ? 'Registering…' : 'Register endpoint'}
      </button>
    </form>
  )
}
