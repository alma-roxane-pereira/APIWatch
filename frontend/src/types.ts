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

/** One bucket of a response-time series. */
export interface TrendPoint {
  start: string
  end: string
  checks: number
  /** Null when nothing answered in this bucket, so a chart can draw a gap. */
  average_ms: number | null
  failures: number
}

/** A comparison of recent response times against an earlier baseline. */
export interface DegradationSignal {
  baseline_average_ms: number | null
  recent_average_ms: number | null
  change_percent: number | null
  is_degrading: boolean
  /** Why the verdict is what it is, including "not enough samples". */
  reason: string
}

export interface SlowestEndpoint {
  endpoint_id: number
  name: string
  average_response_ms: number
}

/** Platform-wide dashboard figures. */
export interface Overview {
  total_endpoints: number
  active_endpoints: number
  status_counts: Record<string, number>
  total_checks: number
  up_checks: number
  down_checks: number
  /** Null when nothing has been checked: unknown, not perfect. */
  uptime_percent: number | null
  average_response_ms: number | null
  minimum_response_ms: number | null
  maximum_response_ms: number | null
  latency_samples: number
  error_counts: Record<string, number>
  window_hours: number
  slowest_endpoints: SlowestEndpoint[]
}

/** Dashboard figures for one endpoint. */
export interface EndpointAnalytics {
  endpoint_id: number
  name: string
  url: string
  last_status: string
  total_checks: number
  up_checks: number
  down_checks: number
  uptime_percent: number | null
  average_response_ms: number | null
  minimum_response_ms: number | null
  maximum_response_ms: number | null
  latency_samples: number
  error_counts: Record<string, number>
  consecutive_failures: number
  window_hours: number
  trend: TrendPoint[]
  degradation: DegradationSignal
}

export type IncidentStatus = 'open' | 'investigating' | 'resolved'

/**
 * A period during which an endpoint was failing.
 *
 * duration_seconds is null while the incident is unresolved. It is measured
 * to the recovery rather than to the present moment, so an ongoing incident
 * has no duration yet.
 *
 * is_resolved is sent rather than derived from status, because two statuses
 * mean unresolved and a component checking `status === 'open'` would quietly
 * misclassify an incident somebody had marked as being investigated.
 */
export interface Incident {
  id: number
  endpoint_id: number
  title: string
  status: IncidentStatus
  error_type: string | null
  started_at: string
  last_failure_at: string
  resolved_at: string | null
  failure_count: number
  duration_seconds: number | null
  is_resolved: boolean
}

/** An incident together with the checks recorded during it. */
export interface IncidentDetail extends Incident {
  results: MonitoringResult[]
}

export type DiagnosisCategory =
  | 'service_down'
  | 'service_overloaded'
  | 'network_or_dns'
  | 'tls_certificate'
  | 'upstream_dependency'
  | 'configuration_or_contract_change'
  | 'monitor_misconfiguration'
  | 'rate_limited'
  | 'unknown'

/**
 * A stored AI diagnosis of an incident.
 *
 * is_stale means the incident has changed since this was produced, so the
 * answer describes an earlier state of the outage. Shown rather than hidden,
 * because an old diagnosis is still evidence; it just needs labelling.
 */
export interface Diagnosis {
  id: number
  incident_id: number
  probable_cause: string
  category: DiagnosisCategory
  confidence: 'low' | 'medium' | 'high'
  reasoning: string
  recommended_actions: string[]
  needs_more_data: boolean
  model: string
  input_tokens: number | null
  output_tokens: number | null
  checks_sampled: number
  created_at: string
  is_stale: boolean
}

/** Why a diagnosis could not be produced. */
export interface DiagnosisUnavailable {
  reason: string
  detail: string
  is_retryable: boolean
}
