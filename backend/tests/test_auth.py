"""Tests for authentication.

The rest of the suite proves that authenticated access works, because its
shared client carries a real token. This file proves the other half: that an
unauthenticated caller is refused, that a bad token is refused, and that the
application will not start in a state where it believes it is protected but
is not.
"""

import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.security import (
    ConfigurationError,
    authenticate,
    check_configuration,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)

from .conftest import TEST_PASSWORD, TEST_USERNAME


class TestPasswordHashing:
    def test_a_password_verifies_against_its_own_hash(self):
        assert verify_password("swordfish", hash_password("swordfish")) is True

    def test_a_wrong_password_does_not_verify(self):
        assert verify_password("swordfish", hash_password("other")) is False

    def test_the_same_password_hashes_differently_each_time(self):
        """bcrypt salts every hash.

        Two identical passwords must not produce identical hashes, or a leaked
        store would reveal which accounts share a password.
        """
        assert hash_password("swordfish") != hash_password("swordfish")

    def test_a_malformed_hash_fails_closed(self):
        """A corrupt configuration value rejects logins; it does not crash.

        An exception here would return a 500 containing a traceback that
        reveals what the stored value looks like.
        """
        assert verify_password("swordfish", "not-a-bcrypt-hash") is False
        assert verify_password("swordfish", "") is False

    def test_an_overlong_password_is_rejected_rather_than_truncated(self):
        """bcrypt silently ignores anything past 72 bytes.

        Accepting such a password would leave the user believing they had far
        more entropy protecting the account than they did, so it is refused
        with an explanation instead.
        """
        with pytest.raises(ValueError, match="72"):
            hash_password("x" * 100)


class TestTokens:
    def test_a_token_round_trips(self):
        token = create_access_token("someone")
        assert decode_access_token(token) == "someone"

    def test_a_tampered_token_is_rejected(self):
        token = create_access_token("someone")
        # Flip a character in the signature.
        tampered = token[:-4] + ("aaaa" if not token.endswith("aaaa") else "bbbb")
        assert decode_access_token(tampered) is None

    def test_a_token_signed_with_another_secret_is_rejected(self, monkeypatch):
        """The signature, not the shape, is what makes a token valid."""
        token = create_access_token("someone")

        monkeypatch.setattr(settings, "jwt_secret", "a-completely-different-secret")
        assert decode_access_token(token) is None

    def test_an_expired_token_is_rejected(self):
        token = create_access_token("someone", expires_in=timedelta(seconds=-1))
        assert decode_access_token(token) is None

    def test_garbage_is_rejected_without_raising(self):
        for value in ("", "abc", "a.b.c", "Bearer x"):
            assert decode_access_token(value) is None


class TestAuthenticate:
    def test_correct_credentials_return_the_username(self):
        assert authenticate(TEST_USERNAME, TEST_PASSWORD) == TEST_USERNAME

    def test_a_wrong_password_is_refused(self):
        assert authenticate(TEST_USERNAME, "wrong") is None

    def test_a_wrong_username_is_refused(self):
        assert authenticate("someone-else", TEST_PASSWORD) is None

    def test_both_wrong_is_refused(self):
        assert authenticate("someone-else", "wrong") is None

    def test_a_wrong_username_still_costs_a_password_check(self):
        """The two failures must take comparable time.

        Returning early on an unknown username would make a wrong name
        measurably faster than a wrong password, turning the login endpoint
        into a way to confirm the account name. bcrypt dominates the cost, so
        the check must run in both cases.

        The bound is deliberately loose: this asserts that the expensive work
        happens at all, which is the property that matters, without being a
        timing benchmark that fails on a loaded machine.
        """
        def elapsed(username: str, password: str) -> float:
            start = time.perf_counter()
            authenticate(username, password)
            return time.perf_counter() - start

        wrong_password = min(elapsed(TEST_USERNAME, "wrong") for _ in range(3))
        wrong_username = min(elapsed("someone-else", "wrong") for _ in range(3))

        # A short-circuit would make the username case orders of magnitude
        # faster. Anything within 10x means the hash ran in both.
        assert wrong_username > wrong_password / 10


class TestLoginRoute:
    def test_correct_credentials_return_a_token(self, anonymous_client):
        response = anonymous_client.post(
            "/api/auth/token",
            data={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        )
        assert response.status_code == 200

        body = response.json()
        assert body["token_type"] == "bearer"
        assert body["expires_in_seconds"] > 0
        assert decode_access_token(body["access_token"]) == TEST_USERNAME

    def test_wrong_credentials_return_401(self, anonymous_client):
        response = anonymous_client.post(
            "/api/auth/token",
            data={"username": TEST_USERNAME, "password": "wrong"},
        )
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"

    def test_the_failure_does_not_reveal_which_half_was_wrong(self, anonymous_client):
        """Both failures must be indistinguishable to the caller.

        Otherwise the endpoint answers "does this username exist", which is
        the first thing an attacker wants to know.
        """
        bad_password = anonymous_client.post(
            "/api/auth/token",
            data={"username": TEST_USERNAME, "password": "wrong"},
        )
        bad_username = anonymous_client.post(
            "/api/auth/token",
            data={"username": "someone-else", "password": TEST_PASSWORD},
        )

        assert bad_password.status_code == bad_username.status_code
        assert bad_password.json() == bad_username.json()

    def test_the_response_never_contains_the_hash(self, anonymous_client):
        response = anonymous_client.post(
            "/api/auth/token",
            data={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        )
        assert "$2b$" not in response.text
        assert settings.auth_password_hash not in response.text


class TestRoutesRequireAuthentication:
    """Every data route must refuse an unauthenticated caller.

    Parameterised over the routes rather than written one by one, so that the
    list is a visible inventory. A route added to a protected router inherits
    the dependency automatically; this is the test that would catch a new
    router being registered without one.
    """

    # (method, URL to request, path as OpenAPI templates it). Both forms are
    # needed: the first to make a real request, the second to reconcile this
    # list against the application's own route table below.
    PROTECTED = [
        ("get", "/api/endpoints", "/api/endpoints"),
        ("post", "/api/endpoints", "/api/endpoints"),
        ("get", "/api/endpoints/1", "/api/endpoints/{endpoint_id}"),
        ("patch", "/api/endpoints/1", "/api/endpoints/{endpoint_id}"),
        ("delete", "/api/endpoints/1", "/api/endpoints/{endpoint_id}"),
        ("post", "/api/endpoints/1/check", "/api/endpoints/{endpoint_id}/check"),
        ("get", "/api/endpoints/1/history", "/api/endpoints/{endpoint_id}/history"),
        ("get", "/api/endpoints/1/analytics", "/api/endpoints/{endpoint_id}/analytics"),
        ("get", "/api/analytics/overview", "/api/analytics/overview"),
        ("get", "/api/logs", "/api/logs"),
        ("get", "/api/incidents", "/api/incidents"),
        ("get", "/api/incidents/1", "/api/incidents/{incident_id}"),
        ("patch", "/api/incidents/1", "/api/incidents/{incident_id}"),
        ("post", "/api/incidents/1/diagnose", "/api/incidents/{incident_id}/diagnose"),
        ("get", "/api/incidents/1/diagnosis", "/api/incidents/{incident_id}/diagnosis"),
    ]

    @pytest.mark.parametrize("method,path,_template", PROTECTED)
    def test_without_a_token(self, anonymous_client, method, path, _template):
        response = getattr(anonymous_client, method)(path)
        assert response.status_code == 401, (
            f"{method.upper()} {path} answered {response.status_code} to an "
            "unauthenticated request"
        )

    @pytest.mark.parametrize("method,path,_template", PROTECTED)
    def test_with_an_invalid_token(self, anonymous_client, method, path, _template):
        response = getattr(anonymous_client, method)(
            path, headers={"Authorization": "Bearer not-a-real-token"}
        )
        assert response.status_code == 401

    def test_the_protected_list_covers_every_route(self):
        """The inventory above must not fall behind the application.

        Without this, a new route would be protected by the router dependency
        but unverified, and a new *router* registered without the dependency
        would go unnoticed entirely.
        """
        documented = {(method, template) for method, _url, template in self.PROTECTED}
        open_by_design = {
            ("get", "/api/health"),
            ("post", "/api/auth/token"),
        }

        actual = {
            (method.lower(), path)
            for path, operations in app.openapi()["paths"].items()
            for method in operations
        }

        unaccounted = actual - documented - open_by_design
        assert not unaccounted, (
            "These routes are neither listed as protected nor as open by "
            f"design: {sorted(unaccounted)}"
        )


class TestOpenByDesign:
    def test_health_needs_no_token(self, anonymous_client):
        """Load balancers and uptime checks call this without credentials.

        It reports only that the process is up, which is the one fact an
        unauthenticated caller can already determine by connecting.
        """
        assert anonymous_client.get("/api/health").status_code == 200

    def test_health_reveals_nothing_about_the_monitored_endpoints(
        self, anonymous_client
    ):
        body = anonymous_client.get("/api/health").text.lower()
        for leak in ("endpoint", "incident", "url", "error"):
            assert leak not in body


class TestStartupConfiguration:
    """The application must not start believing it is protected when it is not.

    These are the tests behind the fail-fast decision. Each alternative - a
    generated secret, a default secret, starting anyway - is worse, and the
    reasoning is in the module docstring.
    """

    def test_a_configured_instance_starts(self):
        check_configuration()  # The suite's own configuration is valid.

    def test_a_missing_password_hash_stops_startup(self, monkeypatch):
        monkeypatch.setattr(settings, "auth_password_hash", "")
        with pytest.raises(ConfigurationError, match="AUTH_PASSWORD_HASH"):
            check_configuration()

    def test_a_missing_secret_stops_startup(self, monkeypatch):
        monkeypatch.setattr(settings, "jwt_secret", "")
        with pytest.raises(ConfigurationError, match="JWT_SECRET"):
            check_configuration()

    def test_a_short_secret_stops_startup(self, monkeypatch):
        """A guessable signing key is the same as no signing key."""
        monkeypatch.setattr(settings, "jwt_secret", "short")
        with pytest.raises(ConfigurationError, match="32"):
            check_configuration()

    def test_the_error_names_the_command_that_fixes_it(self, monkeypatch):
        """An actionable error, not just a refusal."""
        monkeypatch.setattr(settings, "auth_password_hash", "")
        monkeypatch.setattr(settings, "jwt_secret", "")

        with pytest.raises(ConfigurationError) as caught:
            check_configuration()

        message = str(caught.value)
        assert "app.hash_password" in message
        assert "AUTH_ENABLED=false" in message

    def test_disabling_authentication_is_allowed_but_warned(self, monkeypatch, caplog):
        """Running open must be possible locally, and must be loud.

        Someone running this on their own machine should not be forced to
        configure credentials, but nobody should do it by accident.
        """
        monkeypatch.setattr(settings, "auth_enabled", False)

        with caplog.at_level("WARNING"):
            check_configuration()

        assert "DISABLED" in caplog.text
        assert "open" in caplog.text.lower()


class TestDisabledAuthentication:
    def test_routes_are_reachable_without_a_token(self, monkeypatch, in_memory_engine):
        """With authentication off, the dependency admits the request.

        The route signatures do not change: the same dependency runs and
        returns a fixed name, so there is no second, untested code path
        through the application.
        """
        from app.db import get_db
        from sqlalchemy.orm import sessionmaker

        monkeypatch.setattr(settings, "auth_enabled", False)

        TestingSession = sessionmaker(
            bind=in_memory_engine, autoflush=False, expire_on_commit=False
        )

        def override_get_db():
            db = TestingSession()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                assert client.get("/api/endpoints").status_code == 200
        finally:
            app.dependency_overrides.clear()
