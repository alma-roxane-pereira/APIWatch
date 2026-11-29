/** Typed client for the APIWatch backend. */

import type {
  Diagnosis,
  Endpoint,
  EndpointAnalytics,
  EndpointCreate,
  Incident,
  IncidentDetail,
  IncidentStatus,
  MonitoringResult,
  Overview,
} from './types'

const BASE = '/api'

/**
 * Error carrying the HTTP status so callers can distinguish failure kinds.
 *
 * The status field is declared and assigned explicitly rather than written as
 * a constructor parameter property: parameter properties emit runtime code
 * from a type annotation, which the erasableSyntaxOnly compiler option
 * disallows.
 */
export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/**
 * Read a validation or error message out of a failed response.
 *
 * FastAPI returns a string detail for errors raised with HTTPException, and an
 * array of per-field objects for request validation failures. Both shapes are
 * flattened into one readable message.
 */
async function errorMessage(response: Response): Promise<string> {
  let detail: unknown
  try {
    detail = (await response.json())?.detail
  } catch {
    return `Request failed with status ${response.status}`
  }

  if (typeof detail === 'string') return detail

  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        const field = Array.isArray(item?.loc)
          ? item.loc.filter((part: unknown) => part !== 'body').join('.')
          : ''
        return field ? `${field}: ${item.msg}` : item.msg
      })
      .join('; ')
  }

  return `Request failed with status ${response.status}`
}

/**
 * Token storage.
 *
 * Held in localStorage, which is a tradeoff worth stating rather than
 * assuming. It survives a page reload and a closed tab, which suits a
 * twelve-hour token on an operator's own machine. It is also readable by any
 * script running on this origin, so an XSS flaw here would expose it; an
 * httpOnly cookie would not, at the cost of needing CSRF protection on every
 * mutating request.
 *
 * For a single-operator tool served from one origin, this is the simpler
 * choice and the exposure is understood. It would be the wrong choice for a
 * multi-tenant deployment.
 *
 * Every access is wrapped, because storage throws rather than returning null
 * in a private window or with site data blocked.
 */
const TOKEN_KEY = 'apiwatch.token'

export function storedToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY)
  } catch {
    return null
  }
}

function storeToken(token: string | null): void {
  try {
    if (token === null) localStorage.removeItem(TOKEN_KEY)
    else localStorage.setItem(TOKEN_KEY, token)
  } catch {
    // An instance running without usable storage still works for the life of
    // the page; the token simply is not remembered across reloads.
  }
}

/**
 * Called when the server rejects the stored token.
 *
 * A callback rather than a direct import of React state, so this module stays
 * the only one that knows the backend exists and does not also need to know
 * how the UI is structured.
 */
let onUnauthenticated: (() => void) | null = null

export function setUnauthenticatedHandler(handler: () => void): void {
  onUnauthenticated = handler
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = storedToken()

  const response = await fetch(`${BASE}${path}`, {
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    ...init,
  })

  if (response.status === 401) {
    // An expired or invalid token must not leave the app showing a broken
    // dashboard. It is discarded and the UI is told to ask for a login.
    storeToken(null)
    onUnauthenticated?.()
    throw new ApiError('Your session has expired. Please sign in again.', 401)
  }

  if (!response.ok) {
    throw new ApiError(await errorMessage(response), response.status)
  }

  // 204 No Content has an empty body, so parsing it as JSON would throw.
  if (response.status === 204) return undefined as T

  return response.json() as Promise<T>
}

export const api = {
  listEndpoints: () => request<Endpoint[]>('/endpoints'),

  createEndpoint: (payload: EndpointCreate) =>
    request<Endpoint>('/endpoints', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  deleteEndpoint: (id: number) =>
    request<void>(`/endpoints/${id}`, { method: 'DELETE' }),

  /** Run a health check immediately and return its result. */
  checkEndpoint: (id: number) =>
    request<MonitoringResult>(`/endpoints/${id}/check`, { method: 'POST' }),

  /** Recent checks for one endpoint, most recent first. */
  getHistory: (id: number, limit = 20) =>
    request<MonitoringResult[]>(`/endpoints/${id}/history?limit=${limit}`),

  /** Platform-wide dashboard figures. */
  getOverview: (hours = 24) =>
    request<Overview>(`/analytics/overview?hours=${hours}`),

  /** Availability, latency, trend and degradation for one endpoint. */
  getEndpointAnalytics: (id: number, hours = 24, buckets = 24) =>
    request<EndpointAnalytics>(
      `/endpoints/${id}/analytics?hours=${hours}&buckets=${buckets}`,
    ),

  /**
   * The monitoring log, optionally filtered.
   *
   * Empty filter values are dropped rather than sent as empty strings, which
   * the backend would reject or treat as a literal value to match.
   */
  getLogs: (
    filters: {
      endpointId?: string
      result?: string
      errorType?: string
    } = {},
    limit = 100,
  ) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (filters.endpointId) params.set('endpoint_id', filters.endpointId)
    if (filters.result) params.set('result', filters.result)
    if (filters.errorType) params.set('error_type', filters.errorType)
    return request<MonitoringResult[]>(`/logs?${params.toString()}`)
  },

  /**
   * Incidents, most recently started first.
   *
   * unresolvedOnly is a separate flag rather than a status filter because
   * "still broken" spans two statuses, open and investigating.
   */
  listIncidents: (
    filters: { endpointId?: number; unresolvedOnly?: boolean } = {},
    limit = 100,
  ) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (filters.endpointId !== undefined) {
      params.set('endpoint_id', String(filters.endpointId))
    }
    if (filters.unresolvedOnly) params.set('unresolved_only', 'true')
    return request<Incident[]>(`/incidents?${params.toString()}`)
  },

  /** One incident with the checks recorded during it. */
  getIncident: (id: number) => request<IncidentDetail>(`/incidents/${id}`),

  /** Change an incident's lifecycle state by hand. */
  updateIncident: (id: number, status: IncidentStatus) =>
    request<Incident>(`/incidents/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    }),

  /**
   * The stored diagnosis for an incident, or null when there is none.
   *
   * A 404 is translated to null rather than thrown. "Not diagnosed yet" is
   * the normal state of most incidents, not an error, and making every caller
   * write a try block around it would be noise.
   */
  getDiagnosis: async (id: number): Promise<Diagnosis | null> => {
    try {
      return await request<Diagnosis>(`/incidents/${id}/diagnosis`)
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null
      throw err
    }
  },

  /**
   * Exchange credentials for a token and remember it.
   *
   * Sends form encoding rather than JSON, because that is what the OAuth2
   * password flow specifies and what the backend's login route accepts.
   */
  login: async (username: string, password: string): Promise<void> => {
    const body = new URLSearchParams({ username, password })

    const response = await fetch(`${BASE}/auth/token`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body,
    })

    if (!response.ok) {
      throw new ApiError(
        response.status === 401
          ? 'Incorrect username or password.'
          : await errorMessage(response),
        response.status,
      )
    }

    const { access_token } = (await response.json()) as { access_token: string }
    storeToken(access_token)
  },

  /** Forget the token. There is no server-side session to end. */
  logout: (): void => storeToken(null),

  /**
   * Run the analysis and store the result.
   *
   * Deliberately not called on page load anywhere: it is a billed request, so
   * it only ever runs because somebody pressed the button.
   */
  diagnoseIncident: (id: number, force = false) =>
    request<Diagnosis>(
      `/incidents/${id}/diagnose${force ? '?force=true' : ''}`,
      { method: 'POST' },
    ),
}
