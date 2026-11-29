/**
 * The AI diagnosis of an incident.
 *
 * Two design rules govern this panel, and both are about not overclaiming.
 *
 * The analysis never runs on its own. It is a billed request, so it happens
 * only when somebody presses the button. A panel that diagnosed on mount
 * would spend money every time a page was opened, refreshed or prefetched.
 *
 * The answer is presented as a reading of the evidence, not as a fact. The
 * model's confidence is shown next to the conclusion rather than buried, the
 * reasoning is always visible so the conclusion can be checked against it,
 * and a low-confidence or thin-evidence answer says so in plain words. A
 * monitoring tool that states a wrong cause authoritatively sends people
 * looking in the wrong place, which is worse than saying nothing.
 */

import { useState } from 'react'
import { ApiError, api } from '../api'
import type { Diagnosis, DiagnosisCategory } from '../types'

interface Props {
  incidentId: number
  diagnosis: Diagnosis | null
  onDiagnosed: (diagnosis: Diagnosis) => void
}

/** Readable labels for the closed set of categories the model may choose. */
const CATEGORY_LABELS: Record<DiagnosisCategory, string> = {
  service_down: 'Service down',
  service_overloaded: 'Service overloaded',
  network_or_dns: 'Network or DNS',
  tls_certificate: 'TLS certificate',
  upstream_dependency: 'Upstream dependency',
  configuration_or_contract_change: 'Configuration or contract change',
  monitor_misconfiguration: 'Monitor misconfiguration',
  rate_limited: 'Rate limited',
  unknown: 'Undetermined',
}

function formatStamp(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function DiagnosisPanel({ incidentId, diagnosis, onDiagnosed }: Props) {
  const [running, setRunning] = useState(false)
  // Held separately from the app-wide error, because an unavailable provider
  // is a fact about this panel and belongs beside its button rather than in a
  // banner at the top of the page.
  const [unavailable, setUnavailable] = useState<{
    detail: string
    retryable: boolean
  } | null>(null)

  async function run(force: boolean) {
    setRunning(true)
    setUnavailable(null)
    try {
      onDiagnosed(await api.diagnoseIncident(incidentId, force))
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        // The body carries a reason and whether retrying could help. The
        // message is shown as the backend worded it, since it names the
        // specific thing to change.
        setUnavailable({
          detail: err.message,
          retryable: /rate limit|again|timed out|reach/i.test(err.message),
        })
      } else {
        setUnavailable({
          detail:
            err instanceof Error ? err.message : 'The analysis could not run.',
          retryable: true,
        })
      }
    } finally {
      setRunning(false)
    }
  }

  return (
    <section className="card">
      <div className="section-head">
        <h2>Diagnosis</h2>
        {diagnosis ? (
          <button
            className="ghost small"
            disabled={running}
            onClick={() => void run(true)}
            title="Run the analysis again. This makes a new billed request."
          >
            {running ? 'Analysing…' : 'Re-analyse'}
          </button>
        ) : (
          <button
            className="primary small"
            disabled={running}
            onClick={() => void run(false)}
          >
            {running ? 'Analysing…' : 'Diagnose this incident'}
          </button>
        )}
      </div>

      {unavailable && (
        <p className="notice">
          {unavailable.detail}
          {unavailable.retryable && ' You can try again.'}
        </p>
      )}

      {!diagnosis && !unavailable && (
        <p className="muted">
          Not yet analysed. The analysis reads this incident&rsquo;s checks and
          proposes a likely cause. It makes one request to an external model,
          so it runs only when you ask.
        </p>
      )}

      {diagnosis && (
        <>
          {diagnosis.is_stale && (
            <p className="notice">
              This diagnosis describes an earlier state of the incident, which
              has changed since. Re-analyse for a current reading.
            </p>
          )}

          <div className="diagnosis-head">
            <span className="pill pill-category">
              {CATEGORY_LABELS[diagnosis.category] ?? diagnosis.category}
            </span>
            <span
              className={`pill pill-confidence-${diagnosis.confidence}`}
              title="How well the evidence supports this conclusion"
            >
              <span aria-hidden="true" className="pill-dot" />
              {diagnosis.confidence} confidence
            </span>
            {diagnosis.needs_more_data && (
              <span className="pill pill-thin">Evidence is thin</span>
            )}
          </div>

          <p className="diagnosis-cause">{diagnosis.probable_cause}</p>

          <h3 className="subhead">Why</h3>
          <p className="diagnosis-reasoning">{diagnosis.reasoning}</p>

          <h3 className="subhead">Suggested next steps</h3>
          <ol className="action-list">
            {diagnosis.recommended_actions.map((action, index) => (
              // The index is a safe key here: the list is replaced wholesale
              // on each diagnosis and never reordered or edited in place.
              <li key={index}>{action}</li>
            ))}
          </ol>

          <p className="muted diagnosis-provenance">
            Analysed {formatStamp(diagnosis.created_at)} from{' '}
            {diagnosis.checks_sampled}{' '}
            {diagnosis.checks_sampled === 1 ? 'check' : 'checks'} by{' '}
            {diagnosis.model}. This is a suggestion from a language model, not
            a verified cause.
          </p>
        </>
      )}
    </section>
  )
}
