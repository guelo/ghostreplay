/**
 * API client for the Chess Ghosts backend
 */
import { captureEvent } from '../analytics/posthog'
import {
  AUTH_STORAGE_KEYS,
  getStoredCredentials,
  readTokenPayload,
} from '../contexts/authStorage'

const isLocalHostname = (hostname: string): boolean =>
  hostname === 'localhost' || hostname === '127.0.0.1'

/** Hosts Vercel serves, where the `/api` rewrite in vercel.json is available. */
const isVercelServedHostname = (hostname: string): boolean =>
  hostname === 'chessghosts.com' ||
  hostname === 'www.chessghosts.com' ||
  hostname === 'vercel.app' ||
  hostname.endsWith('.vercel.app')

export const resolveApiBaseUrl = (
  configuredUrl?: string,
  locationOverride?: { hostname: string; origin: string },
): string => {
  const currentLocation =
    locationOverride ??
    (typeof window === 'undefined'
      ? null
      : {
          hostname: window.location.hostname,
          origin: window.location.origin,
        })

  if (!currentLocation) {
    return configuredUrl || 'http://localhost:8000'
  }

  if (configuredUrl) {
    if (isVercelServedHostname(currentLocation.hostname)) {
      try {
        const parsed = new URL(configuredUrl, currentLocation.origin)
        if (parsed.origin !== currentLocation.origin) {
          return '/api'
        }
      } catch {
        // Non-URL values such as "/api" are already safe to use as-is.
      }
    }

    return configuredUrl
  }

  return isLocalHostname(currentLocation.hostname)
    ? 'http://localhost:8000'
    : '/api'
}

export const resolveApiEndpointBaseUrl = (
  configuredUrl?: string,
  locationOverride?: { hostname: string; origin: string },
): string => {
  const baseUrl = resolveApiBaseUrl(configuredUrl, locationOverride).replace(/\/+$/, '')
  return baseUrl.endsWith('/api') ? baseUrl.slice(0, -4) : baseUrl
}

const API_BASE_URL = resolveApiEndpointBaseUrl(import.meta.env.VITE_API_URL)
const RETRY_BASE_DELAY_MS = 200
const HOME_ACTIVITY_TIMEOUT_MS = 5_000

// ---- Client request timing (analytics) ----------------------------
const UUID_SOURCE = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
const UUID_SEGMENT = new RegExp(`^${UUID_SOURCE}$`, 'i')
const NUMERIC_SEGMENT = /^\d+$/

/**
 * Concrete dynamic API paths → the EXACT backend route template (FastAPI param
 * names from Starlette's `route.path_format`, e.g. `{session_id}`). Matching the
 * server's own labels — not a generic `{id}` — is what lets the client
 * `api_request_client.route` join the server `api_request.route`
 * (see docs/posthog-latency-dashboard.md and backend/app/http_logging.py).
 * The dynamic segment is matched as a UUID so static siblings like
 * `/api/drills/start` fall through to the generic rule below rather than being
 * mislabeled `/api/drills/{session_id}`.
 */
const API_ROUTE_TEMPLATES: ReadonlyArray<readonly [RegExp, string]> = [
  [new RegExp(`^/api/drills/${UUID_SOURCE}/clear$`, 'i'), '/api/drills/{session_id}/clear'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/progress$`, 'i'), '/api/drills/{session_id}/progress'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/reply-tree$`, 'i'), '/api/drills/{session_id}/reply-tree'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/fail$`, 'i'), '/api/drills/{session_id}/fail'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/route-check$`, 'i'), '/api/drills/{session_id}/route-check'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/natural-end$`, 'i'), '/api/drills/{session_id}/natural-end'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}/abandon$`, 'i'), '/api/drills/{session_id}/abandon'],
  [new RegExp(`^/api/drills/${UUID_SOURCE}$`, 'i'), '/api/drills/{session_id}'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/moves/eval-repair$`, 'i'), '/api/session/{session_id}/moves/eval-repair'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/moves/truncate$`, 'i'), '/api/session/{session_id}/moves/truncate'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/moves$`, 'i'), '/api/session/{session_id}/moves'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/analysis-evidence$`, 'i'), '/api/session/{session_id}/analysis-evidence'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/analysis$`, 'i'), '/api/session/{session_id}/analysis'],
  [new RegExp(`^/api/session/${UUID_SOURCE}/openings$`, 'i'), '/api/session/{session_id}/openings'],
  [new RegExp(`^/api/openings/score-delta/${UUID_SOURCE}$`, 'i'), '/api/openings/score-delta/{session_id}'],
  // Analytics must not get the name.
  [/^\/api\/imports\/lichess\/[^/]+$/i, '/api/imports/lichess/{username}'],
]

/**
 * Reduce a request URL to a low-cardinality route template for analytics: strip
 * the origin/base URL and query string, map known dynamic routes to their exact
 * backend template, then fall back to replacing UUID/bare-numeric segments with
 * `{id}` for anything unrecognized (bounds cardinality for new/future routes).
 */
export const normalizeApiPath = (rawUrl: string): string => {
  let path: string
  try {
    // A dummy base lets relative (`/api/...`) and absolute URLs both parse; the
    // base is ignored when `rawUrl` is already absolute.
    path = new URL(rawUrl, 'http://_').pathname
  } catch {
    path = rawUrl.split('?')[0].split('#')[0]
  }
  const known = API_ROUTE_TEMPLATES.find(([pattern]) => pattern.test(path))
  if (known) return known[1]
  return path
    .split('/')
    .map((segment) =>
      UUID_SEGMENT.test(segment) || NUMERIC_SEGMENT.test(segment) ? '{id}' : segment,
    )
    .join('/')
}

/**
 * Read the server-echoed request id (`X-Request-ID`) off a response so the
 * client event can be correlated 1:1 with the server's `api_request` + logs.
 * Guards the accessor like `createApiError` does, since test doubles omit it.
 */
export const readRequestId = (response: Response): string | null =>
  typeof response.headers?.get === 'function'
    ? response.headers.get('x-request-id')
    : null

export type ApiRequestErrorKind = 'http' | 'network' | 'timeout' | 'parse'

/**
 * Classify a thrown fetch (network-level) error for the `error_kind` property.
 * A request the server never answered surfaces as a `TimeoutError` (deadline)
 * or anything else (offline, DNS, CORS, abort) which we bucket as `network`.
 * Keys off `.name` (not `instanceof Error`) because `AbortSignal.timeout()`
 * rejects with a `DOMException`, which is not an `Error` in every runtime.
 */
export const classifyNetworkError = (error: unknown): ApiRequestErrorKind =>
  (error as { name?: unknown } | null)?.name === 'TimeoutError'
    ? 'timeout'
    : 'network'

/**
 * A deliberately-cancelled request (superseded fetch via `AbortSignal`) rejects
 * with an `AbortError`. That is not a round-trip outcome, so we skip reporting
 * it to keep the client error rate free of self-inflicted "network" failures.
 */
export const isAbortError = (error: unknown): boolean =>
  (error as { name?: unknown } | null)?.name === 'AbortError'

/**
 * Classify a rejection raised while reading the response BODY.
 *
 * `fetch()` resolves as soon as the headers arrive, so a deadline that expires
 * mid-body rejects HERE, not at `fetch()`. Blanket-labelling those `parse` would
 * silently drop late deadline overruns out of the timeout cohort — exactly the
 * population g-upload-observe exists to measure. The body stream errors with the
 * signal's abort reason (`TimeoutError` for `AbortSignal.timeout()`), but some
 * runtimes surface a bare `AbortError` on the stream instead, so we read
 * `signal.reason` first and fall back to the thrown value.
 *
 * Returns `null` for a deliberate cancellation — not a round-trip outcome, so it
 * goes unreported exactly as in the network branch.
 */
export const classifyBodyReadError = (
  error: unknown,
  signal?: AbortSignal | null,
): ApiRequestErrorKind | null => {
  const cause = signal?.aborted ? (signal.reason ?? error) : error
  const name = (cause as { name?: unknown } | null)?.name
  if (name === 'TimeoutError') return 'timeout'
  if (name === 'AbortError') return null
  return 'parse'
}

/**
 * The end-of-session terminal actions that trigger a `final_full` upload.
 * Carried on the CLIENT `api_request_client` event (available even when no
 * receipt exists), so it — not the server-only `session_mode` — classifies the
 * drill-vs-game path for the unmatched (noncommit) cohort:
 * `drill_natural_end`/`accuracy_fail`/`drill_leave` ⇒ drill, `game_end`/`resign` ⇒
 * normal game. `drill_leave` is the player walking away from a drill that reached its
 * target, which is how a cleared drill normally finishes.
 */
export type TerminalAction =
  | 'game_end'
  | 'resign'
  | 'drill_natural_end'
  | 'accuracy_fail'
  | 'drill_leave'

/** Which `/moves` path emitted an upload (g-upload-observe). */
export type UploadKind =
  | 'final_full'
  | 'incremental'
  | 'revert'
  | 'late_eval_repair'

export type LineProofVerdict =
  | 'passed'
  | 'wrong_row_count'
  | 'coordinate_mismatch'
  | 'nonstandard_start'
  | 'illegal_or_discontinuous_line'

/**
 * Mint a client-generated correlation id for a request. Unlike the server id
 * (read off the response, absent on a timeout), this is attached to EVERY
 * outcome — including a timed-out request that never got a response — so a
 * client timeout can still be joined to the server's durable upload receipt.
 */
export const newClientRequestId = (): string => crypto.randomUUID()

/** `document.visibilityState` when defined (guards non-DOM/test runtimes). */
const readVisibilityState = (): string | undefined =>
  typeof document !== 'undefined' ? document.visibilityState : undefined

/**
 * Optional per-request telemetry threaded through `requestJson` and attached to
 * the `api_request_client` event on ALL outcome branches. Every field is
 * optional; an absent field is emitted as null. `clientRequestId` additionally
 * injects the `X-Client-Request-ID` request header so the server can key its
 * durable receipt on the same id.
 */
export interface ApiRequestTelemetry {
  uploadKind?: UploadKind
  clientRequestId?: string
  terminalAction?: TerminalAction | null
  moveCount?: number
  /** Actual transmitted UTF-8 byte length of the serialized body. */
  payloadBytes?: number
  /** The deadline that constructed the request's timeout (final_full only). */
  deadlineMs?: number
  /** `document.visibilityState` captured at call time (before the fetch). */
  visibilityStateStart?: string
}

/**
 * Emit exactly one `api_request_client` event for the FINAL outcome of one
 * logical request (never per retry attempt). No-ops when analytics is disabled.
 * Client-side timing complements the server's `api_request`: it also sees
 * retries, timeouts, offline, and CORS failures the server never records.
 */
export const reportApiRequest = (params: {
  url: string
  method: string
  /** HTTP status, or 0 when the request never reached a response. */
  status: number
  ok: boolean
  durationMs: number
  attempts: number
  errorKind?: ApiRequestErrorKind
  /** Server-echoed request id, or null when no response was received. */
  requestId?: string | null
  /** Correlation/upload telemetry; absent for most requests. */
  telemetry?: ApiRequestTelemetry
}): void => {
  const t = params.telemetry
  // Read visibility at EMIT for the end state; only meaningful alongside a start.
  const visibilityEnd = t ? readVisibilityState() : undefined
  captureEvent('api_request_client', {
    route: normalizeApiPath(params.url),
    method: params.method,
    status: params.status,
    ok: params.ok,
    duration_ms: Math.round(params.durationMs),
    attempts: params.attempts,
    error_kind: params.errorKind ?? null,
    request_id: params.requestId ?? null,
    upload_kind: t?.uploadKind ?? null,
    client_request_id: t?.clientRequestId ?? null,
    terminal_action: t?.terminalAction ?? null,
    move_count: t?.moveCount ?? null,
    payload_bytes: t?.payloadBytes ?? null,
    deadline_ms: t?.deadlineMs ?? null,
    visibility_state_start: t?.visibilityStateStart ?? null,
    visibility_state_end: visibilityEnd ?? null,
    // A tab hidden mid-request: start !== end. Null unless both are known.
    visibility_changed:
      t?.visibilityStateStart != null && visibilityEnd != null
        ? t.visibilityStateStart !== visibilityEnd
        : null,
  })
}
// -------------------------------------------------------------------

/**
 * Get headers for authenticated API requests, including JWT token if available.
 */
const getAuthHeaders = (): Record<string, string> => {
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  return {
    'Content-Type': 'application/json',
    ...(token && { Authorization: `Bearer ${token}` }),
  }
}

type ApiErrorEnvelope = {
  detail?: string
  error?: {
    code?: string
    message?: string
    details?: unknown
    retryable?: boolean
  }
}

export class ApiError extends Error {
  status: number
  code: string
  details: unknown
  retryable: boolean
  /** Parsed `Retry-After` header in milliseconds, when present and parseable. */
  retryAfterMs?: number

  constructor(
    message: string,
    options: {
      status: number
      code?: string
      details?: unknown
      retryable?: boolean
      retryAfterMs?: number
    },
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = options.status
    this.code = options.code ?? `http_${options.status}`
    this.details = options.details
    this.retryable =
      options.retryable ?? (options.status === 429 || options.status >= 500)
    this.retryAfterMs = options.retryAfterMs
  }
}

/** Terminal replay expiry, classified from the actual server envelope. */
export const isOpponentSessionExpired = (error: unknown): boolean =>
  error instanceof ApiError && error.status === 410 &&
  errorCodeOf(error) === 'OPPONENT_SESSION_EXPIRED'

/**
 * Type guard to read a backend `error_code` off an unknown error.
 * Backend conflict responses carry `{ error: { details: { error_code } } }`,
 * surfaced here as `ApiError.details`.
 */
export const errorCodeOf = (err: unknown): string | undefined => {
  if (
    err instanceof ApiError &&
    err.details &&
    typeof err.details === 'object' &&
    'error_code' in err.details
  ) {
    return (err.details as { error_code?: string }).error_code
  }
  return undefined
}

/**
 * Parse a `Retry-After` header value into milliseconds.
 * Supports both delta-seconds (e.g. "120") and an HTTP-date (RFC 1123).
 * Returns undefined when absent or unparseable.
 */
const parseRetryAfterMs = (headerValue: string | null): number | undefined => {
  if (!headerValue) return undefined
  const trimmed = headerValue.trim()
  if (/^\d+$/.test(trimmed)) {
    return Number(trimmed) * 1000
  }
  const dateMs = Date.parse(trimmed)
  if (!Number.isNaN(dateMs)) {
    return Math.max(0, dateMs - Date.now())
  }
  return undefined
}

const delay = async (ms: number): Promise<void> =>
  new Promise((resolve) => setTimeout(resolve, ms))

/**
 * Read an error response's body, tolerating a malformed/empty one (a non-2xx with
 * unparseable JSON is still an `http` outcome, so the envelope is simply absent).
 *
 * An ABORT rejection is deliberately NOT swallowed: a 4xx/5xx whose body stalls
 * past the deadline is a `timeout`, and burying it here would report it as `http`
 * and drop it out of the measured cohort exactly as the success path once did.
 * The caller classifies the rethrown reason against the live signal.
 */
const parseJsonSafely = async (
  response: Response,
): Promise<ApiErrorEnvelope | null> => {
  try {
    return (await response.json()) as ApiErrorEnvelope
  } catch (error) {
    const name = (error as { name?: unknown } | null)?.name
    if (name === 'AbortError' || name === 'TimeoutError') throw error
    return null
  }
}

const getErrorMessage = (
  payload: ApiErrorEnvelope | null,
  fallback: string,
  statusText: string,
): string => {
  if (payload?.error?.message) return payload.error.message
  if (payload?.detail) return payload.detail
  return `${fallback}: ${statusText}`
}

const createApiError = async (
  response: Response,
  fallbackMessage: string,
): Promise<ApiError> => {
  const payload = await parseJsonSafely(response)
  const message = getErrorMessage(payload, fallbackMessage, response.statusText)
  const retryAfterHeader =
    typeof response.headers?.get === 'function'
      ? response.headers.get('Retry-After')
      : null
  return new ApiError(message, {
    status: response.status,
    code: payload?.error?.code,
    details: payload?.error?.details,
    retryable: payload?.error?.retryable,
    retryAfterMs: parseRetryAfterMs(retryAfterHeader),
  })
}

// ---- Sign-in and access-token renewal -----------------------------
// Here rather than in a module of its own: this needs `reportApiRequest` and the
// base URL, and `requestJson` needs this.

export interface AuthResponse {
  token: string
  user_id: number
  username: string
}

export class AuthError extends Error {
  status: number

  constructor(
    message: string,
    status: number,
  ) {
    super(message)
    this.status = status
  }
}

type AuthFetchResult =
  | { ok: true; data: AuthResponse }
  | { ok: false; status: number; errorBody: { detail?: string } }

/**
 * The auth fetches bypass `requestJson` (they raise `AuthError` with a status
 * the init flow branches on, and never retry), so this thin wrapper adds the
 * SAME `api_request_client` timing capture without duplicating retry semantics.
 * It returns a discriminated result so each caller keeps its own error
 * type/message; at most one event is emitted per call (success only after the
 * body parses — a parse failure is reported as `parse`, not a success).
 */
export const requestAuth = async (
  url: string,
  init: RequestInit,
): Promise<AuthFetchResult> => {
  const method = init.method ?? 'GET'
  const start = performance.now()

  let response: Response
  try {
    response = await fetch(url, init)
  } catch (error) {
    reportApiRequest({
      url,
      method,
      status: 0,
      ok: false,
      durationMs: performance.now() - start,
      attempts: 1,
      errorKind: classifyNetworkError(error),
    })
    throw error
  }

  if (!response.ok) {
    const errorBody = (await response.json().catch(() => ({}))) as { detail?: string }
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: false,
      durationMs: performance.now() - start,
      attempts: 1,
      errorKind: 'http',
      requestId: readRequestId(response),
    })
    return { ok: false, status: response.status, errorBody }
  }

  try {
    const data = (await response.json()) as AuthResponse
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: true,
      durationMs: performance.now() - start,
      attempts: 1,
      requestId: readRequestId(response),
    })
    return { ok: true, data }
  } catch (error) {
    const errorKind = classifyBodyReadError(error, init.signal)
    if (errorKind) {
      reportApiRequest({
        url,
        method,
        status: response.status,
        ok: false,
        durationMs: performance.now() - start,
        attempts: 1,
        errorKind,
        requestId: readRequestId(response),
      })
    }
    throw error
  }
}

/**
 * Call the login API
 */
export const apiLogin = async (
  username: string,
  password: string,
  signal?: AbortSignal,
): Promise<AuthResponse> => {
  const result = await requestAuth(`${API_BASE_URL}/api/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
    signal,
  })

  if (!result.ok) {
    throw new AuthError(result.errorBody.detail || 'Login failed', result.status)
  }

  return result.data
}

/** One hung login must not hold up every request behind it. */
const RENEWAL_TIMEOUT_MS = 15_000
/** Renew in the background once less than this remains. */
const RENEWAL_WINDOW_MS = 24 * 60 * 60 * 1000
/** The server allows no leeway, so a token this close to expiry counts as expired. */
const EXPIRY_MARGIN_MS = 60_000
const UNAVAILABLE_THROTTLE_MS = 10_000
const SETTLED_THROTTLE_MS = 5 * 60_000
/** A token refused this soon after its login does not earn another login yet. */
const REFUSED_NEW_TOKEN_THROTTLE_MS = 10_000

export type RenewalResult =
  /** The new token is stored. */
  | { status: 'renewed'; response: AuthResponse }
  /** The credentials belong to another account than the token. Nothing stored. */
  | { status: 'mismatch'; response: AuthResponse }
  /**
   * While the login was pending the credentials changed, or it failed after the
   * token was replaced. Nothing stored; what storage holds now counts.
   */
  | { status: 'superseded' }
  /** There are no credentials, or the server refused them. */
  | { status: 'rejected' }
  /**
   * The login got no usable answer, or the server refused the token from a login
   * moments ago. Either may pass; the credentials may still be good.
   */
  | { status: 'unavailable'; error: unknown; timedOut: boolean }

type RenewalListener = (response: AuthResponse) => void

let renewalInFlight: Promise<RenewalResult> | null = null
let renewalListener: RenewalListener | null = null
/** The last outcome a request or claim saw, valid only while `token` is stored. */
let lastRenewal: {
  token: string | null
  status: RenewalResult['status']
  at: number
} | null = null

export const __resetAuthRenewalForTests = (): void => {
  renewalInFlight = null
  renewalListener = null
  lastRenewal = null
}

/**
 * Call `listener` once, with the login response, the next time a renewal stores
 * a token. There is a single slot; null empties it.
 */
export const onNextTokenRenewal = (listener: RenewalListener | null): void => {
  renewalListener = listener
}

const performRenewal = async (): Promise<RenewalResult> => {
  const rawCredentials = localStorage.getItem(AUTH_STORAGE_KEYS.credentials)
  const oldToken = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  const credentials = getStoredCredentials()
  if (!credentials) return { status: 'rejected' }

  const signal = AbortSignal.timeout(RENEWAL_TIMEOUT_MS)
  let response: AuthResponse | null = null
  let error: unknown
  try {
    response = await apiLogin(credentials.username, credentials.password, signal)
  } catch (loginError) {
    error = loginError
  }

  // A logout, login or claim in any tab has decided the account since, so
  // neither a token nor a refusal for the old credentials means anything now.
  // Nor does a failure once another login has replaced the token.
  if (
    localStorage.getItem(AUTH_STORAGE_KEYS.credentials) !== rawCredentials ||
    (!response && localStorage.getItem(AUTH_STORAGE_KEYS.token) !== oldToken)
  ) {
    return { status: 'superseded' }
  }

  if (!response) {
    if (error instanceof AuthError && error.status === 401) {
      return { status: 'rejected' }
    }
    return {
      status: 'unavailable',
      error,
      timedOut: classifyBodyReadError(error, signal) === 'timeout',
    }
  }

  // A game must not switch accounts midway.
  const oldPayload = oldToken ? readTokenPayload(oldToken) : null
  if (oldPayload && Number(oldPayload.sub) !== response.user_id) {
    return { status: 'mismatch', response }
  }

  localStorage.setItem(AUTH_STORAGE_KEYS.token, response.token)
  const listener = renewalListener
  renewalListener = null
  listener?.(response)
  return { status: 'renewed', response }
}

/**
 * Replace the stored token by logging in with the stored credentials. Concurrent
 * callers share one login. Never deletes credentials and never registers.
 */
export const renewAccessToken = (): Promise<RenewalResult> => {
  renewalInFlight ??= performRenewal().finally(() => {
    renewalInFlight = null
  })
  return renewalInFlight
}

/** Why a token needs replacing: by the local clock, or because the server said so. */
type RenewalReason = 'expiring' | 'expired' | 'refused'

const isRenewalThrottled = (token: string, reason: RenewalReason): boolean => {
  if (!lastRenewal || lastRenewal.token !== token) return false
  const elapsed = Date.now() - lastRenewal.at
  // Negative: the clock was set back, so the saved time says nothing.
  if (elapsed < 0) return false
  if (lastRenewal.status === 'unavailable') {
    // Without a usable token the request cannot succeed anyway, so another try
    // costs little and recovers as soon as the network does.
    return reason === 'expiring' && elapsed < UNAVAILABLE_THROTTLE_MS
  }
  if (lastRenewal.status === 'renewed' && reason === 'refused') {
    return elapsed < REFUSED_NEW_TOKEN_THROTTLE_MS
  }
  return elapsed < SETTLED_THROTTLE_MS
}

const renewAndRemember = async (): Promise<RenewalResult> => {
  const result = await renewAccessToken()
  if (result.status !== 'superseded') {
    lastRenewal = {
      token: localStorage.getItem(AUTH_STORAGE_KEYS.token),
      status: result.status,
      at: Date.now(),
    }
  }
  return result
}

/** Settle with `promise`, or with undefined as soon as `signal` aborts. */
const raceAbort = async <T>(
  promise: Promise<T>,
  signal?: AbortSignal | null,
): Promise<T | undefined> => {
  if (!signal) return promise
  let onAbort: () => void = () => {}
  const aborted = new Promise<undefined>((resolve) => {
    onAbort = () => resolve(undefined)
    signal.addEventListener('abort', onAbort)
  })
  try {
    return await Promise.race([promise, aborted])
  } finally {
    signal.removeEventListener('abort', onAbort)
  }
}

/**
 * Keep the stored token usable. Returns undefined SYNCHRONOUSLY when there is
 * nothing to wait for, so ordinary requests keep their timing: the token is
 * fresh, or it is in its last day and is being renewed in the background.
 *
 * An expired token returns a promise for the renewal's outcome, or for undefined
 * when `signal` aborts first.
 */
export const ensureFreshToken = (
  signal?: AbortSignal | null,
): Promise<RenewalResult | undefined> | undefined => {
  if (signal?.aborted) return undefined
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  const payload = token ? readTokenPayload(token) : null
  if (!token || !payload) return undefined

  const remainingMs = payload.exp * 1000 - Date.now()
  // Negated so that a payload without a usable `exp` counts as fresh.
  if (!(remainingMs <= RENEWAL_WINDOW_MS)) return undefined

  const expired = remainingMs < EXPIRY_MARGIN_MS
  if (isRenewalThrottled(token, expired ? 'expired' : 'expiring')) return undefined

  const renewal = renewAndRemember()
  if (expired) return raceAbort(renewal, signal)
  void renewal
  return undefined
}

/**
 * Replace a token the server answered with a 401 although it has not expired, as
 * after a change of the signing key. Resolves with undefined when there is
 * nothing to do: the stored token is already another one, its credentials were
 * refused recently, or `signal` aborted. Afterwards, compare what is stored with
 * `token` to see whether sending again makes sense.
 */
export const replaceRefusedToken = async (
  token: string,
  signal?: AbortSignal | null,
): Promise<RenewalResult | undefined> => {
  if (signal?.aborted) return undefined
  if (localStorage.getItem(AUTH_STORAGE_KEYS.token) !== token) return undefined
  // Without a readable account, a login could switch accounts unnoticed.
  if (!readTokenPayload(token)) return undefined
  if (isRenewalThrottled(token, 'refused')) {
    if (lastRenewal?.status !== 'renewed') return undefined
    // The credentials just worked, so this is not final: the signing key may be
    // changing right now.
    return {
      status: 'unavailable',
      error: new Error('Could not renew sign-in. Try again in a few seconds.'),
      timedOut: false,
    }
  }
  return raceAbort(renewAndRemember(), signal)
}

const bearerTokenOf = (init: RequestInit): string =>
  (init.headers as Record<string, string>).Authorization.replace(/^Bearer /, '')

/**
 * `init` with the token stored now, provided it belongs to the account the
 * request was made for: one account's write is never sent as another's.
 */
const withStoredToken = (init: RequestInit): RequestInit => {
  const headers = init.headers as Record<string, string>
  const original = readTokenPayload(bearerTokenOf(init))
  const token = localStorage.getItem(AUTH_STORAGE_KEYS.token)
  const stored = token ? readTokenPayload(token) : null
  if (!original || !stored || stored.sub !== original.sub) return init
  return { ...init, headers: { ...headers, Authorization: `Bearer ${token}` } }
}
// -------------------------------------------------------------------

const requestJson = async <T>(
  url: string,
  init: RequestInit,
  options?: {
    retries?: number
    fallbackMessage?: string
    telemetry?: ApiRequestTelemetry
    /** False: send the given token as it is, and let a 401 be final. */
    renewAuth?: boolean
  },
): Promise<T> => {
  const retries = options?.retries ?? 0
  const method = init.method ?? 'GET'
  const fallbackMessage =
    options?.fallbackMessage ?? `Request failed: ${method} ${url}`
  const telemetry = options?.telemetry
  // Inject the client correlation id as a request header so the server keys its
  // durable receipt on the SAME id the client event carries. Merged as a plain
  // object (all callers pass object headers); a set id is a load-bearing join key.
  const requestInit: RequestInit = telemetry?.clientRequestId
    ? {
        ...init,
        headers: {
          ...(init.headers as Record<string, string> | undefined),
          'X-Client-Request-ID': telemetry.clientRequestId,
        },
      }
    : init
  const renewsAuth =
    options?.renewAuth !== false &&
    Boolean((init.headers as Record<string, string> | undefined)?.Authorization)
  // Span the whole logical request (across retries and token renewal) so
  // duration/attempts reflect what the caller actually waited for.
  const start = performance.now()
  const renewalUnavailable = () =>
    new ApiError(`${fallbackMessage}: could not renew sign-in`, {
      status: 0,
      code: 'auth_renewal_unavailable',
      retryable: true,
    })
  // Replacing a refused token earns one more attempt, on top of the retries.
  let lastAttempt = retries
  let resentWithNewToken = false

  for (let attempt = 0; attempt <= lastAttempt; attempt += 1) {
    const attempts = attempt + 1

    let attemptInit = requestInit
    if (renewsAuth) {
      const wait = ensureFreshToken(init.signal)
      const renewal = wait ? await wait : undefined
      if (renewal?.status === 'unavailable') {
        // Sending the expired token would earn a 401, which callers treat as
        // final. A login that timed out is not retried: the caller has waited
        // long enough.
        if (attempt < lastAttempt && !renewal.timedOut) {
          await delay(RETRY_BASE_DELAY_MS * 2 ** attempt)
          continue
        }
        reportApiRequest({
          url,
          method,
          status: 0,
          ok: false,
          durationMs: performance.now() - start,
          attempts,
          errorKind: renewal.timedOut ? 'timeout' : 'network',
          telemetry,
        })
        throw renewalUnavailable()
      }
      // A retry needs this even when it did not wait: another request may have
      // renewed the token during the backoff.
      if (wait || attempt > 0) attemptInit = withStoredToken(requestInit)
    }

    let response: Response
    try {
      response = await fetch(url, attemptInit)
    } catch (error) {
      // Network-level failure (offline, DNS, CORS, timeout) — the server never
      // answered. Retry transient ones; report only the final outcome. A
      // deliberate cancellation is not an outcome, so it is never reported.
      if (attempt < lastAttempt) {
        await delay(RETRY_BASE_DELAY_MS * 2 ** attempt)
        continue
      }
      if (!isAbortError(error)) {
        reportApiRequest({
          url,
          method,
          status: 0,
          ok: false,
          durationMs: performance.now() - start,
          attempts,
          errorKind: classifyNetworkError(error),
          telemetry,
        })
      }
      throw error
    }

    if (response.ok) {
      // Capture success only AFTER the body parses — a parse failure is NOT a
      // successful request, so report it as `parse` rather than swallowing it.
      try {
        const parsed = (await response.json()) as T
        reportApiRequest({
          url,
          method,
          status: response.status,
          ok: true,
          durationMs: performance.now() - start,
          attempts,
          requestId: readRequestId(response),
          telemetry,
        })
        return parsed
      } catch (bodyError) {
        // fetch() already resolved at the headers, so a deadline expiring while
        // the body streams rejects HERE — classify by the abort reason so it
        // lands in the timeout cohort rather than masquerading as `parse`.
        const errorKind = classifyBodyReadError(bodyError, requestInit.signal)
        if (errorKind) {
          reportApiRequest({
            url,
            method,
            status: response.status,
            ok: false,
            durationMs: performance.now() - start,
            attempts,
            errorKind,
            // Kept even for a late timeout: a real status plus a server request
            // id prove the server answered, which is the strongest client-side
            // evidence the write committed.
            requestId: readRequestId(response),
            telemetry,
          })
        }
        throw bodyError
      }
    }

    let apiError: ApiError
    try {
      apiError = await createApiError(response, fallbackMessage)
    } catch (bodyError) {
      // The error body stalled past the deadline. Same rule as the success path:
      // the abort — not the status — is the outcome, so it belongs in the timeout
      // cohort. No retry either; the signal is already spent.
      const errorKind = classifyBodyReadError(bodyError, requestInit.signal)
      if (errorKind) {
        reportApiRequest({
          url,
          method,
          status: response.status,
          ok: false,
          durationMs: performance.now() - start,
          attempts,
          errorKind,
          requestId: readRequestId(response),
          telemetry,
        })
      }
      throw bodyError
    }
    let errorKind: ApiRequestErrorKind = 'http'
    if (response.status === 401 && renewsAuth) {
      // The server checks the token before it runs a route, so nothing has
      // happened yet and sending a write again cannot repeat it.
      const refused = bearerTokenOf(attemptInit)
      // One replacement per request, however long the second answer took.
      const renewal = resentWithNewToken
        ? undefined
        : await replaceRefusedToken(refused, init.signal)
      if (resentWithNewToken || renewal?.status === 'unavailable') {
        // As with an expired token: not the final 401, so callers keep the write.
        const timedOut = renewal?.status === 'unavailable' && renewal.timedOut
        if (attempt < lastAttempt && !timedOut) {
          await delay(RETRY_BASE_DELAY_MS * 2 ** attempt)
          continue
        }
        apiError = renewalUnavailable()
        // The status stays: the server did answer this request.
        if (timedOut) errorKind = 'timeout'
      } else if (
        // Once the signal has aborted, the next fetch rejects with its reason.
        init.signal?.aborted ||
        bearerTokenOf(withStoredToken(attemptInit)) !== refused
      ) {
        resentWithNewToken = true
        lastAttempt += 1
        continue
      }
    } else if (attempt < lastAttempt && apiError.retryable) {
      await delay(RETRY_BASE_DELAY_MS * 2 ** attempt)
      continue
    }
    reportApiRequest({
      url,
      method,
      status: response.status,
      ok: false,
      durationMs: performance.now() - start,
      attempts,
      errorKind,
      requestId: readRequestId(response),
      telemetry,
    })
    throw apiError
  }

  throw new Error('Unexpected retry loop exit')
}

interface StartGameRequest {
  engine_elo: number
  player_color: 'white' | 'black'
}

// ---- Drill types --------------------------------------------------
export type DrillRouteMode = 'auto' | 'prefer_line'
export type DrillStrictness = 'lenient' | 'standard' | 'strict'
export type DrillSessionState =
  | 'active'
  | 'root_reached'
  | 'failed'
  | 'abandoned'
  | 'converted'

export interface DrillStartRequest {
  opening_key: string
  player_color: 'white' | 'black'
  engine_elo: number
  strictness: DrillStrictness
  // Always required on new drills — the slider always produces a value.
  // The response type has strictness_cp? because legacy sessions may lack it.
  strictness_cp: number
  // Saved route from the standard start; required for prefer_line.
  line?: string[]
  route_mode?: DrillRouteMode
  /** Ask the server to pick the opponent reply to practise. The opening above is then
   *  the one it is picked under. Never sent with a retry, which keeps its own reply. */
  schedule?: DrillSchedule
  /** "Retry this line": replay the opponent moves of this earlier drill. */
  retry_of_session_id?: string
}

/** A position below the chosen opening that narrows what may be picked. */
export interface DrillFocus {
  fen: string
  /** From the starting position. */
  line: string[]
}

/** One way to reach an opponent reply, as the reply tree lists it. */
export interface DrillReplyPick {
  parent_fen: string
  uci: string
  /** From the starting position to `parent_fen`. */
  line: string[]
}

export type DrillSchedule =
  | { kind: 'next'; focus: DrillFocus | null }
  /** The player chose the reply. The focus is what later picks stay inside. */
  | { kind: 'explicit'; reply: DrillReplyPick; focus: DrillFocus | null }

/** The opponent reply a scheduled drill practises, and what it was picked under. */
export interface DrillAssignment {
  /** The opening the player chose. It stays the same from one reply to the next. */
  anchor: OpeningRootItem & { line: string[] | null; route_mode: DrillRouteMode }
  focus: DrillFocus | null
  /** Why the opening itself is drilled. Null when a reply was picked. */
  fallback_reason:
    | 'no_book_replies'
    | 'no_known_move'
    | 'anchor_off_book'
    | 'no_valid_route'
    | null
  /** Null when there was nothing to pick, and the opening itself is drilled. */
  target: {
    position_fen: string
    parent_fen: string
    uci: string
    san: string
    name: string
  } | null
  /** The whole drilled line from the starting position. */
  route: string[] | null
  /** The moves to the target from the starting position, both sides. */
  guide_sans: string[]
}

export interface DrillClearRequest {
  /** The player ply that was just graded pass. */
  cleared_ply: number
  /** The opponent move that started the three accepted moves. */
  reply?: { parent_fen: string; uci: string }
}

/** What the player has achieved from one position, and whether to retry it. */
export interface DrillVariationProgress {
  /** Capped at a clear, which is 3. */
  best_run: number
  clear_count: number
  /** Independent of the rest: a cleared reply can still have been missed since. */
  missed_last_time: boolean
}

export interface DrillClearOutcome {
  /** The drill's target, or the position after the book reply that was cleared. */
  position_fen: string
  /** False when an earlier request had already saved it. Never celebrate those. */
  is_new: boolean
  kind: 'first' | 'recovery' | 'return' | 'repeat'
  /** Since the previous clear. Null when there was none, or its time is unknown. */
  elapsed_seconds: number | null
  progress: DrillVariationProgress
}

export interface DrillClearResponse {
  session_id: string
  drill_cleared_at: string
  /** Only for the move that finishes the line. Older servers omit both outcomes. */
  finish?: DrillClearOutcome | null
  /** The book reply three player moves back, when it was one. */
  variation?: DrillClearOutcome | null
}

export interface DrillProgressResponse {
  session_id: string
  /** By position, from earlier drills of this color. An absent position is new. */
  variations: Record<string, DrillVariationProgress>
}

/** The version of the reply tree this browser can show. */
export const REPLY_TREE_VERSION = 1

/** One opponent reply, on one way to it. The same position can appear again elsewhere. */
export interface DrillTreeReply {
  id: string
  /** With its move number, "7.f4". */
  san: string
  position_fen: string
  progress: DrillVariationProgress
  pick: DrillReplyPick
  /** Both sides' numbered moves from the opening through this reply. */
  preview: string
  /** Whether a drill of this reply can keep the focus the tree was read under. */
  within_focus: boolean
  child_group_ids: string[]
  /** Some of what follows was left out of the response. */
  children_truncated: boolean
  /** Null when nothing can be practised below this reply, for the reason beside it. */
  focus_option: DrillFocus | null
  focus_unavailable_reason: 'no_book_replies' | 'no_known_move' | null
}

/** Every eligible opponent reply to one position. */
export interface DrillTreeGroup {
  id: string
  /** Null for a decision at the opening itself. */
  parent_reply_id: string | null
  decision_fen: string
  /** The player's move that led here, "6...e6". Null when the opponent moves first. */
  player_move: string | null
  /** Whole-group counts, even when replies below were left out. */
  cleared: number
  total: number
  replies: DrillTreeReply[]
}

export type DrillTreeEmptyReason =
  | 'anchor_off_book'
  | 'anchor_unavailable'
  | 'no_book_replies'
  | 'no_known_move'

/** The replies below the chosen opening, and what the player has achieved on each. */
export interface DrillReplyTree {
  version: number
  session_id: string
  player_color: string
  anchor: OpeningRootItem & { line: string[] | null; route_mode: DrillRouteMode }
  focus: DrillFocus | null
  /** The groups at the opening first, then level by level. */
  groups: DrillTreeGroup[]
  /** The decisions this drill passed, up to its last accepted move. */
  played_group_ids: string[]
  truncated: boolean
  root_truncated: boolean
  empty_reason: DrillTreeEmptyReason | null
}

export interface DrillSessionContract {
  session_id: string
  mode: string
  drill_state: DrillSessionState
  // Older servers omit this; only an auto request accepts that omission.
  route_mode?: DrillRouteMode
  opening_key: string
  opening_name: string
  opening_family: string
  eco: string | null
  depth: number
  player_color: string
  engine_elo: number
  strictness: string
  strictness_cp: number | null
  is_rated: boolean
  rated_start_ply: number | null
  normal_started_at: string | null
  converted_at: string | null
  move_line_revision: number
  terminal_reason?: 'off_route' | 'accuracy' | 'natural_end' | null
  opening_score_changes?: OpeningScoreDeltaItem[] | null
  /** From /start only. Longest earlier run at the same or a tighter limit. Older
   *  servers omit it, and then neither the best nor Retry can be offered. */
  best_run?: number | null
  /** Null for a drill the server did not schedule. Older servers omit it. */
  assignment?: DrillAssignment | null
  /** Which reply tree the server can send. Older servers omit it and have none. */
  reply_tree_version?: number
}

export type DrillRouteStatus = 'on_route' | 'root_reached' | 'failed'

export interface DrillRouteSuggestion {
  uci: string
  san: string
  resulting_fen: string
  plies_to_target: number
}

export interface DrillRouteFailure {
  played_move_uci: string | null
  played_move_san: string | null
  correction_fen: string
  reason?: 'off_route' | 'accuracy'
}

export interface DrillRouteCheckResponse {
  status: DrillRouteStatus
  current_fen: string
  target_fen: string
  suggestions: DrillRouteSuggestion[]
  failure: DrillRouteFailure | null
  /** The session's evidence boundary, once confirmation has stamped it. */
  drill_root_reached_ply?: number | null
  /** Scheduled drills on route only: the moves still needed from `current_fen`. */
  guide_sans?: string[] | null
}

export interface DrillRouteMetadata {
  /**
   * Serving is not a transition. `root_pending` means applying this move lands on
   * the drill root but nothing is root-reached yet — only a confirmed route-check
   * advances drill state. `root_reached` is route-check's vocabulary, not this one's.
   */
  status: 'on_route' | 'root_pending'
  target_fen: string
  resulting_fen: string
  plies_to_target: number
  /**
   * True exactly when applying this move lands on the drill root. The client must
   * CONFIRM before treating the drill as root-reached.
   */
  reaches_root: boolean
}

export interface OpeningRootItem {
  opening_key: string
  opening_name: string
  opening_family: string
  eco: string | null
  depth: number
}

export interface OpeningRootsListResponse {
  families: Array<{ family_name: string; roots: OpeningRootItem[] }>
  total_roots: number
  total_families: number
}
// ---- end drill types ----------------------------------------------

interface StartGameResponse {
  session_id: string
  engine_elo: number
  player_color?: 'white' | 'black'
  move_line_revision: number
}

interface EndGameRequest {
  session_id: string
  result: 'checkmate_win' | 'checkmate_loss' | 'resign' | 'draw' | 'abandon'
  pgn: string
  is_rated: boolean
  line_revision?: number | null
  discard_move_evidence?: boolean
}

export interface RatingChange {
  rating_before: number
  rating_after: number
  is_provisional: boolean
}

export type RatingScoreKey = 'elo' | 'chesscom' | 'lichess'

export interface RatingScore {
  rating: number
  rd?: number
  volatility?: number
  /** How the player's latest rated game was rated. */
  is_provisional: boolean
  /** How the next one will be. Only on a current Elo; absent from an older backend. */
  next_is_provisional?: boolean | null
}

export type RatingScores = {
  elo: RatingScore
  chesscom: RatingScore | null
  lichess: RatingScore | null
}

/**
 * One played opening's score change over a just-ended game or drill (g-xanz).
 * `before`/`after` are raw opening scores (same units the /openings cards show);
 * `delta` is `after - before` when both are known. `is_new` is true when the
 * opening was crossed for the first time this session (no baseline entry) — then
 * `before`/`delta` are null and only the after-score is shown.
 */
export interface OpeningScoreDeltaItem {
  opening_key: string
  opening_name: string
  opening_family: string
  eco: string | null
  depth: number
  before: number | null
  after: number | null
  delta: number | null
  is_new: boolean
}

interface EndGameResponse {
  session_id: string
  result: string
  ended_at: string
  rating: RatingChange | null
  scores?: RatingScores | null
  score_changes?: RatingScores | null
  scores_after?: RatingScores | null
  opening_score_changes?: OpeningScoreDeltaItem[] | null
}

export interface CurrentRatingResponse {
  current_rating: number
  is_provisional: boolean
  games_played: number
  scores?: RatingScores
}

export interface RatingPoint {
  timestamp: string
  rating: number
  is_provisional: boolean
  game_session_id: string
  scores?: RatingScores
}

export interface RatingHistoryResponse {
  ratings: RatingPoint[]
  current_rating: number
  games_played: number
  scores?: RatingScores
}

export type SessionMoveColor = 'white' | 'black'
export type SessionDecisionSource =
  | 'ghost_path'
  | 'backend_engine'
  | 'local_fallback'

import type { MoveClassification } from '../workers/analysisUtils'
import type { BrowserAnalysisProvenance } from '../types/analysis'
// Re-export MoveClassification so existing imports from api.ts keep working
export type { MoveClassification }

export interface SessionMoveUpload {
  move_number: number
  color: SessionMoveColor
  move_san: string
  fen_after: string
  eval_cp: number | null
  eval_mate: number | null
  best_move_san: string | null
  best_move_eval_cp: number | null
  // RAW mover-relative loss (uncapped). Backend projects it two ways: RAW into
  // analysis_cache (clamp_delta_nonneg, session.py) and NORMALIZED 0..1000 into
  // session_moves (centipawn_loss, session.py) — must stay raw.
  eval_delta: number | null
  classification: MoveClassification | null
  fen_before: string | null
  move_uci: string | null
  best_move_uci: string | null
  /** Root best-move principal variation (UCI). Starts with best_move_uci. */
  best_line_uci?: string[] | null
  decision_source: SessionDecisionSource | null
  target_blunder_id: number | null
  /** True only for a deterministic terminal score synthesized by the client. */
  synthetic_terminal_eval?: boolean
  /**
   * This device's own search provenance for THIS move (g-mk1d). Present only for
   * an honest raw worker tuple; null/absent for cache-sourced, canonically
   * reconciled, time-truncated, or legacy rows — the backend then stamps
   * `browser-game-v1` with no strength claim, exactly as before.
   *
   * Rides INSIDE the move payload rather than at request level on purpose: the
   * deferred evidence scheduler coalesces per (move_number, color) slot with
   * last-write-wins, so a request-level value would have no defined coalescing
   * rule and could mis-stamp rows from a different upload.
   */
  provenance?: BrowserAnalysisProvenance | null
}

interface SessionMovesRequest {
  moves: SessionMoveUpload[]
  /**
   * When false, the backend SKIPS the expensive blunder-opportunity recompute
   * for this upload (g-y90g). Mid-game incremental uploads send false; only the
   * final, complete upload sends true (or omits it — backend defaults to true).
   * Omitted from the body when undefined so callers that don't care get the
   * backend default.
   */
  recompute_opportunity?: boolean
  /**
   * Sent ONLY on the end-of-session `final_full` upload (g-upload-observe). Its
   * PRESENCE is how the server identifies a final_full upload and gates the
   * durable receipt write; the incremental and revert uploads omit it. Omitted
   * from the body when undefined so those uploads send the exact shape they always
   * have.
   */
  terminal_action?: TerminalAction
  /**
   * Sent only by `late_eval_repair`. The backend requires a committed
   * final_full receipt before applying it, which serializes the sparse patch
   * after a timed-out final request that may still be committing.
   */
  eval_repair?: boolean
  /** Exact final_full receipt this sparse repair must follow. */
  final_client_request_id?: string
  line_revision?: number
  opening_phase_protocol_version: 1
}

export interface SessionMovesResponse {
  moves_inserted: number
  drill_state?: DrillSessionState | null
  drill_terminal_reason?: 'off_route' | 'accuracy' | 'natural_end' | null
  line_revision: number
  line_proof_verdict?: LineProofVerdict | null
  opening_phase_protocol_version?: number | null
  opening_phase_probe_ply?: number | null
  opening_phase_probe_verdict?: OpeningBoundaryProofVerdict | null
  opening_middle_candidate_ply?: number | null
  opening_middle_ply?: number | null
  opening_delta_token?: string | null
  opening_phase_exhausted?: boolean
}

export interface TruncateSessionMovesResponse {
  line_revision: number
}

export type OpeningBoundaryProofVerdict =
  | 'passed'
  | 'wrong_row_count'
  | 'coordinate_mismatch'
  | 'nonstandard_start'
  | 'illegal_or_discontinuous_line'
  | 'exhausted'
  | 'capped'

export interface OpeningBoundaryResponse {
  line_revision: number
  probe_ply?: number | null
  opening_middle_candidate_ply?: number | null
  opening_middle_ply?: number | null
  opening_delta_token?: string | null
  exhausted: boolean
  state:
    | 'baseline_pending'
    | 'shadow_ready'
    | 'exhausted'
    | 'probe_not_ready'
    | 'capped'
  proof_verdict?: OpeningBoundaryProofVerdict | null
}

/**
 * Exact POST body for `POST /api/blunder`. Exported so the DecisionOwner,
 * `evaluateBlunderCandidate`, and the retry outbox can share one shape; the
 * outbox sends the same `idempotency_key` on every attempt so retries dedupe.
 */
export interface RecordBlunderRequest {
  session_id: string
  pgn: string
  fen: string
  user_move: string
  best_move: string
  eval_before: number
  eval_after: number
  idempotency_key?: string
}

interface ManualBlunderRequest {
  session_id: string
  pgn: string
  fen: string
  user_move: string
  best_move: string | null
  eval_before: number | null
  eval_after: number | null
}

interface BlunderResponse {
  blunder_id: number | null
  position_id: number
  positions_created: number
  is_new: boolean
}

export interface TargetBlunderSrs {
  last_reviewed_at: string | null
  created_at: string | null
  pass_count: number
  fail_count: number
  pass_streak: number
  // Targeted-session reach rate: sessions the ghost steered at this blunder in
  // the last 30 days, and how many of them reached it. These are the counters the
  // server SCORED this target on, so the current session — including the decision
  // that carried this payload — is excluded. Optional because this is a
  // hand-maintained PARTIAL mirror of the backend model (which also carries
  // opportunities_since_review and p_reach); the backend always sends them.
  targeted_30d?: number
  targeted_reached_30d?: number
}

interface NextOpponentMoveResponse {
  mode: 'ghost' | 'engine'
  move: { uci: string; san: string }
  target_blunder_id: number | null
  target_blunder_srs: TargetBlunderSrs | null
  target_fen: string | null
  decision_source: Exclude<SessionDecisionSource, 'local_fallback'>
  drill_route: DrillRouteMetadata | null
  // Opaque id of the server-side opponent_decisions row that recorded this decision
  // (g-ghost-target-server-record). Every served response carries one, including the
  // replays this endpoint returns for the `retries: 2` duplicates below. Root
  // confirmation sends it back to prove which decision the client actually applied.
  decision_id: string
  // Drills only: the position after this move when it is a book reply, in the form that
  // keys drill progress. Null for any other move; older servers omit it.
  book_reply_fen?: string | null
}

interface SrsReviewRequest {
  session_id: string
  blunder_id: number
  passed: boolean
  user_move: string
  eval_delta: number
  idempotency_key?: string
}

interface SrsReviewResponse {
  blunder_id: number
  pass_streak: number
  priority: number
  next_expected_review: string
}

/**
 * Fetch opening root families for drill selection.
 */
export const getOpeningRoots = async (): Promise<OpeningRootsListResponse> => {
  return requestJson<OpeningRootsListResponse>(
    `${API_BASE_URL}/api/openings/roots`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load opening roots' },
  )
}

/**
 * Start a new drill session.
 */
export const startDrill = async (
  req: DrillStartRequest,
): Promise<DrillSessionContract> => {
  return requestJson<DrillSessionContract>(
    `${API_BASE_URL}/api/drills/start`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify(req),
    },
    { fallbackMessage: 'Failed to start drill' },
  )
}

/**
 * Fetch an existing drill session contract.
 */
export const getDrill = async (sessionId: string): Promise<DrillSessionContract> => {
  return requestJson<DrillSessionContract>(
    `${API_BASE_URL}/api/drills/${sessionId}`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load drill session' },
  )
}

/** The last accepted ply travels with every terminal drill request that has one. */
const acceptedPlyField = (acceptedPly: number | null | undefined) =>
  acceptedPly == null ? {} : { accepted_ply: acceptedPly }

/**
 * Mark a post-root drill as failed after an accuracy mistake.
 */
export const failDrill = async (
  sessionId: string,
  terminalReason: 'accuracy' = 'accuracy',
  lineRevision?: number | null,
  outcome?: { acceptedPly: number | null; missLossCp: number | null },
): Promise<DrillSessionContract> => {
  return requestJson<DrillSessionContract>(
    `${API_BASE_URL}/api/drills/${sessionId}/fail`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify({
        terminal_reason: terminalReason,
        ...(lineRevision === undefined
          ? {}
          : {
              line_revision: lineRevision,
              discard_move_evidence: lineRevision === null,
            }),
        ...acceptedPlyField(outcome?.acceptedPly),
        ...(outcome?.missLossCp == null
          ? {}
          : { drill_miss_loss_cp: outcome.missLossCp }),
      }),
    },
    { fallbackMessage: 'Failed to record drill failure' },
  )
}

/**
 * Save a clear. The drill goes on: this changes neither its state nor its outcome.
 */
export const clearDrill = async (
  sessionId: string,
  request: DrillClearRequest,
): Promise<DrillClearResponse> => {
  return requestJson<DrillClearResponse>(
    `${API_BASE_URL}/api/drills/${sessionId}/clear`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify(request),
    },
    { fallbackMessage: 'Failed to save the clear' },
  )
}

/** The player's history before this drill. Read once per drill, never per move. */
export const getDrillProgress = async (
  sessionId: string,
): Promise<DrillProgressResponse> => {
  return requestJson<DrillProgressResponse>(
    `${API_BASE_URL}/api/drills/${sessionId}/progress`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load drill progress' },
  )
}

/** The replies below the drill's opening. The server refuses it while the drill is played. */
export const getDrillReplyTree = async (
  sessionId: string,
): Promise<DrillReplyTree> => {
  return requestJson<DrillReplyTree>(
    `${API_BASE_URL}/api/drills/${sessionId}/reply-tree`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load the replies' },
  )
}

export const checkDrillRoute = async (
  sessionId: string,
  request: {
    current_fen: string
    previous_fen?: string
    played_uci?: string
    /** Required route metadata. At the root this is a boundary claim. */
    current_ply: number
    /** The served decision whose move was applied. Confirms an OPPONENT arrival. */
    decision_id?: string
  },
  options?: { signal?: AbortSignal },
): Promise<DrillRouteCheckResponse> => {
  return requestJson<DrillRouteCheckResponse>(
    `${API_BASE_URL}/api/drills/${sessionId}/route-check`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify(request),
      signal: options?.signal,
    },
    { fallbackMessage: 'Failed to check drill route' },
  )
}

/**
 * End drill via natural game-over (checkmate/stalemate/draw).
 */
export const naturalEndDrill = async (
  sessionId: string,
  result: 'checkmate_win' | 'checkmate_loss' | 'draw',
  pgn: string,
  lineRevision?: number | null,
  acceptedPly?: number | null,
): Promise<DrillSessionContract> => {
  return requestJson<DrillSessionContract>(
    `${API_BASE_URL}/api/drills/${sessionId}/natural-end`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify({
        result,
        pgn,
        ...(lineRevision === undefined
          ? {}
          : {
              line_revision: lineRevision,
              discard_move_evidence: lineRevision === null,
            }),
        ...acceptedPlyField(acceptedPly),
      }),
    },
    { fallbackMessage: 'Failed to end drill' },
  )
}

/**
 * Abandon the current drill.
 */
export const abandonDrill = async (
  sessionId: string,
  lineRevision?: number | null,
  acceptedPly?: number | null,
): Promise<DrillSessionContract> => {
  return requestJson<DrillSessionContract>(
    `${API_BASE_URL}/api/drills/${sessionId}/abandon`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      ...(lineRevision === undefined
        ? {}
        : {
            body: JSON.stringify({
              line_revision: lineRevision,
              discard_move_evidence: lineRevision === null,
              ...acceptedPlyField(acceptedPly),
            }),
          }),
    },
    { fallbackMessage: 'Failed to abandon drill' },
  )
}
// -------------------------------------------------------------------

/**
 * Start a new game session
 */
export const startGame = async (
  engineElo: number = 1500,
  playerColor: StartGameRequest['player_color'] = 'white',
): Promise<StartGameResponse> => {
  return requestJson<StartGameResponse>(`${API_BASE_URL}/api/game/start`, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({
      engine_elo: engineElo,
      player_color: playerColor,
    } satisfies StartGameRequest),
  }, { fallbackMessage: 'Failed to start game' })
}

/**
 * End a game session
 */
export const endGame = async (
  sessionId: string,
  result: EndGameRequest['result'],
  pgn: string,
  isRated: boolean = true,
  lineRevision?: number | null,
): Promise<EndGameResponse> => {
  return requestJson<EndGameResponse>(`${API_BASE_URL}/api/game/end`, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({
      session_id: sessionId,
      result,
      pgn,
      is_rated: isRated,
      ...(lineRevision === undefined
        ? {}
        : {
            line_revision: lineRevision,
            discard_move_evidence: lineRevision === null,
          }),
    } satisfies EndGameRequest),
  }, { fallbackMessage: 'Failed to end game' })
}

/**
 * Fetch the user's current Elo rating.
 */
export const fetchCurrentRating = async (): Promise<CurrentRatingResponse> => {
  return requestJson<CurrentRatingResponse>(`${API_BASE_URL}/api/stats/current-rating`, {
    method: 'GET',
    headers: getAuthHeaders(),
  }, { fallbackMessage: 'Failed to fetch rating' })
}

/**
 * Fetch the user's rating history for a given time range.
 */
export const fetchRatingHistory = async (
  range: '7d' | '30d' | '90d' | 'all' = 'all',
): Promise<RatingHistoryResponse> => {
  return requestJson<RatingHistoryResponse>(
    `${API_BASE_URL}/api/stats/rating-history?range=${range}`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to fetch rating history' },
  )
}

/**
 * Options for `uploadSessionMoves`, a discriminated union on `uploadKind` so the
 * callers can never mix the wrong fields (g-upload-observe):
 *
 *  - `final_full` REQUIRES `terminalAction` + `deadlineMs`. The timeout is
 *    constructed HERE from `deadlineMs` (`AbortSignal.timeout`), so the recorded
 *    `deadline_ms` and the live signal cannot drift; the call site no longer
 *    builds its own signal.
 *  - `incremental` passes an external cancellation `signal` straight through.
 *  - `revert` has neither.
 *  - `late_eval_repair` uses the dedicated fail-closed `/moves/eval-repair`
 *    route, passes an external cancellation `signal`, carries no terminal
 *    action/deadline, and cannot request the expensive opportunity recompute.
 *
 * The union guarantees `deadlineMs`/`terminalAction` and `signal` are never both
 * present, so no signal-combining is ever needed.
 */
export type UploadSessionMovesOptions = {
  lineRevision?: number
} & (
  | {
      uploadKind: 'final_full'
      terminalAction: TerminalAction
      deadlineMs: number
      clientRequestId?: string
      recomputeOpportunity?: boolean
    }
  | {
      uploadKind: 'incremental'
      signal?: AbortSignal
      recomputeOpportunity?: boolean
    }
  | {
      uploadKind: 'revert'
      recomputeOpportunity?: boolean
    }
  | {
      uploadKind: 'late_eval_repair'
      finalClientRequestId: string
      signal?: AbortSignal
      recomputeOpportunity?: false
    }
)

/**
 * Upload analyzed session moves in a single batch.
 */
export const uploadSessionMoves = async (
  sessionId: string,
  moves: SessionMoveUpload[],
  options: UploadSessionMovesOptions,
): Promise<SessionMovesResponse> => {
  // Only include recompute_opportunity in the body when the caller specifies it,
  // so omitting it falls through to the backend default (true). Mid-game
  // incremental uploads pass false to skip the opportunity recompute (g-y90g).
  // terminal_action is sent ONLY on final_full — its presence is the server's
  // final_full discriminator and the receipt-write gate.
  const body: SessionMovesRequest = {
    moves,
    opening_phase_protocol_version: 1,
    ...(options.recomputeOpportunity === undefined
      ? {}
      : { recompute_opportunity: options.recomputeOpportunity }),
    ...(options.uploadKind === 'final_full'
      ? { terminal_action: options.terminalAction }
      : {}),
    ...(options.uploadKind === 'late_eval_repair'
      ? {
          eval_repair: true,
          final_client_request_id: options.finalClientRequestId,
        }
      : {}),
    line_revision: options.lineRevision,
  }
  // Serialize ONCE: reuse the exact bytes for the fetch body AND the measured
  // payload size. payloadBytes is the transmitted UTF-8 byte length (TextEncoder),
  // NOT JSON.stringify(body).length (UTF-16 code units — wrong for multi-byte).
  const bodyJson = JSON.stringify(body satisfies SessionMovesRequest)
  const payloadBytes = new TextEncoder().encode(bodyJson).byteLength
  const clientRequestId =
    options.uploadKind === 'final_full' && options.clientRequestId
      ? options.clientRequestId
      : newClientRequestId()

  // Exactly one signal source per case (no combining): final_full constructs its
  // own deadline here; incremental/late repair forward the external signal;
  // revert has none.
  const signal =
    options.uploadKind === 'final_full'
      ? AbortSignal.timeout(options.deadlineMs)
      : options.uploadKind === 'incremental' ||
          options.uploadKind === 'late_eval_repair'
        ? options.signal
        : undefined

  const telemetry: ApiRequestTelemetry = {
    uploadKind: options.uploadKind,
    clientRequestId,
    moveCount: moves.length,
    payloadBytes,
    terminalAction:
      options.uploadKind === 'final_full' ? options.terminalAction : null,
    deadlineMs:
      options.uploadKind === 'final_full' ? options.deadlineMs : undefined,
    visibilityStateStart: readVisibilityState(),
  }
  // A dedicated route makes mixed-version rollout fail closed: an old backend
  // returns 404 instead of ignoring eval_repair and accepting the sparse row as
  // an ordinary upload.
  const movesPath =
    options.uploadKind === 'late_eval_repair'
      ? 'moves/eval-repair'
      : 'moves'

  return requestJson<SessionMovesResponse>(
    `${API_BASE_URL}/api/session/${sessionId}/${movesPath}`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: bodyJson,
      signal,
    },
    { fallbackMessage: 'Failed to upload session moves', telemetry },
  )
}

/** Delete the persisted tail once and advance the server branch token. */
export const truncateSessionMoves = async (
  sessionId: string,
  request: {
    line_revision: number
    after_ply: number
  },
  options?: { signal?: AbortSignal },
): Promise<TruncateSessionMovesResponse> =>
  requestJson<TruncateSessionMovesResponse>(
    `${API_BASE_URL}/api/session/${sessionId}/moves/truncate`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify(request),
      signal: options?.signal,
    },
    { fallbackMessage: 'Failed to synchronize session move line' },
  )

/** Prove one bounded, server-acknowledged opening prefix in shadow mode. */
export const proveOpeningBoundary = async (
  sessionId: string,
  request: {
    line_revision: number
    probe_ply: number
  },
  options?: { signal?: AbortSignal },
): Promise<OpeningBoundaryResponse> =>
  requestJson<OpeningBoundaryResponse>(
    `${API_BASE_URL}/api/session/${sessionId}/opening-boundary`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify(request),
      signal: options?.signal,
    },
    { fallbackMessage: 'Failed to prove opening boundary' },
  )

/**
 * Cached analysis result from the backend analysis cache (see backend
 * CachedAnalysisResult). Carries TWO grains that must never be conflated:
 *
 *  - POSITION grain — resolver-derived for the NORMALIZED position and gated by
 *    `position_trusted`. The flattened best-* fields (`best_move_uci`,
 *    `best_move_san`, `best_line_uci`, `best_eval`, `best_eval_mate`) are this
 *    grain; they are `null` when no trusted position resolved and are NEVER
 *    copied from the move row.
 *  - MOVE grain — the exact `(fen, move_uci)` row and gated by `move_trusted`:
 *    `move_san`, `played_eval`, `played_eval_mate`, `eval_delta`,
 *    `classification`.
 *
 * Evals are white-relative centipawns; mate counts are white-relative.
 */
/**
 * ONE atomic, coherent analysis tuple the backend authorizes a consumer to
 * REPUBLISH (backend `ReusableAnalysis`, g-v21l). Strictly stronger than the
 * generic best/move fields: the backend proved the position grain and the move
 * grain share compatible settings AND agree on every overlapping fact before
 * emitting it. Build `AnalysisResult` from THESE slices — never from the generic
 * fields, which may describe a different (merely readable) row.
 *
 * The two flags are resolved independently, one per reuse consumer. A flag is true
 * only for the facts this payload actually carries; when the two capabilities would
 * approve different facts, only one flag is true.
 */
export interface ReusableAnalysis {
  best_move_uci: string
  best_line_uci: string[] | null
  best_eval: number | null
  best_eval_mate: number | null
  played_eval: number | null
  played_eval_mate: number | null
  classification: MoveClassification | null
  /** Side-to-move-relative, clamped >= 0, proven consistent with the two evals. */
  eval_delta: number
  /** The AnalysisBoard (useMoveAnalysis) consumer may publish this tuple. */
  interactive_analysis_reuse: boolean
  /** The live-game (GameAnalysisCoordinator) consumer may publish this tuple. */
  game_analysis_reuse: boolean
}

/**
 * The exact best move a consumer may RECONCILE a worker result against (backend
 * `PublicationBest`, g-v21l).
 *
 * Reconciliation (`reconcileTrustedBest`) is not display: it rewrites
 * classification, delta, blunder, recordability and provenance, and those values
 * reach the store, the incremental upload, and the SRS/decision paths. It is a
 * durable PUBLICATION effect and is therefore gated on the consumer's own reuse
 * capability — never on `position_trusted`, which is only a read grant.
 *
 * Position-grain only by design ("which move is best" is a position question), and
 * independent of `reusable_analysis` in both directions.
 */
export interface PublicationBest {
  best_move_uci: string
  interactive_analysis_reuse: boolean
  game_analysis_reuse: boolean
}

export interface CachedAnalysis {
  // ── MOVE grain (exact (fen, move_uci) row) ──
  /**
   * Null on a POSITION-ONLY hit (trusted position resolved, no exact
   * (fen, move_uci) move row): there is no played move, so no SAN.
   */
  move_san: string | null
  played_eval: number | null
  /** White-relative mate count for the played move, null when not a mate. */
  played_eval_mate: number | null
  /** RAW (uncapped, may be mate pseudo-cp) canonical-run cache snapshot; any
   * blunder/SRS/display consumer normalizes it to 0..1000 via evalLoss before use. */
  eval_delta: number | null
  classification: MoveClassification | null
  // ── DRILL grain (DRILL_GRADE-gated; independent of the read/reuse grants) ──
  /**
   * The DRILL_GRADE position winner's best move, resolved independently of the
   * generic `best_move_uci` above. Present even when that eval is mate-valued or
   * there is no move row. THIS — not `best_move_uci` — is what a drill grades
   * against, so no read or reuse grant can leak into a drill grade.
   */
  drill_best_move_uci: string | null
  /**
   * CROSS-GRAIN drill threshold loss (mover-relative CP, clamped >= 0),
   * derived on the BACKEND from the DRILL_GRADE position `best_eval` and the
   * DRILL_GRADE move `played_eval`. Non-null ONLY when both drill grains exist,
   * both hold DRILL_GRADE, both are pure CP (no mate field on either), and their
   * captured settings compare EQUAL.
   * This — NOT `eval_delta` — is the trusted loss the drill grader reads;
   * `eval_delta` is the RAW (uncapped, may be mate pseudo-cp) canonical-run cache
   * snapshot; any blunder/SRS/display consumer normalizes it to 0..1000 via
   * evalLoss before use. The frontend does no eval arithmetic on it.
   */
  position_eval_loss_cp: number | null

  // ── PUBLICATION surfaces (capability-gated; see the interfaces above) ──
  reusable_analysis: ReusableAnalysis | null
  publication_best: PublicationBest | null

  // ── POSITION grain (resolver-derived; null when no trusted position) ──
  best_move_uci: string | null
  best_move_san: string | null
  best_line_uci: string[] | null
  best_eval: number | null
  /** White-relative mate count for the best move, null when not a mate. */
  best_eval_mate: number | null

  // ── Grain-specific trust (backend-decided; independent of one another) ──
  /** A trusted position resolved → drives the POSITION-grain best_* fields. */
  position_trusted: boolean
  /** The move row's played evidence passes the move-grain (move-complete-v1) gate. */
  move_trusted: boolean

  /**
   * Quality metadata from the backend (see backend CachedAnalysisResult).
   * `authoritative` is true only when the row's identity fields match an active
   * authoritative profile; a structurally-complete but non-authoritative row
   * (e.g. a browser-game upload) must NOT override local worker analysis.
   */
  source?: string | null
  analysis_profile_id?: string | null
  engine_version?: string | null
  engine_build?: string | null
  evidence_contract_id?: string | null
  authoritative?: boolean
  /**
   * Backend-computed: the row's evidence passes its declared contract's
   * semantic validation. Diagnostics only — does not by itself confer trust.
   */
  contract_satisfied?: boolean
}

interface AnalysisLookupRequest {
  positions: { fen: string; move_uci: string }[]
}

interface AnalysisLookupResponse {
  results: Record<string, CachedAnalysis>
}

/**
 * Batch-lookup cached analysis results for position+move pairs.
 * Returns a Map keyed by "fen::move_uci" with only cache hits.
 */
export const lookupAnalysisCache = async (
  positions: { fen: string; move_uci: string }[],
): Promise<Map<string, CachedAnalysis>> => {
  if (positions.length === 0) {
    return new Map()
  }

  const data = await requestJson<AnalysisLookupResponse>(
    `${API_BASE_URL}/api/analysis/lookup`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      body: JSON.stringify({ positions } satisfies AnalysisLookupRequest),
    },
    { fallbackMessage: 'Failed to lookup analysis cache' },
  )

  return new Map(Object.entries(data.results))
}

/**
 * One approved analysis-board evidence row for cache persistence
 * (g-cache-stronger-evals). White-relative evals; `eval_delta` is recomputed
 * client-side from those white-relative evals. Carries no SAN, profile, authority,
 * source, or contract fields — the backend derives SAN, stamps the profile, and
 * validates the contract.
 */
export interface AnalysisEvidenceRow {
  fen: string
  move_uci: string
  best_move_uci: string
  best_line_uci: string[]
  played_eval: number | null
  played_eval_mate: number | null
  best_eval: number | null
  best_eval_mate: number | null
  eval_delta: number | null
  classification: string | null
}

/**
 * A stronger re-annotation of one played move (g-xox0). Built ONCE on the backend
 * from a stored analysis_cache row in the SAME mover-relative representation as
 * `AnalysisMove`, so the immediate patch (Part B) and the durable fetch-time overlay
 * (Part C) cannot diverge. `classification` is the only required field; every
 * eval/SAN field is nullable. `authoritative` (backend-stamped, NOT re-derived from
 * profile ids) drives display precedence: a non-authoritative overlay must not
 * override a trusted position.
 */
export interface MoveUpgrade {
  classification: MoveClassification
  eval_cp: number | null // mover-relative (matches AnalysisMove.eval_cp)
  eval_mate: number | null // mover-relative
  best_move_san: string | null
  best_move_eval_cp: number | null // side-to-move-relative
  eval_delta: number | null // side-to-move-relative loss, normalized 0..1000 (display/decision CPL; raw evidence stays in analysis_cache)
  authoritative: boolean
  analysis_profile_id?: string | null
  depth?: number | null
}

export interface AnalysisEvidenceResult {
  fen: string
  move_uci: string
  reason: string
  /** Present (non-null) only when the write was accepted (g-xox0 Part B). */
  upgrade?: MoveUpgrade | null
}

interface AnalysisEvidenceResponse {
  results: AnalysisEvidenceResult[]
}

/**
 * Persist approved depth-21 analysis-board evidence for an owned session's exact
 * mainline moves. Best-effort like lookup: the caller treats a rejection/throw as
 * a missed upgrade, never a hard error.
 */
export const submitAnalysisEvidence = async (
  sessionId: string,
  rows: AnalysisEvidenceRow[],
): Promise<AnalysisEvidenceResult[]> => {
  if (rows.length === 0) {
    return []
  }

  const data = await requestJson<AnalysisEvidenceResponse>(
    `${API_BASE_URL}/api/session/${sessionId}/analysis-evidence`,
    {
      method: 'POST',
      headers: getAuthHeaders(),
      // The endpoint-controlled producer discriminator: this bundle reuses the
      // completed visible depth-21 MultiPV search (g-reuse-d21-search §6.3). A
      // stale bundle that omits this fails closed server-side (stale_producer).
      body: JSON.stringify({ rows, producer: 'visible-multipv-v1' }),
    },
    { fallbackMessage: 'Failed to submit analysis evidence' },
  )

  return data.results
}

/**
 * Record a blunder from a game session
 */
export const recordBlunder = async (
  sessionId: string,
  pgn: string,
  fen: string,
  userMove: string,
  bestMove: string,
  evalBefore: number,
  evalAfter: number,
  idempotencyKey?: string,
): Promise<BlunderResponse> => {
  return requestJson<BlunderResponse>(`${API_BASE_URL}/api/blunder`, {
    method: 'POST',
    headers: getAuthHeaders(),
    // JSON.stringify drops `idempotency_key` when undefined, so legacy callers
    // that omit the key send the exact body they always have.
    body: JSON.stringify({
      session_id: sessionId,
      pgn,
      fen,
      user_move: userMove,
      best_move: bestMove,
      eval_before: evalBefore,
      eval_after: evalAfter,
      idempotency_key: idempotencyKey,
    } satisfies RecordBlunderRequest),
  }, { fallbackMessage: 'Failed to record blunder' })
}

/**
 * Manually add a selected move to ghost library
 */
export const recordManualBlunder = async (
  sessionId: string,
  pgn: string,
  fen: string,
  userMove: string,
  bestMove: string | null,
  evalBefore: number | null,
  evalAfter: number | null,
): Promise<BlunderResponse> => {
  return requestJson<BlunderResponse>(`${API_BASE_URL}/api/blunder/manual`, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({
      session_id: sessionId,
      pgn,
      fen,
      user_move: userMove,
      best_move: bestMove,
      eval_before: evalBefore,
      eval_after: evalAfter,
    } satisfies ManualBlunderRequest),
  }, { fallbackMessage: 'Failed to add move to ghost library' })
}

/**
 * History types
 */
/**
 * `average_centipawn_loss` is null IFF no player move has an eval_delta. A partially
 * analyzed game reports the average over the plies that resolved; 0 means perfect
 * play, not missing data — never gate it on truthiness.
 */
export interface HistoryGameSummary {
  total_moves: number
  blunders: number
  mistakes: number
  inaccuracies: number
  average_centipawn_loss: number | null
  accuracy: number | null
}

/** /session/{id}/analysis sends no `total_moves` — the move list carries it. */
export interface SessionAnalysisSummary {
  blunders: number
  mistakes: number
  inaccuracies: number
  average_centipawn_loss: number | null
  accuracy: number | null
}

/** Where a game was played. */
export type GameSource = 'ghostreplay' | 'lichess'

export type HistorySourceFilter = 'all' | GameSource

export interface HistoryGame {
  session_id: string
  started_at: string
  ended_at: string | null
  result: string | null
  source: GameSource
  /** The game's page on the site it was imported from; null for a played game. */
  external_url: string | null
  /** Null for an imported game, which has the opponent fields instead. */
  engine_elo: number | null
  opponent_name: string | null
  opponent_rating: number | null
  player_color: string
  opening_name: string | null
  summary: HistoryGameSummary
}

export interface HistoryPageResponse {
  games: HistoryGame[]
  /** Pass it back as `cursor` for the next older page; null on the last page. */
  next_cursor: string | null
  /** Over all the player's games, not this page or the source filter. */
  has_imported_games: boolean
}

/** What the wire carries: a backend from before paging omits the paging fields. */
type HistoryPageWire = Pick<HistoryPageResponse, 'games'> & Partial<HistoryPageResponse>

/**
 * Fetch one page of the current user's game history, newest first
 */
export const fetchHistory = async ({
  source = 'all',
  cursor,
  limit = 50,
  signal,
}: {
  source?: HistorySourceFilter
  cursor?: string
  limit?: number
  signal?: AbortSignal
} = {}): Promise<HistoryPageResponse> => {
  const params = new URLSearchParams({ limit: String(limit), source })
  if (cursor !== undefined) params.set('cursor', cursor)
  const raw = await requestJson<HistoryPageWire>(
    `${API_BASE_URL}/api/history?${params}`,
    { method: 'GET', headers: getAuthHeaders(), signal },
    { fallbackMessage: 'Failed to load game history' },
  )
  // An absent cursor must read as "last page": sent back, it would load page 1 again.
  return {
    ...raw,
    next_cursor: raw.next_cursor ?? null,
    has_imported_games: raw.has_imported_games ?? false,
  }
}

export interface LichessAccountImports {
  username: string
  games: number
}

export interface LichessImports {
  last_username: string | null
  external_ids: string[]
  /** One per Lichess account, the last used first. Absent before the server's update. */
  accounts?: LichessAccountImports[]
}

export type LichessSkipReason =
  | 'not_a_game'
  | 'invalid_id'
  | 'not_standard'
  | 'unsupported_speed'
  | 'not_finished'
  | 'invalid_result'
  | 'not_a_player'
  | 'invalid_date'
  | 'invalid_moves'
  | 'no_analysis'
  | 'partly_analysed'
  | 'invalid_analysis'

export interface LichessImportResult {
  external_id: string | null
  status: 'imported' | 'duplicate' | 'skipped' | 'failed'
  reason: LichessSkipReason | null
  session_id: string | null
  target: 'new' | 'existing' | 'none'
}

export interface LichessImportResponse {
  /** One per game, in request order. */
  results: LichessImportResult[]
  /** The Elo after a `final` request; null when there is none. */
  rating: ImportRating | null
}

type ImportRating = { rating: number; is_provisional: boolean; games_played: number }

export interface LichessRemoval {
  removed_games: number
  removed_targets: number
  /** Targets that another game or a failed review still needs. */
  kept_targets: number
  /** The Elo from the remaining games; null without a rated game. */
  rating: ImportRating | null
}

/**
 * An import belongs to the account it started with, even if another one signs in
 * meanwhile. So its requests carry the token they are given, never the stored one.
 */
const importRequest = <T>(token: string, init: RequestInit, path = ''): Promise<T> =>
  requestJson<T>(
    `${API_BASE_URL}/api/imports/lichess${path}`,
    {
      ...init,
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    },
    { fallbackMessage: 'Lichess import failed', renewAuth: false },
  )

/** The Lichess games the user already imported, and the account used last. */
export const getLichessImports = (
  token: string,
  signal?: AbortSignal,
): Promise<LichessImports> => importRequest(token, { method: 'GET', signal })

/** Has no deadline: just after a deployment the first answer can take a minute. */
export const postLichessImport = (
  token: string,
  body: { username: string; games: unknown[]; final: boolean },
): Promise<LichessImportResponse> =>
  importRequest(token, { method: 'POST', body: JSON.stringify(body) })

/** Removes every game imported from this Lichess account, for good. */
export const deleteLichessImports = (
  token: string,
  username: string,
): Promise<LichessRemoval> =>
  importRequest(token, { method: 'DELETE' }, `/${encodeURIComponent(username)}`)

/**
 * Session analysis types
 */
export interface AnalysisMove {
  move_number: number
  color: SessionMoveColor
  move_san: string
  fen_after: string
  /**
   * Exact evidence keys (g-cache-stronger-evals). The backend populates these from
   * the stored `SessionMove.fen_before` plus a python-chess SAN->UCI derivation;
   * they are null only for legacy moves with a null/unparseable `fen_before`.
   * Consumers (analysis board, exact-best projection, evidence driver) prefer these
   * directly and never reconstruct `fen_before` from the previous move's
   * `fen_after` nor derive played UCI from SAN. Optional so frontend-local snapshots
   * (drill review) may omit them.
   */
  fen_before?: string | null
  move_uci?: string | null
  eval_cp: number | null
  eval_mate: number | null
  best_move_san: string | null
  best_move_eval_cp: number | null
  // normalized 0..1000 (display/decision CPL); backend session-analysis echo
  // (centipawn_loss). Distinct from the RAW analysis_cache eval_delta.
  eval_delta: number | null
  classification: MoveClassification | null
  /**
   * Read-time re-annotation overlay (g-xox0 Part C): a stronger label joined from
   * analysis_cache for this exact played move, attached ALONGSIDE the base fields
   * (which stay on original game-time evidence so the BACKEND summary and accuracy
   * keep aggregates on original). The review pages' DISPLAYED counts/Avg CPL do not:
   * both project the base fields through `projectExactBest` before computing stats
   * (g-22t8.2), while board-only overlays never reach page-level stats. Null when no
   * display-upgrade-eligible cache row exists. Optional so frontend-local snapshots
   * (drill review) may omit it; `projectExactBest` passes it through untouched.
   */
  upgraded?: MoveUpgrade | null
}

export interface PositionAnalysis {
  best_move_uci: string
  best_move_san: string | null
  best_move_eval_cp: number | null  // side-to-move-relative
  best_move_eval_mate?: number | null  // side-to-move-relative
  /** Root best-move principal variation (UCI). Starts with best_move_uci. */
  best_line_uci?: string[] | null
  /**
   * Whether the backend resolved this as a TRUSTED position (matches the backend
   * pydantic model — required, never defaulted). Locally-built seeds (drill
   * snapshots from worker results) set this `false`. Whether AnalysisBoard gates
   * its restricted-search skip on this flag is g-54h5's call; this field only
   * delivers the honest signal.
   */
  position_trusted: boolean
}

export interface SessionAnalysis {
  session_id: string
  pgn: string | null
  result: string | null
  moves: AnalysisMove[]
  summary: SessionAnalysisSummary
  position_analysis?: Record<string, PositionAnalysis>
  expected_total_moves: number | null
  analyzed_moves: number
  is_complete: boolean
  player_color: 'white' | 'black'
  source: GameSource
  /** The game's page on the site it was imported from; null for a played game. */
  external_url: string | null
  /** Who the player faced in an imported game; null for a played game. */
  opponent_name: string | null
}

/**
 * Fetch analysis data for a specific game session
 */
export const fetchAnalysis = async (
  sessionId: string,
): Promise<SessionAnalysis> => {
  return requestJson<SessionAnalysis>(
    `${API_BASE_URL}/api/session/${sessionId}/analysis`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load game analysis' },
  )
}

export interface OpeningLineageItem {
  opening_key: string
  opening_name: string
  opening_family: string
  eco: string | null
  depth: number
  score: number | null
  confidence: number | null
  coverage: number | null
  sample_size: number | null
  game_count: number | null
  path: string[]
  /** The player's actual SAN moves up to and including the move that crossed
   *  into this opening (e.g. ["e4", "c6", "Bc4"]). Numbered from `start_ply`. */
  moves: string[]
}

/** Whether the server's opening scores are available yet. `pending` means the
 *  score cache was cold: the lineage is complete but every score field is null
 *  and a background recompute is running, so the client should show a loading
 *  affordance and re-poll rather than render the cards as unscored. */
export type OpeningScoreStatus = 'ready' | 'pending'

export interface SessionOpeningsResponse {
  player_color: OpeningPlayerColor
  lineage: OpeningLineageItem[]
  /** Ply of `moves[0]` (1 = White's move 1). Constant across all lineage items;
   *  anchors move numbering so a drill starting mid-game still numbers right. */
  start_ply: number
  score_status: OpeningScoreStatus
  /** The scores still miss committed games; the server is rebuilding them. */
  scores_updating: boolean
}

/** Wire shape: the status fields are optional so a client running against an older
 *  backend still type-checks; they are defaulted at the boundary below. */
interface SessionOpeningsWire
  extends Omit<SessionOpeningsResponse, 'score_status' | 'scores_updating'> {
  score_status?: OpeningScoreStatus
  scores_updating?: boolean
}

/**
 * Fetch the opening lineage (broadest -> deepest) actually played in a session.
 */
export const fetchSessionOpenings = async (
  sessionId: string,
  options?: { signal?: AbortSignal },
): Promise<SessionOpeningsResponse> => {
  const raw = await requestJson<SessionOpeningsWire>(
    `${API_BASE_URL}/api/session/${sessionId}/openings`,
    { method: 'GET', headers: getAuthHeaders(), signal: options?.signal },
    { fallbackMessage: 'Failed to load session openings' },
  )
  // requestJson only CASTS the payload — it does not default absent fields, so
  // normalize explicitly. An older backend omitting the field degrades to
  // 'ready', i.e. exactly the pre-g-a5v3 behavior (render whatever scores came
  // back, never show a spinner).
  return {
    ...raw,
    score_status: raw.score_status ?? 'ready',
    scores_updating: raw.scores_updating ?? false,
  }
}

/**
 * Get next opponent move via unified backend pipeline (ghost + engine).
 */
export const getNextOpponentMove = async (
  sessionId: string,
  fen: string,
  moves: string[] = [],
): Promise<NextOpponentMoveResponse> => {
  return requestJson<NextOpponentMoveResponse>(`${API_BASE_URL}/api/game/next-opponent-move`, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ session_id: sessionId, fen, moves }),
  }, { retries: 2, fallbackMessage: 'Failed to get opponent move' })
}

/**
 * Record pass/fail review outcome for a targeted blunder.
 */
export const reviewSrsBlunder = async (
  sessionId: string,
  blunderId: number,
  passed: boolean,
  userMove: string,
  evalDelta: number,
  idempotencyKey?: string,
): Promise<SrsReviewResponse> => {
  return requestJson<SrsReviewResponse>(`${API_BASE_URL}/api/srs/review`, {
    method: 'POST',
    headers: getAuthHeaders(),
    // JSON.stringify drops `idempotency_key` when undefined, so legacy callers
    // that omit the key send the exact body they always have.
    body: JSON.stringify({
      session_id: sessionId,
      blunder_id: blunderId,
      passed,
      user_move: userMove,
      eval_delta: evalDelta,
      idempotency_key: idempotencyKey,
    } satisfies SrsReviewRequest),
  }, { fallbackMessage: 'Failed to record SRS review' })
}

export interface BlunderListItem {
  id: number
  fen: string
  bad_move: string
  best_move: string
  eval_loss_cp: number
  opening_family: string | null
  pass_streak: number
  last_reviewed_at: string | null
  created_at: string
  srs_priority: number
  srs_due: boolean
  ghost_eligible: boolean
  practice_priority_score: number
  review_count: number
  pass_count: number
  fail_count: number
  last_result: boolean | null
  source_session_id?: string | null
  last_session_id: string | null
  last_played_at: string | null
  opportunities_since_review: number
  reached_since_review: number
  // Denominator/numerator behind p_reach. opportunities_since_review above
  // is broad neighbourhood evidence and drives SRS dueness.
  targeted_30d?: number
  targeted_reached_30d?: number
  p_reach: number
}

export interface BlunderListResponse {
  items: BlunderListItem[]
  total: number
  due_total: number | null
  practice_ready_total: number | null
  limit: number
  offset: number
  due: boolean
  practice_ready: boolean
}

export interface FetchBlundersParams {
  due?: boolean
  practiceReady?: boolean
  limit?: number
  offset?: number
}

/**
 * Fetch the user's blunder library, optionally filtered to only due items.
 */
export const fetchBlunders = async (
  params: FetchBlundersParams = {},
): Promise<BlunderListResponse> => {
  const searchParams = new URLSearchParams()
  if (params.due) searchParams.set('due', 'true')
  if (params.practiceReady) searchParams.set('practice_ready', 'true')
  if (params.limit !== undefined) searchParams.set('limit', String(params.limit))
  if (params.offset !== undefined) searchParams.set('offset', String(params.offset))
  const qs = searchParams.toString()
  return requestJson<BlunderListResponse>(
    `${API_BASE_URL}/api/blunder${qs ? `?${qs}` : ''}`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load blunders' },
  )
}

export type OpeningPlayerColor = 'white' | 'black'

export interface FamilyScoreItem {
  family_name: string
  root_count: number
  family_score: number
  family_confidence: number
  family_coverage: number
  root_sample_size_sum: number
  last_practiced_at: string | null
  weakest_root_name: string
  weakest_root_score: number
}

export interface FamilyScoresResponse {
  player_color: OpeningPlayerColor
  families: FamilyScoreItem[]
  total_families: number
  computed_at: string | null
}

/**
 * Fetch opening family scores for one player color.
 */
export const getOpeningFamilyScores = async (
  playerColor: OpeningPlayerColor,
): Promise<FamilyScoresResponse> => {
  const params = new URLSearchParams({
    player_color: playerColor,
  })

  return requestJson<FamilyScoresResponse>(
    `${API_BASE_URL}/api/openings/families/scores?${params}`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load opening families' },
  )
}

// ---- Opening tree (horizontal move-graph) read model (epic g-d5cu) -----------
// Mirrors the pydantic models in backend/app/api/openings.py. Evals are
// WHITE-RELATIVE centipawns/mate and are rendered as-is on the card (standard
// +white / −black convention); the column sort applies the column's
// side-to-move favorability on the backend.

export interface TreeNode {
  parent_fen: string
  child_fen: string
  uci: string
  san: string
  ply: number
  opening_name: string | null
  eco: string | null
  in_book: boolean
  /** uci is in parent's structural child set OR is this column's user-selected
   *  move (g-obh5) → gates node clicks. Board drops are NOT gated: any legal
   *  move can be played, becoming a user-selected node. */
  is_navigable: boolean
  is_observed: boolean
  /** A legal move chosen on the board that is not in book/observed — the third
   *  move type. Line-scoped: only emitted as the selected move of its column. */
  is_user_selected: boolean
  /** The edge comes from the validated routing overlay: it reaches a named book
   *  position through a different move order (g-openings-transpose). Not
   *  mutually exclusive with the other flags — a selected overlay edge outside
   *  the navigable set carries this AND is_user_selected. Optional so an older
   *  backend response still parses. */
  is_transposition?: boolean
  is_prepared: boolean
  user_choice_count: number
  encounter_count: number
  opening_score: number | null
  confidence: number | null
  coverage: number | null
  sample_size: number | null
  game_count: number | null
  last_practiced_at: string | null
  eval_cp: number | null
  eval_mate: number | null
  terminal_reason: string | null
  drill_opening_key: string | null
  /** Backend-baked selection flag — the page derives selection from the URL
   *  line instead, so a cached superset can be clipped/re-rendered. */
  is_selected: boolean
}

export interface TreeColumn {
  position_fen: string
  ply: number
  selected_uci: string | null
  nodes: TreeNode[]
}

export interface TreeResponse {
  player_color: OpeningPlayerColor
  /** Resolved/normalized UCI line; invalid input lines truncate to this. */
  canonical_line: string[]
  selected_fen: string
  selected_ply: number
  selected_is_terminal: boolean
  selected_terminal_reason: string | null
  drill_opening_key: string | null
  /** Start-position eval (white-relative); line-independent. */
  root_eval_cp: number | null
  root_eval_mate: number | null
  root_opening_score: number | null
  root_coverage: number | null
  root_game_count: number | null
  root_confidence: number | null
  columns: TreeColumn[]
  batch_computed_at: string | null
  model_version: string
  /** Diagnostic cache signal (warm_fresh / bootstrapped / book_only /
   *  bootstrap_timeout) for a DIRECT caller that did not gate on /tree/status —
   *  lets it detect a degraded book-only/timeout tree. Optional for backward
   *  compatibility with older responses (g-k4z2). */
  cache_state?: string
  /** The scores still miss committed games; the server is rebuilding them.
   *  Optional for the same reason. */
  scores_updating?: boolean
}

/** Cheap cache-state of the opening tree for one (color): `warm` => load /tree
 *  now; `building` => a one-time bootstrap is running; `cold` => this poll just
 *  kicked it off. `building`/`cold` both mean "show the setup UI and keep
 *  polling". (g-k4z2) */
export type TreeCacheState = "warm" | "building" | "cold"

export interface TreeStatusResponse {
  player_color: OpeningPlayerColor
  state: TreeCacheState
  /** See `TreeResponse.scores_updating`; about the latest batch. */
  scores_updating: boolean
  /** Time of the latest batch, equal to `TreeResponse.batch_computed_at` of a tree
   *  built from it. Null without a batch. */
  batch_computed_at: string | null
}

/**
 * Fetch the hydrated opening tree for one canonical move line in a single
 * request. The line is built from repeated `move=<uci>`; a legacy `opening=<fen>`
 * deep-link entry is honored only when no `move` is present. `options.signal`
 * threads an AbortController so a superseded in-flight request can be cancelled.
 */
export const getOpeningTree = async (
  params: {
    playerColor: OpeningPlayerColor
    moves?: string[]
    opening?: string | null
  },
  options?: { signal?: AbortSignal },
): Promise<TreeResponse> => {
  const { playerColor, moves, opening } = params
  const search = new URLSearchParams({ player_color: playerColor })
  for (const move of moves ?? []) {
    search.append('move', move)
  }
  if (opening && !moves?.length) {
    search.set('opening', opening)
  }

  return requestJson<TreeResponse>(
    `${API_BASE_URL}/api/openings/tree?${search}`,
    { method: 'GET', headers: getAuthHeaders(), signal: options?.signal },
    { fallbackMessage: 'Failed to load openings' },
  )
}

/**
 * Cheap, non-blocking cache-state probe for one (color). The page polls this
 * before/while loading the tree so a cold (user, color) — whose tree needs a
 * one-time ~22s bootstrap — shows an explicit "Setting up…" state instead of a
 * silent long spinner. Warm reads return immediately. (g-k4z2)
 */
export const getOpeningTreeStatus = async (
  playerColor: OpeningPlayerColor,
  options?: { signal?: AbortSignal },
): Promise<TreeStatusResponse> => {
  const search = new URLSearchParams({ player_color: playerColor })
  return requestJson<TreeStatusResponse>(
    `${API_BASE_URL}/api/openings/tree/status?${search}`,
    { method: 'GET', headers: getAuthHeaders(), signal: options?.signal },
    { fallbackMessage: 'Failed to load openings' },
  )
}

/** Which published scores a tree shows: the two `TreeResponse` fields that name them. */
export interface OpeningScoreSnapshot {
  modelVersion: string
  batchComputedAt: string
}

export type MoveQuality = "good" | "mixed" | "poor"

/** The opponent's replies in one position, by what the score does with them. Where the
 *  book lists replies, only those count; elsewhere every reply met in a game does. */
export interface ReplyFacts {
  listed_by_book: boolean
  /** The tree offers moves here that the book only knows by another move order. */
  book_transposes: boolean
  counted: number
  /** Counted, but with no recorded response, by any move order. */
  unpractised: number
  /** Met in games, but not counted because the book lists others. */
  met_outside_book: number
  met_transposing: number
  /** Left out because they are part of a repetition. */
  repeating: number
  /** Games that ended here after a sound move, and how many of them the score counts as
   *  games played on well. Both 0 where the book lists replies. */
  finished: number
  finished_counted: number
}

/** Facts about a scored position where the opponent moves next. */
export interface OpponentTurnFacts {
  side: "opponent"
  replies: ReplyFacts
  /** The most practised replies, at most three. `met_here` is false when every game
   *  reached the position after the reply by another move order. */
  practised: {
    san: string
    games: number
    met_here: boolean
    quality: MoveQuality | null
  }[]
  practised_in_one_game: number
  practised_by_other_orders: number
  unexplored_beyond: boolean
}

/** Facts about a scored position where the player moves next. */
export interface PlayerTurnFacts {
  side: "player"
  graded: number
  quality: MoveQuality | null
  small_sample: boolean
  /** The player's most played moves, at most three. */
  moves: {
    san: string
    graded: number
    quality: MoveQuality | null
    prepared: boolean
    replies: ReplyFacts
  }[]
  prepared_moves: number
  /** Prepared moves whose continuations are left out because they repeat. */
  repeating_moves: number
  book_continues: boolean
  /** The tree offers moves here that the book only knows by another move order. */
  book_transposes: boolean
  revisits: "low" | "partial" | "high" | null
  above_best_move: boolean
}

export interface ScoreExplanation {
  /** `changed`: newer scores exist or a new game is being scored. `rebuilding`: these
   *  are the latest scores, but they are out of date and a rebuild is requested; ask
   *  again. `unavailable`: the server could not reproduce this score. */
  status: "ok" | "changed" | "rebuilding" | "unavailable" | "no_evidence"
  /** Set exactly when `status` is `ok`. */
  turn: OpponentTurnFacts | PlayerTurnFacts | null
  /** What time away did to the score; null while scores do not fade. */
  fading: "unchanged" | "reduced" | null
}

/** The facts behind one score on screen. The server replays the player's games for it,
 *  so call it only when the player asks. */
export const getScoreExplanation = async (
  params: OpeningScoreSnapshot & { playerColor: OpeningPlayerColor; fen: string },
  options?: { signal?: AbortSignal },
): Promise<ScoreExplanation> => {
  const search = new URLSearchParams({
    player_color: params.playerColor,
    fen: params.fen,
    model_version: params.modelVersion,
    batch_computed_at: params.batchComputedAt,
  })
  return requestJson<ScoreExplanation>(
    `${API_BASE_URL}/api/openings/score-explanation?${search}`,
    { method: 'GET', headers: getAuthHeaders(), signal: options?.signal },
    { fallbackMessage: 'Failed to load score details' },
  )
}

export interface OpeningScoreDeltaPollResponse {
  opening_score_changes: OpeningScoreDeltaItem[] | null
  is_fresh: boolean
}

/**
 * Reconcile-poll for terminal and proven live-boundary opening-score deltas.
 * Terminal callers may receive a warm value while a boundary caller supplies
 * its opaque token and accepts only that fresh scoped result. `options.signal`
 * prevents a hung GET from stalling the poll loop.
 */
export const getOpeningScoreDelta = async (
  sessionId: string,
  options?: { signal?: AbortSignal; boundaryToken?: string },
): Promise<OpeningScoreDeltaPollResponse> => {
  const boundaryQuery = options?.boundaryToken
    ? `?${new URLSearchParams({ boundary_token: options.boundaryToken })}`
    : ''
  return requestJson<OpeningScoreDeltaPollResponse>(
    `${API_BASE_URL}/api/openings/score-delta/${sessionId}${boundaryQuery}`,
    { method: 'GET', headers: getAuthHeaders(), signal: options?.signal },
    { fallbackMessage: 'Failed to load opening score delta' },
  )
}

export type StatsWindowDays = 0 | 7 | 30 | 90 | 365

export interface StatsGamesSummary {
  played: number
  score_pct: number | null
  wins: number
  losses: number
  draws: number
  avg_moves: number
}

export interface StatsColorSummary {
  games: number
  score_pct: number | null
  accuracy_pct: number | null
}

export interface StatsColorSplitSummary {
  white: StatsColorSummary
  black: StatsColorSummary
}

export interface StatsMoveQualityDistribution {
  inaccuracy: number
  mistake: number
  blunder: number
}

export interface StatsMoveSummary {
  accuracy_pct: number | null
  mistake_free_game_rate: number | null
  // null when there are zero classified player moves.
  quality_distribution: StatsMoveQualityDistribution | null
}

export interface StatsTrainingSummary {
  retention_pct: number | null
  reviewed_blunders: number
  retained_blunders: number
  review_pass_rate: number | null
  reviews_total: number
  reviews_passed: number
  conversions_in_window: number
  mastery_threshold: number
}

export interface StatsTopCostlyBlunder {
  blunder_id: number
  eval_loss_cp: number
  bad_move_san: string
  best_move_san: string
  created_at: string
}

export interface StatsLibrarySummary {
  blunders_total: number
  new_blunders_in_window: number
  avg_blunder_eval_loss_cp: number
  top_costly_blunders: StatsTopCostlyBlunder[]
}

export interface StatsOpeningStat {
  opening_name: string
  opening_family: string
  player_color: string
  opening_score: number
  sample_size: number
  game_count: number
}

export interface StatsOpeningsSummary {
  strongest: StatsOpeningStat[]
  weakest: StatsOpeningStat[]
}

export interface StatsSummaryResponse {
  window_days: number
  generated_at: string
  games: StatsGamesSummary
  moves: StatsMoveSummary
  colors: StatsColorSplitSummary
  training: StatsTrainingSummary
  library: StatsLibrarySummary
  openings: StatsOpeningsSummary
}

export interface StatsActivityResponse {
  has_game_or_drill: boolean
}

// Perfect Streak is served only by the standalone /achievements endpoint (used
// by the in-game streak toast); it is no longer part of the stats summary.
export interface PerfectStreakSummary {
  personal_best: number
}

export interface StatsAchievementsSummary {
  perfect_streak: PerfectStreakSummary
}

/**
 * Fetch account-level stats summary for a selected time window.
 */
export const getStatsSummary = async (
  windowDays: StatsWindowDays = 30,
): Promise<StatsSummaryResponse> => {
  const params = new URLSearchParams({
    window_days: String(windowDays),
  })

  return requestJson<StatsSummaryResponse>(
    `${API_BASE_URL}/api/stats/summary?${params}`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load stats summary' },
  )
}

/** Resolve whether the current account owns any durable game or drill session. */
export const getStatsActivity = async (): Promise<StatsActivityResponse> => {
  return requestJson<StatsActivityResponse>(
    `${API_BASE_URL}/api/stats/activity`,
    {
      method: 'GET',
      headers: getAuthHeaders(),
      signal: AbortSignal.timeout(HOME_ACTIVITY_TIMEOUT_MS),
    },
    { fallbackMessage: 'Failed to load account activity' },
  )
}

export const getStatsAchievements = async (): Promise<StatsAchievementsSummary> => {
  return requestJson<StatsAchievementsSummary>(
    `${API_BASE_URL}/api/stats/achievements`,
    { method: 'GET', headers: getAuthHeaders() },
    { fallbackMessage: 'Failed to load achievements' },
  )
}

export interface OpeningStreakRecordsResponse {
  player_color: OpeningPlayerColor
  /** opening_key -> longest run of best moves from that opening. */
  records: Record<string, number>
}

/** Fetch the best streak per opening over all of the player's normal games. */
export const fetchOpeningStreakRecords = async (
  playerColor: OpeningPlayerColor,
  options: { signal?: AbortSignal } = {},
): Promise<OpeningStreakRecordsResponse> => {
  const params = new URLSearchParams({ player_color: playerColor })

  return requestJson<OpeningStreakRecordsResponse>(
    `${API_BASE_URL}/api/openings/streak-records?${params}`,
    { method: 'GET', headers: getAuthHeaders(), signal: options.signal },
    { fallbackMessage: 'Failed to load opening streak records' },
  )
}
