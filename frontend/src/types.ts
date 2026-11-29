/**
 * Types mirroring the backend's Pydantic schemas.
 *
 * Field names are kept in the backend's snake_case rather than converted to
 * camelCase: a conversion layer is a place for silent mismatches, and keeping
 * the names identical means a schema change in Python surfaces here as a
 * TypeScript error instead of an undefined value at runtime.
 */

export type HttpMethod =
  | 'GET'
  | 'POST'
  | 'PUT'
  | 'PATCH'
  | 'DELETE'
  | 'HEAD'
  | 'OPTIONS'

export type HealthStatus = 'unknown' | 'operational' | 'degraded' | 'failed'

/** An endpoint as returned by the API. Note there is no headers field. */
export interface Endpoint {
  id: number
  name: string
  url: string
  method: string
  request_body: string | null
  timeout_seconds: number
  interval_seconds: number
  expected_status_codes: number[]
  latency_threshold_ms: number
  is_active: boolean
  last_status: string
  next_check_at: string | null
  created_at: string
  has_headers: boolean
}

/** The payload accepted when registering an endpoint. */
export interface EndpointCreate {
  name: string
  url: string
  method: HttpMethod
  headers?: Record<string, string> | null
  request_body?: string | null
  timeout_seconds: number
  interval_seconds: number
  expected_status_codes: number[]
  latency_threshold_ms: number
  is_active: boolean
}

/** One recorded health check. */
export interface MonitoringResult {
  id: number
  endpoint_id: number
  status_code: number | null
  response_time_ms: number
  result: string
  error_type: string | null
  error_detail: string | null
  checked_at: string
}
