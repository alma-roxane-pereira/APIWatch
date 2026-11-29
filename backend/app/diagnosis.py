"""AI-assisted incident diagnosis.

An incident says *that* an endpoint failed. This module asks a language model
*why*, and returns a structured answer rather than prose, so the result can be
stored, filtered and tested like any other record.

Three constraints shape everything here.

**The model never sees a credential.** The evidence payload is assembled by
`build_evidence`, which is an allowlist: it names every field it includes. The
stored request headers and request body are excluded, because those are where
API keys and tokens live, and the URL is passed through the same sanitiser the
monitoring log uses, which strips userinfo and the query string. Response
bodies are not a concern because this system never stores them, by design.

**It degrades rather than failing.** No API key, no network, a rate limit, a
timeout, a refusal and an unparseable response are all ordinary outcomes, not
exceptions. Each returns a `DiagnosisUnavailable` naming the reason, and the
route reports it honestly instead of pretending the feature is broken or
inventing an answer. A monitoring tool that falls over when its diagnosis
provider is unreachable would be a worse monitoring tool.

**The model is a suggestion, not a verdict.** The output carries a confidence
level and a `needs_more_data` flag, and the prompt instructs the model to use
them rather than guess. An incident with two timeouts and nothing else does not
contain enough information to identify a root cause, and saying so is the
correct answer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Endpoint, Incident, MonitoringResult, utcnow
from .monitoring import sanitize_url

logger = logging.getLogger(__name__)

# Error detail text comes from the monitored service and from exception
# messages, so it is truncated before being sent anywhere. The monitoring layer
# already caps it at 500 characters on the way in; this is a second, tighter
# cap, because a diagnosis payload holds many of them at once.
MAX_DETAIL_CHARS = 200

# A diagnosis reads a bounded sample of the incident's checks. An outage
# lasting days can accumulate thousands, and sending all of them would cost
# more and read worse than sending the shape of the failure.
DEFAULT_MAX_CHECKS = 40


# The closed sets the model may choose from, named once here so that the
# model's output contract and the API's response schema are the same thing.
# Typed as a bare string in either place, the two would drift and the frontend
# union would stop being backed by anything.
DiagnosisCategory = Literal[
    "service_down",
    "service_overloaded",
    "network_or_dns",
    "tls_certificate",
    "upstream_dependency",
    "configuration_or_contract_change",
    "monitor_misconfiguration",
    "rate_limited",
    "unknown",
]

ConfidenceLevel = Literal["low", "medium", "high"]


class DiagnosisOutput(BaseModel):
    """The structured answer the model is required to produce.

    Declared as a schema rather than parsed out of prose. The model is given
    this shape through the structured-output API, so a response that does not
    match it is rejected by the SDK before this code sees it, and an
    unparseable answer becomes an unavailability rather than a corrupt record.
    """

    probable_cause: str = Field(
        description=(
            "The most likely underlying reason for the failures, in one or two "
            "sentences. Name the specific mechanism, not the symptom."
        ),
        max_length=1000,
    )

    category: DiagnosisCategory = Field(
        description=(
            "The class of problem. Use monitor_misconfiguration when the "
            "evidence suggests the monitoring settings are wrong rather than "
            "the service, and unknown when the evidence does not support any "
            "single category."
        )
    )

    confidence: ConfidenceLevel = Field(
        description=(
            "How well the evidence supports this conclusion. Use low when "
            "several explanations fit equally well."
        )
    )

    reasoning: str = Field(
        description=(
            "Which specific pieces of evidence led to this conclusion, and "
            "which alternatives were considered and set aside. Reference "
            "concrete values such as status codes and response times."
        ),
        max_length=2000,
    )

    recommended_actions: list[str] = Field(
        description=(
            "Between one and five concrete next steps, each independently "
            "actionable and ordered with the most informative first. Prefer "
            "steps that would confirm or rule out the probable cause."
        ),
        min_length=1,
        max_length=5,
    )

    needs_more_data: bool = Field(
        description=(
            "True when the evidence is too thin to identify a cause and more "
            "observation would be needed. Setting this true with low "
            "confidence is the correct answer for a sparse incident."
        )
    )

    @field_validator("recommended_actions")
    @classmethod
    def _reject_blank_actions(cls, value: list[str]) -> list[str]:
        """Drop empty strings rather than storing a blank recommendation.

        The schema bounds the list length but cannot require that each entry
        carries text, and a blank bullet in the UI is worse than a shorter
        list.
        """
        cleaned = [item.strip() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("recommended_actions contained no usable text")
        return cleaned


@dataclass(frozen=True)
class DiagnosisUnavailable:
    """Why a diagnosis could not be produced.

    A value rather than an exception, because unavailability is an expected
    outcome that the route reports to the user. `reason` is a stable
    machine-readable code; `detail` is a sentence a developer can act on.
    """

    reason: Literal[
        "not_configured",
        "disabled",
        "no_credentials",
        "rate_limited",
        "timeout",
        "network_error",
        "refused",
        "invalid_response",
        "provider_error",
    ]
    detail: str

    @property
    def is_retryable(self) -> bool:
        """Whether trying again later could succeed without a config change.

        The frontend uses this to decide between offering a retry and telling
        the user to go and configure something.
        """
        return self.reason in {
            "rate_limited",
            "timeout",
            "network_error",
            "provider_error",
        }


SYSTEM_PROMPT = """\
You diagnose failures of HTTP API endpoints for a monitoring tool.

You receive structured evidence about one incident: the endpoint's monitoring \
configuration and a sample of the health checks recorded while it was failing. \
You do not receive request headers, request bodies or response bodies, so do \
not speculate about their contents or ask for them.

Reason from the evidence you are given:

- A status code the endpoint returned means the service is reachable and \
answering. Prefer explanations that account for the specific code.
- A timeout or connection error with no status code means it did not answer, \
which is a different class of problem from an error response.
- Response times matter. Failures preceded by rising latency suggest \
saturation; failures at normal latency suggest a deliberate rejection such as \
an error response or a rate limit.
- Compare the returned status against the endpoint's expected status codes. \
When an endpoint returns a stable, sensible status that is simply not in the \
expected list, the monitoring configuration is the likely fault, not the \
service. Say so, and use the monitor_misconfiguration category.
- A single repeated error with no variation in two or three checks is thin \
evidence. Say the evidence is thin and set needs_more_data rather than \
choosing a specific cause.

Be concrete and brief. Name mechanisms, not generalities: "the service is \
returning 503, which usually means it is refusing load or a dependency behind \
it is unavailable" is useful; "there may be a server problem" is not. Do not \
recommend checking anything the evidence already answers."""


def _relative(moment: datetime, origin: datetime) -> str:
    """Express a timestamp as an offset from the incident start.

    Offsets rather than wall-clock times, for two reasons. The model reasons
    about ordering and spacing, which offsets show directly, and a prompt
    without absolute dates in it is identical across runs, which makes the
    diagnosis reproducible and the prompt cacheable.
    """
    seconds = (moment - origin).total_seconds()
    if abs(seconds) < 60:
        return f"+{seconds:.0f}s"
    if abs(seconds) < 3600:
        return f"+{seconds / 60:.1f}m"
    return f"+{seconds / 3600:.1f}h"


def build_evidence(
    db: Session,
    incident: Incident,
    *,
    max_checks: int | None = None,
) -> dict[str, Any]:
    """Assemble what the model is allowed to see about an incident.

    This function is an allowlist and the single place where that decision is
    made. It names every field it emits, so adding a column to `Endpoint` can
    never silently widen what leaves the system. In particular it never reads
    `endpoint.headers` or `endpoint.request_body`: those hold the credentials
    the monitored API requires, and there is no diagnosis worth sending them
    for.

    The URL goes through the monitoring layer's `sanitize_url`, which strips
    userinfo and the query string, since both routinely carry tokens.
    """
    max_checks = max_checks or settings.diagnosis_max_evidence_checks

    endpoint = db.get(Endpoint, incident.endpoint_id)
    if endpoint is None:
        # The endpoint was deleted while its incident survived in a request
        # that had already loaded it. Describe what is known rather than
        # failing: the checks are still meaningful evidence.
        endpoint_facts: dict[str, Any] = {"note": "This endpoint has been deleted."}
    else:
        endpoint_facts = {
            "name": endpoint.name,
            "url": sanitize_url(endpoint.url),
            "method": endpoint.method,
            "expected_status_codes": list(endpoint.expected_status_codes),
            "latency_threshold_ms": endpoint.latency_threshold_ms,
            "timeout_seconds": endpoint.timeout_seconds,
            "check_interval_seconds": endpoint.interval_seconds,
        }

    window_end = incident.resolved_at or utcnow()
    stmt = (
        select(MonitoringResult)
        .where(MonitoringResult.endpoint_id == incident.endpoint_id)
        .where(MonitoringResult.checked_at >= incident.started_at)
        .where(MonitoringResult.checked_at <= window_end)
        .order_by(MonitoringResult.checked_at.asc(), MonitoringResult.id.asc())
        .limit(max_checks)
    )
    checks = db.scalars(stmt).all()

    # Checks from shortly before the incident, which say whether the endpoint
    # was healthy and how fast it was. Rising latency before a failure is the
    # signal that separates saturation from a flat rejection, and without a
    # baseline the model cannot see it.
    before_stmt = (
        select(MonitoringResult)
        .where(MonitoringResult.endpoint_id == incident.endpoint_id)
        .where(MonitoringResult.checked_at < incident.started_at)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(5)
    )
    before = list(reversed(db.scalars(before_stmt).all()))

    def row(result: MonitoringResult) -> dict[str, Any]:
        return {
            "at": _relative(result.checked_at, incident.started_at),
            "status_code": result.status_code,
            "response_time_ms": round(result.response_time_ms, 1),
            "result": result.result,
            "error_type": result.error_type,
            "error_detail": (
                result.error_detail[:MAX_DETAIL_CHARS]
                if result.error_detail
                else None
            ),
        }

    error_counts: dict[str, int] = {}
    for check in checks:
        if check.error_type:
            error_counts[check.error_type] = error_counts.get(check.error_type, 0) + 1

    return {
        "endpoint": endpoint_facts,
        "incident": {
            "failure_count": incident.failure_count,
            "duration_seconds": (
                round(incident.duration_seconds)
                if incident.duration_seconds is not None
                else None
            ),
            "is_resolved": incident.is_resolved,
            "dominant_error_type": incident.error_type,
        },
        "checks_before_the_incident": [row(item) for item in before],
        "checks_during_the_incident": [row(item) for item in checks],
        "error_type_counts": error_counts,
        "checks_sampled": len(checks),
        "checks_truncated": len(checks) >= max_checks,
    }


def render_evidence(evidence: dict[str, Any]) -> str:
    """Render the evidence as the user turn of the request.

    Written out as readable lines rather than dumped as JSON. The two carry the
    same facts, but a table of checks is easier for a model to reason over than
    a nested object, and it is far easier for a person to read when they are
    debugging why a diagnosis was wrong.
    """
    endpoint = evidence["endpoint"]
    incident = evidence["incident"]

    lines: list[str] = ["## Endpoint"]
    for key, value in endpoint.items():
        lines.append(f"- {key}: {value}")

    lines.append("")
    lines.append("## Incident")
    for key, value in incident.items():
        lines.append(f"- {key}: {value}")

    def table(rows: list[dict[str, Any]], title: str) -> None:
        lines.append("")
        lines.append(f"## {title}")
        if not rows:
            lines.append("- none recorded")
            return
        lines.append("| at | status | ms | result | error | detail |")
        lines.append("|---|---|---|---|---|---|")
        for item in rows:
            lines.append(
                "| {at} | {status_code} | {response_time_ms} | {result} "
                "| {error_type} | {error_detail} |".format(
                    at=item["at"],
                    status_code=item["status_code"] if item["status_code"] else "-",
                    response_time_ms=item["response_time_ms"],
                    result=item["result"],
                    error_type=item["error_type"] or "-",
                    error_detail=(item["error_detail"] or "-").replace("|", "/"),
                )
            )

    table(evidence["checks_before_the_incident"], "Checks before the incident")
    table(evidence["checks_during_the_incident"], "Checks during the incident")

    if evidence["checks_truncated"]:
        lines.append("")
        lines.append(
            f"Note: only the first {evidence['checks_sampled']} checks of this "
            "incident are shown."
        )

    return "\n".join(lines)


def build_client() -> Any | None:
    """Construct the provider client, or return None when unusable.

    Returns None rather than raising when the SDK is not installed or no
    credential is configured, because both are ordinary states for a
    self-hosted deployment that has not enabled this feature.
    """
    try:
        import anthropic
    except ImportError:
        logger.info("Diagnosis is unavailable: the provider SDK is not installed.")
        return None

    try:
        client = anthropic.Anthropic(timeout=settings.diagnosis_timeout_seconds)
    except Exception as exc:
        logger.info("Diagnosis is unavailable: %s", exc)
        return None

    # The constructor does not require a credential: it resolves one lazily and
    # a missing one surfaces at call time as a plain TypeError, which carries
    # no HTTP status and is not one of the SDK's error classes. Asking the
    # constructed client which credential it resolved is therefore the cheapest
    # reliable check, and it costs no network call.
    #
    # Reading these attributes rather than reading the environment directly
    # keeps the SDK's own precedence - API key, auth token, stored profile -
    # as the single source of truth instead of reimplementing it here and
    # drifting from it.
    if not any(
        getattr(client, slot, None)
        for slot in ("api_key", "auth_token", "credentials")
    ):
        logger.info(
            "Diagnosis is unavailable: no provider credential is configured."
        )
        return None

    return client


def diagnose(
    evidence: dict[str, Any],
    *,
    client: Any | None = None,
) -> tuple[DiagnosisOutput, str] | DiagnosisUnavailable:
    """Ask the model for a diagnosis, or report why it could not be produced.

    Returns the parsed output and the model that produced it, or a
    `DiagnosisUnavailable`. Never raises for an expected provider failure, so
    callers do not need a try block around it.

    The client is injectable so that tests exercise this function offline with
    a stub. A test that reached the network would be slow, non-deterministic
    and would cost money to run, so none of them do.
    """
    if not settings.diagnosis_enabled:
        return DiagnosisUnavailable(
            reason="disabled",
            detail="Diagnosis is turned off by configuration.",
        )

    if client is None:
        client = build_client()
    if client is None:
        return DiagnosisUnavailable(
            reason="no_credentials",
            detail=(
                "No provider credential is configured. Set ANTHROPIC_API_KEY in "
                "the environment to enable diagnosis."
            ),
        )

    try:
        import anthropic
    except ImportError:
        return DiagnosisUnavailable(
            reason="not_configured",
            detail="The provider SDK is not installed.",
        )

    try:
        response = client.beta.messages.parse(
            model=settings.diagnosis_model,
            max_tokens=settings.diagnosis_max_tokens,
            # Thinking is always on for this model family and its depth is
            # controlled by effort. A diagnosis is a focused analysis of a
            # small evidence set, so the default medium effort is appropriate;
            # raising it costs more without more evidence to reason over.
            output_config={"effort": settings.diagnosis_effort},
            # A policy decline is re-run on another model inside the same call
            # rather than returning nothing. Monitoring evidence is innocuous,
            # so this should never trigger; it is here so that an unexpected
            # decline degrades to a slightly different model instead of to no
            # diagnosis at all.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": render_evidence(evidence)}],
            output_format=DiagnosisOutput,
        )
    except anthropic.AuthenticationError:
        return DiagnosisUnavailable(
            reason="no_credentials",
            detail="The configured provider credential was rejected.",
        )
    except anthropic.PermissionDeniedError:
        return DiagnosisUnavailable(
            reason="no_credentials",
            detail="The credential lacks permission for this model.",
        )
    except anthropic.RateLimitError:
        return DiagnosisUnavailable(
            reason="rate_limited",
            detail="The provider rate limit was reached. Try again shortly.",
        )
    except anthropic.APITimeoutError:
        return DiagnosisUnavailable(
            reason="timeout",
            detail=(
                f"The provider did not respond within "
                f"{settings.diagnosis_timeout_seconds:.0f} seconds."
            ),
        )
    except anthropic.APIConnectionError:
        return DiagnosisUnavailable(
            reason="network_error",
            detail="The provider could not be reached.",
        )
    except TypeError as exc:
        # The SDK raises a bare TypeError, not one of its error classes, when
        # it cannot resolve a credential at request time. Caught separately so
        # that the most common real-world failure reports the reason a reader
        # can act on rather than being swept into the generic handler below.
        if "authentication" in str(exc).lower():
            return DiagnosisUnavailable(
                reason="no_credentials",
                detail=(
                    "No provider credential could be resolved. Set "
                    "ANTHROPIC_API_KEY in the environment to enable diagnosis."
                ),
            )
        logger.warning("Diagnosis failed with a type error: %s", exc)
        return DiagnosisUnavailable(
            reason="invalid_response",
            detail="The diagnosis request was malformed.",
        )
    except anthropic.APIStatusError as exc:
        # Ordered after the specific subclasses above, which are all
        # APIStatusError, so each is reported with its own cause.
        return DiagnosisUnavailable(
            reason="provider_error",
            detail=f"The provider returned HTTP {exc.status_code}.",
        )
    except Exception as exc:
        # Includes the SDK's validation error when the model's output does not
        # match the schema. Broad on purpose: an unexpected provider failure
        # must not take down the request that asked for a diagnosis.
        logger.warning("Diagnosis failed: %s: %s", type(exc).__name__, exc)
        return DiagnosisUnavailable(
            reason="invalid_response",
            detail="The provider response could not be interpreted.",
        )

    # A refusal means the whole fallback chain declined. Checked before reading
    # the content, which is empty or partial in that case.
    if getattr(response, "stop_reason", None) == "refusal":
        return DiagnosisUnavailable(
            reason="refused",
            detail="The provider declined to analyse this incident.",
        )

    parsed = getattr(response, "parsed_output", None)
    if not isinstance(parsed, DiagnosisOutput):
        return DiagnosisUnavailable(
            reason="invalid_response",
            detail="The provider returned no structured diagnosis.",
        )

    model_used = getattr(response, "model", settings.diagnosis_model)
    return parsed, model_used


def is_stale(incident: Incident, diagnosed_at: datetime, failure_count: int) -> bool:
    """Whether a stored diagnosis no longer describes the incident.

    A diagnosis is a paid, non-deterministic call, so it is reused rather than
    recomputed on every request. It stops being reusable once the incident has
    changed underneath it: more failures have accumulated, or it has since
    recovered, either of which is evidence the model did not have.

    Time alone does not make a diagnosis stale. An unchanged incident produces
    the same evidence an hour later, and charging for an identical answer would
    be waste.
    """
    if incident.failure_count != failure_count:
        return True
    if incident.is_resolved and incident.resolved_at is not None:
        return incident.resolved_at > diagnosed_at
    return False


def summarize_cost(response: Any) -> dict[str, int] | None:
    """Token usage, for the record stored alongside the diagnosis.

    Kept because a feature that spends money per call should be able to answer
    what it spent. Returns None when the shape is unrecognised rather than
    guessing at field names.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    try:
        return {
            "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        }
    except (TypeError, ValueError):
        return None


__all__ = [
    "ConfidenceLevel",
    "DiagnosisCategory",
    "DiagnosisOutput",
    "DiagnosisUnavailable",
    "SYSTEM_PROMPT",
    "build_client",
    "build_evidence",
    "diagnose",
    "is_stale",
    "render_evidence",
    "summarize_cost",
]
