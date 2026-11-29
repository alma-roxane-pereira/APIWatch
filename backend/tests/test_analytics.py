"""Tests for the analytics calculations.

These pin down the two judgment calls the module documents, because both are
invisible in the output and wrong either way would be believed:

- a degraded check counts as up
- only checks that produced a response count toward latency

Results are inserted directly with chosen timestamps. Driving these through
real checks would make the window arithmetic depend on wall-clock timing.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app import analytics
from app.models import Endpoint, ErrorType, HealthStatus, MonitoringResult

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def endpoint(db_session):
    item = Endpoint(name="Payment", url="https://api.example.com/pay")
    db_session.add(item)
    db_session.commit()
    return item


def add_result(
    db,
    endpoint_id: int,
    *,
    result: str,
    minutes_ago: int = 0,
    response_time_ms: float = 100.0,
    status_code: int | None = 200,
    error_type: str | None = None,
) -> MonitoringResult:
    record = MonitoringResult(
        endpoint_id=endpoint_id,
        status_code=status_code,
        response_time_ms=response_time_ms,
        result=result,
        error_type=error_type,
        checked_at=NOW - timedelta(minutes=minutes_ago),
    )
    db.add(record)
    db.commit()
    return record


class TestUptime:
    def test_no_history_gives_no_uptime_figure(self, db_session, endpoint):
        """An unchecked endpoint has unknown availability, not perfect.

        Returning 100% here would be a claim the data does not support, and it
        would make a newly registered endpoint indistinguishable from a
        healthy one.
        """
        stats = analytics.uptime_for(db_session, endpoint.id, now=NOW)
        assert stats.total_checks == 0
        assert stats.uptime_percent is None

    def test_all_operational_is_full_uptime(self, db_session, endpoint):
        for minute in range(10):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.OPERATIONAL,
                minutes_ago=minute,
            )

        assert analytics.uptime_for(db_session, endpoint.id, now=NOW).uptime_percent == 100.0

    def test_degraded_counts_as_up(self, db_session, endpoint):
        """The central judgment call in this module.

        A degraded endpoint answered every request correctly; it was slow. An
        uptime figure that counted slowness as an outage would report a
        working service as down.
        """
        for minute in range(5):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.DEGRADED,
                minutes_ago=minute,
                response_time_ms=3000,
            )

        stats = analytics.uptime_for(db_session, endpoint.id, now=NOW)
        assert stats.up_checks == 5
        assert stats.down_checks == 0
        assert stats.uptime_percent == 100.0

    def test_failed_checks_reduce_uptime(self, db_session, endpoint):
        for minute in range(99):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.OPERATIONAL,
                minutes_ago=minute,
            )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=99,
            status_code=500,
            error_type=ErrorType.HTTP_SERVER_ERROR,
        )

        stats = analytics.uptime_for(db_session, endpoint.id, now=NOW)
        assert stats.total_checks == 100
        assert stats.uptime_percent == 99.0

    def test_checks_outside_the_window_are_excluded(self, db_session, endpoint):
        add_result(
            db_session, endpoint.id, result=HealthStatus.OPERATIONAL, minutes_ago=10
        )
        # Two days old, outside a 24 hour window.
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=60 * 48,
            status_code=500,
        )

        stats = analytics.uptime_for(db_session, endpoint.id, hours=24, now=NOW)
        assert stats.total_checks == 1
        assert stats.uptime_percent == 100.0

    def test_another_endpoints_results_are_not_counted(self, db_session, endpoint):
        other = Endpoint(name="Other", url="https://other.example.com")
        db_session.add(other)
        db_session.commit()

        add_result(db_session, endpoint.id, result=HealthStatus.OPERATIONAL)
        add_result(
            db_session, other.id, result=HealthStatus.FAILED, status_code=500
        )

        assert analytics.uptime_for(db_session, endpoint.id, now=NOW).total_checks == 1


class TestLatency:
    def test_no_history_gives_no_figures(self, db_session, endpoint):
        stats = analytics.latency_for(db_session, endpoint.id, now=NOW)
        assert stats.samples == 0
        assert stats.average_ms is None
        assert stats.minimum_ms is None

    def test_average_minimum_and_maximum(self, db_session, endpoint):
        for index, value in enumerate([100.0, 200.0, 300.0]):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.OPERATIONAL,
                minutes_ago=index,
                response_time_ms=value,
            )

        stats = analytics.latency_for(db_session, endpoint.id, now=NOW)
        assert stats.samples == 3
        assert stats.average_ms == 200.0
        assert stats.minimum_ms == 100.0
        assert stats.maximum_ms == 300.0

    def test_checks_without_a_response_are_excluded(self, db_session, endpoint):
        """The second judgment call in this module.

        A timeout's duration is the configured timeout, and a refused
        connection's is almost nothing. Averaging either in would describe the
        failure rather than the service's speed, and a 10 second timeout would
        swamp every real measurement.
        """
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.OPERATIONAL,
            response_time_ms=100.0,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=1,
            response_time_ms=10_000.0,
            status_code=None,
            error_type=ErrorType.TIMEOUT,
        )

        stats = analytics.latency_for(db_session, endpoint.id, now=NOW)
        assert stats.samples == 1
        assert stats.average_ms == 100.0

    def test_an_http_error_still_counts_toward_latency(self, db_session, endpoint):
        """A 500 arrived, so its timing is a real measurement of the service."""
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            response_time_ms=250.0,
            status_code=500,
            error_type=ErrorType.HTTP_SERVER_ERROR,
        )

        stats = analytics.latency_for(db_session, endpoint.id, now=NOW)
        assert stats.samples == 1
        assert stats.average_ms == 250.0


class TestErrorCounts:
    def test_failures_are_grouped_by_category(self, db_session, endpoint):
        """Twenty timeouts and twenty 500s are the same uptime, different bugs."""
        for index in range(3):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.FAILED,
                minutes_ago=index,
                status_code=None,
                error_type=ErrorType.TIMEOUT,
            )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=5,
            status_code=500,
            error_type=ErrorType.HTTP_SERVER_ERROR,
        )

        counts = analytics.error_counts_for(db_session, endpoint.id, now=NOW)
        assert counts == {ErrorType.TIMEOUT: 3, ErrorType.HTTP_SERVER_ERROR: 1}

    def test_most_frequent_category_is_listed_first(self, db_session, endpoint):
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            status_code=500,
            error_type=ErrorType.HTTP_SERVER_ERROR,
        )
        for index in range(4):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.FAILED,
                minutes_ago=index + 1,
                status_code=None,
                error_type=ErrorType.DNS_FAILURE,
            )

        counts = analytics.error_counts_for(db_session, endpoint.id, now=NOW)
        assert list(counts) == [ErrorType.DNS_FAILURE, ErrorType.HTTP_SERVER_ERROR]

    def test_successful_checks_contribute_nothing(self, db_session, endpoint):
        add_result(db_session, endpoint.id, result=HealthStatus.OPERATIONAL)
        assert analytics.error_counts_for(db_session, endpoint.id, now=NOW) == {}


class TestConsecutiveFailures:
    def test_no_history_is_no_streak(self, db_session, endpoint):
        assert analytics.count_consecutive_failures(db_session, endpoint.id) == 0

    def test_unbroken_run_of_failures_is_counted(self, db_session, endpoint):
        for index in range(3):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.FAILED,
                minutes_ago=index,
                status_code=500,
                error_type=ErrorType.HTTP_SERVER_ERROR,
            )

        assert analytics.count_consecutive_failures(db_session, endpoint.id) == 3

    def test_a_success_breaks_the_run(self, db_session, endpoint):
        """Only the run up to the most recent check counts.

        Older failures are history. An endpoint that has recovered is not in
        an incident, however many times it failed yesterday.
        """
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=10,
            status_code=500,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=9,
            status_code=500,
        )
        add_result(
            db_session, endpoint.id, result=HealthStatus.OPERATIONAL, minutes_ago=1
        )

        assert analytics.count_consecutive_failures(db_session, endpoint.id) == 0

    def test_a_degraded_check_breaks_the_run(self, db_session, endpoint):
        """Degraded is not failed, so it ends a failure streak."""
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=5,
            status_code=500,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.DEGRADED,
            minutes_ago=1,
            response_time_ms=4000,
        )

        assert analytics.count_consecutive_failures(db_session, endpoint.id) == 0


class TestResponseTimeTrend:
    def test_every_bucket_is_returned_including_empty_ones(
        self, db_session, endpoint
    ):
        """A chart needs a continuous axis.

        Dropping quiet buckets would compress a monitoring gap into a straight
        line and hide the fact that nothing was measured.
        """
        add_result(db_session, endpoint.id, result=HealthStatus.OPERATIONAL)

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )
        assert len(trend) == 24
        assert sum(1 for point in trend if point.average_ms is None) == 23

    def test_results_land_in_the_bucket_matching_their_time(
        self, db_session, endpoint
    ):
        # 30 minutes ago falls in the final bucket of a 24-hour, 24-bucket
        # series, each bucket being one hour wide.
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.OPERATIONAL,
            minutes_ago=30,
            response_time_ms=150.0,
        )

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )
        assert trend[-1].average_ms == 150.0
        assert trend[-1].checks == 1

    def test_bucket_average_is_the_mean_of_its_samples(self, db_session, endpoint):
        for minutes, value in ((10, 100.0), (20, 300.0)):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.OPERATIONAL,
                minutes_ago=minutes,
                response_time_ms=value,
            )

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )
        assert trend[-1].average_ms == 200.0

    def test_failures_are_counted_but_excluded_from_the_average(
        self, db_session, endpoint
    ):
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.OPERATIONAL,
            minutes_ago=10,
            response_time_ms=100.0,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=20,
            response_time_ms=9000.0,
            status_code=None,
            error_type=ErrorType.TIMEOUT,
        )

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )
        assert trend[-1].average_ms == 100.0
        assert trend[-1].failures == 1
        assert trend[-1].checks == 2

    def test_a_failure_with_a_status_code_is_counted_once(
        self, db_session, endpoint
    ):
        """A failed check that returned a status must not be counted twice.

        Such a check belongs to three series at once: it is a check, it is a
        failure, and its duration is a real latency measurement because a
        response did arrive. The original implementation derived the check
        total as samples + failures, which counted this case twice and
        reported four checks as eight.

        The earlier failure test used a timeout, where status_code is None and
        the two sets do not overlap, so it passed while the bug was present.
        """
        for index in range(4):
            add_result(
                db_session,
                endpoint.id,
                result=HealthStatus.FAILED,
                minutes_ago=index,
                response_time_ms=200.0,
                status_code=404,
                error_type=ErrorType.HTTP_CLIENT_ERROR,
            )

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )
        bucket = trend[-1]

        assert bucket.checks == 4
        assert bucket.failures == 4
        # The latency is still a real measurement: the response arrived.
        assert bucket.average_ms == 200.0

    def test_check_total_equals_the_number_of_rows(self, db_session, endpoint):
        """Whatever the mix of outcomes, the totals must add up.

        Stated as an invariant rather than a specific case, so any future
        change to the categorisation cannot quietly break the arithmetic.
        """
        add_result(
            db_session, endpoint.id, result=HealthStatus.OPERATIONAL, minutes_ago=1
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.DEGRADED,
            minutes_ago=2,
            response_time_ms=3000.0,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=3,
            status_code=500,
            error_type=ErrorType.HTTP_SERVER_ERROR,
        )
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.FAILED,
            minutes_ago=4,
            status_code=None,
            error_type=ErrorType.TIMEOUT,
        )

        trend = analytics.response_time_trend(
            db_session, endpoint.id, hours=24, buckets=24, now=NOW
        )

        assert sum(point.checks for point in trend) == 4
        assert sum(point.failures for point in trend) == 2

    def test_zero_buckets_is_rejected(self, db_session, endpoint):
        with pytest.raises(ValueError):
            analytics.response_time_trend(db_session, endpoint.id, buckets=0)


class TestDegradationDetection:
    def _fill(self, db, endpoint_id, *, minutes_from, minutes_to, value):
        for minute in range(minutes_from, minutes_to):
            add_result(
                db,
                endpoint_id,
                result=HealthStatus.OPERATIONAL,
                minutes_ago=minute,
                response_time_ms=value,
            )

    def test_too_few_samples_is_not_a_verdict(self, db_session, endpoint):
        """One slow request in a quiet hour is not a regression.

        Without a sample floor this reads as a large percentage change, and an
        alert that fires on one sample is one people learn to ignore.
        """
        add_result(
            db_session,
            endpoint.id,
            result=HealthStatus.OPERATIONAL,
            response_time_ms=5000.0,
        )

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert signal.is_degrading is False
        assert signal.change_percent is None
        assert "Not enough samples" in signal.reason

    def test_stable_response_times_are_not_degrading(self, db_session, endpoint):
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=200.0)
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=200, value=200.0
        )

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert signal.is_degrading is False
        assert signal.change_percent == 0.0

    def test_a_large_increase_is_flagged(self, db_session, endpoint):
        """The worked example from the project proposal: 200 ms to 350 ms."""
        # Baseline: everything from 1 to 25 hours ago.
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=400, value=200.0
        )
        # Recent: the last hour.
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=350.0)

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert signal.is_degrading is True
        assert signal.change_percent == 75.0
        assert signal.baseline_average_ms == 200.0
        assert signal.recent_average_ms == 350.0

    def test_an_improvement_is_not_flagged(self, db_session, endpoint):
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=400, value=400.0
        )
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=100.0)

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert signal.is_degrading is False
        assert signal.change_percent == -75.0

    def test_a_change_below_the_threshold_is_not_flagged(self, db_session, endpoint):
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=400, value=200.0
        )
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=220.0)

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert signal.change_percent == 10.0
        assert signal.is_degrading is False

    def test_the_baseline_excludes_the_recent_window(self, db_session, endpoint):
        """The windows must not overlap.

        If the baseline contained the recent period, the recent change would
        dilute the figure it is being compared against, and a long enough
        recent window would mask itself entirely.
        """
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=400, value=100.0
        )
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=1000.0)

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        # The baseline is unaffected by the recent spike.
        assert signal.baseline_average_ms == 100.0
        assert signal.recent_average_ms == 1000.0
        assert signal.change_percent == 900.0

    def test_the_reason_is_populated_even_when_not_degrading(
        self, db_session, endpoint
    ):
        self._fill(
            db_session, endpoint.id, minutes_from=70, minutes_to=400, value=200.0
        )
        self._fill(db_session, endpoint.id, minutes_from=0, minutes_to=30, value=200.0)

        signal = analytics.detect_degradation(db_session, endpoint.id, now=NOW)
        assert "below the" in signal.reason


class TestOverview:
    def test_empty_platform_reports_zeroes_not_nulls(self, db_session):
        """Counts are reported for every status so the UI need not guess."""
        summary = analytics.overview(db_session, now=NOW)

        assert summary.total_endpoints == 0
        assert summary.uptime.uptime_percent is None
        assert set(summary.status_counts) >= {
            HealthStatus.OPERATIONAL,
            HealthStatus.DEGRADED,
            HealthStatus.FAILED,
            HealthStatus.UNKNOWN,
        }
        assert summary.status_counts[HealthStatus.FAILED] == 0

    def test_endpoints_are_counted_by_their_current_status(self, db_session):
        db_session.add_all(
            [
                Endpoint(
                    name="A",
                    url="https://a.example",
                    last_status=HealthStatus.OPERATIONAL,
                ),
                Endpoint(
                    name="B",
                    url="https://b.example",
                    last_status=HealthStatus.FAILED,
                ),
                Endpoint(
                    name="C",
                    url="https://c.example",
                    last_status=HealthStatus.FAILED,
                ),
            ]
        )
        db_session.commit()

        summary = analytics.overview(db_session, now=NOW)
        assert summary.total_endpoints == 3
        assert summary.status_counts[HealthStatus.FAILED] == 2
        assert summary.status_counts[HealthStatus.OPERATIONAL] == 1

    def test_inactive_endpoints_are_reported_separately(self, db_session):
        db_session.add_all(
            [
                Endpoint(name="A", url="https://a.example", is_active=True),
                Endpoint(name="B", url="https://b.example", is_active=False),
            ]
        )
        db_session.commit()

        summary = analytics.overview(db_session, now=NOW)
        assert summary.total_endpoints == 2
        assert summary.active_endpoints == 1

    def test_figures_aggregate_across_every_endpoint(self, db_session):
        first = Endpoint(name="A", url="https://a.example")
        second = Endpoint(name="B", url="https://b.example")
        db_session.add_all([first, second])
        db_session.commit()

        add_result(
            db_session,
            first.id,
            result=HealthStatus.OPERATIONAL,
            response_time_ms=100.0,
        )
        add_result(
            db_session,
            second.id,
            result=HealthStatus.OPERATIONAL,
            minutes_ago=1,
            response_time_ms=300.0,
        )

        summary = analytics.overview(db_session, now=NOW)
        assert summary.uptime.total_checks == 2
        assert summary.latency.average_ms == 200.0


class TestSlowestEndpoints:
    def test_endpoints_are_ordered_slowest_first(self, db_session):
        fast = Endpoint(name="Fast", url="https://fast.example")
        slow = Endpoint(name="Slow", url="https://slow.example")
        db_session.add_all([fast, slow])
        db_session.commit()

        add_result(
            db_session, fast.id, result=HealthStatus.OPERATIONAL, response_time_ms=50.0
        )
        add_result(
            db_session,
            slow.id,
            result=HealthStatus.OPERATIONAL,
            minutes_ago=1,
            response_time_ms=2000.0,
        )

        ranked = analytics.slowest_endpoints(db_session, now=NOW)
        assert [name for _, name, _ in ranked] == ["Slow", "Fast"]
        assert ranked[0][2] == 2000.0

    def test_endpoints_with_no_measurements_are_omitted(self, db_session):
        """An endpoint with no response has no average to rank it by."""
        measured = Endpoint(name="Measured", url="https://m.example")
        unmeasured = Endpoint(name="Unmeasured", url="https://u.example")
        db_session.add_all([measured, unmeasured])
        db_session.commit()

        add_result(
            db_session,
            measured.id,
            result=HealthStatus.OPERATIONAL,
            response_time_ms=100.0,
        )

        ranked = analytics.slowest_endpoints(db_session, now=NOW)
        assert [name for _, name, _ in ranked] == ["Measured"]

    def test_the_list_is_limited(self, db_session):
        for index in range(10):
            item = Endpoint(name=f"E{index}", url=f"https://e{index}.example")
            db_session.add(item)
            db_session.commit()
            add_result(
                db_session,
                item.id,
                result=HealthStatus.OPERATIONAL,
                response_time_ms=float(index * 10),
            )

        assert len(analytics.slowest_endpoints(db_session, limit=3, now=NOW)) == 3
