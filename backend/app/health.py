"""Health classification for monitoring results.

Deciding what a check means is kept separate from performing the check. This
function touches no network, no database and no clock, so the rule most likely
to change can be read, reasoned about and tested on its own.
"""

from .models import HealthStatus


def classify_result(
    status_code: int | None,
    response_time_ms: float,
    expected_status_codes: list[int],
    latency_threshold_ms: int,
) -> str:
    """Classify a single monitoring check.

    The order of these checks is part of the rule, not an implementation
    detail:

    1. No status code means the response never arrived at all, so no other
       comparison is meaningful.
    2. Correctness is judged before speed, because a fast but wrong response
       is still a failure.
    3. A correct response that was too slow is degraded rather than failed:
       the endpoint works, but badly, and the two need different handling.

    Args:
        status_code: The HTTP status received, or None when the request did
            not complete (timeout, DNS failure, refused connection).
        response_time_ms: How long the request took, in milliseconds.
        expected_status_codes: Status codes the owner considers healthy for
            this endpoint. A 404 is a correct answer for some endpoints, so
            this is configuration rather than a fixed rule.
        latency_threshold_ms: The highest response time still considered
            healthy. Equal to the threshold is acceptable; above it is not.

    Returns:
        One of the HealthStatus values.
    """
    if status_code is None:
        return HealthStatus.FAILED

    if status_code not in expected_status_codes:
        return HealthStatus.FAILED

    if response_time_ms > latency_threshold_ms:
        return HealthStatus.DEGRADED

    return HealthStatus.OPERATIONAL
