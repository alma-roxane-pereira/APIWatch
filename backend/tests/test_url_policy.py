"""Tests for the server-side request forgery guard.

These are written as attacks rather than as feature checks. Each test names
what an attacker would try and asserts that it is refused, because that is
what the module exists for.

DNS resolution is stubbed by the autouse resolver fixture, so no test here
depends on what public DNS returns.
"""

import pytest

from app.url_policy import (
    DestinationNotAllowed,
    validate_destination,
)


def reason(url: str, **kwargs) -> str:
    """Validate a URL that is expected to be refused and return the reason code."""
    with pytest.raises(DestinationNotAllowed) as caught:
        validate_destination(url, **kwargs)
    return caught.value.code


class TestPermittedDestinations:
    def test_public_https_url_is_allowed(self):
        destination = validate_destination("https://api.example.com/v1/status")
        assert destination.host == "api.example.com"
        assert destination.scheme == "https"

    def test_public_http_url_is_allowed(self):
        assert validate_destination("http://api.example.com/health").scheme == "http"

    def test_explicit_port_is_preserved(self):
        destination = validate_destination("https://api.example.com:8443/v1")
        assert destination.port == 8443

    def test_public_ip_literal_is_allowed(self):
        destination = validate_destination("https://93.184.216.34/status")
        assert destination.addresses == ("93.184.216.34",)

    def test_resolved_addresses_are_reported(self, resolver):
        resolver.map("api.example.com", "93.184.216.34", "93.184.216.35")
        destination = validate_destination("https://api.example.com/v1")
        assert destination.addresses == ("93.184.216.34", "93.184.216.35")


class TestSchemeRestrictions:
    """Only HTTP and HTTPS may be monitored."""

    def test_file_scheme_is_refused(self):
        """file:// would read the server's own filesystem."""
        assert reason("file:///etc/passwd") == "scheme_not_allowed"

    def test_gopher_scheme_is_refused(self):
        """gopher:// is a classic way to smuggle arbitrary bytes to a socket."""
        assert reason("gopher://127.0.0.1:6379/_FLUSHALL") == "scheme_not_allowed"

    def test_ftp_scheme_is_refused(self):
        assert reason("ftp://files.example.com/x") == "scheme_not_allowed"

    def test_missing_scheme_is_refused(self):
        assert reason("api.example.com/v1") == "scheme_not_allowed"

    def test_scheme_casing_does_not_bypass_the_check(self):
        assert validate_destination("HTTPS://api.example.com/v1").scheme == "https"


class TestLoopbackAndPrivateAddresses:
    """The monitor must not be usable to reach its own host or network."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/admin",
            "http://127.0.0.2/admin",
            "http://localhost/admin",
            "http://[::1]/admin",
        ],
    )
    def test_loopback_is_refused(self, url, resolver):
        resolver.map("localhost", "127.0.0.1")
        assert reason(url) in {"blocked_address", "blocked_hostname"}

    @pytest.mark.parametrize(
        "url",
        [
            "http://10.0.0.5/",
            "http://172.16.0.5/",
            "http://192.168.1.1/",
            "http://[fd00::1]/",
        ],
    )
    def test_private_ranges_are_refused(self, url):
        assert reason(url) == "blocked_address"

    def test_unspecified_address_is_refused(self):
        """0.0.0.0 reaches local services on many stacks."""
        assert reason("http://0.0.0.0:8000/") == "blocked_address"


class TestCloudMetadataEndpoints:
    """The highest-value target: unauthenticated credentials over plain HTTP."""

    def test_aws_and_azure_metadata_address_is_refused(self):
        assert (
            reason("http://169.254.169.254/latest/meta-data/iam/security-credentials/")
            == "blocked_address"
        )

    def test_google_metadata_hostname_is_refused(self):
        assert reason("http://metadata.google.internal/computeMetadata/v1/")  == (
            "blocked_hostname"
        )

    def test_link_local_range_is_refused(self):
        assert reason("http://169.254.1.1/") == "blocked_address"

    def test_alibaba_metadata_address_is_refused(self):
        """100.64.0.0/10 is shared address space, not public."""
        assert reason("http://100.100.100.200/latest/meta-data/") == "blocked_address"


class TestDnsBasedBypasses:
    """Checking the hostname text is not enough; the address decides."""

    def test_hostname_resolving_to_loopback_is_refused(self, resolver):
        """An attacker controls their own DNS records.

        The name looks public and ordinary. Only resolution reveals that it
        points at the monitor's own host.
        """
        resolver.map("evil.example.com", "127.0.0.1")
        assert reason("https://evil.example.com/") == "blocked_address"

    def test_hostname_resolving_to_a_private_address_is_refused(self, resolver):
        resolver.map("internal.example.com", "10.1.2.3")
        assert reason("https://internal.example.com/") == "blocked_address"

    def test_hostname_resolving_to_metadata_is_refused(self, resolver):
        resolver.map("innocent.example.com", "169.254.169.254")
        assert reason("https://innocent.example.com/") == "blocked_address"

    def test_every_resolved_address_is_checked_not_only_the_first(self, resolver):
        """A name can return a permitted and a forbidden address together.

        Validating only the first would pass, while the HTTP client might
        connect to either. All of them must be acceptable.
        """
        resolver.map("mixed.example.com", "93.184.216.34", "127.0.0.1")
        assert reason("https://mixed.example.com/") == "blocked_address"

    def test_unresolvable_hostname_is_refused(self, resolver):
        """A name that cannot be resolved cannot be shown to be safe."""
        resolver.fail("does-not-exist.example.com")
        assert reason("https://does-not-exist.example.com/") == "unresolvable_host"


class TestAddressObfuscation:
    """Alternative spellings of an address must not slip through."""

    def test_decimal_encoded_loopback_is_refused(self, resolver):
        """http://2130706433/ is 127.0.0.1 written as a single integer.

        It is not a valid address literal, so it falls through to DNS, where
        the resolver returns the real address and the normal check applies.
        """
        resolver.map("2130706433", "127.0.0.1")
        assert reason("http://2130706433/") == "blocked_address"

    def test_ipv4_mapped_ipv6_loopback_is_refused(self):
        """::ffff:127.0.0.1 names the loopback interface in IPv6 form.

        Judged as a plain IPv6 address it could pass, so the mapped address is
        unwrapped before the decision.
        """
        assert reason("http://[::ffff:127.0.0.1]/") == "blocked_address"

    def test_ipv4_mapped_ipv6_private_address_is_refused(self):
        assert reason("http://[::ffff:10.0.0.1]/") == "blocked_address"

    def test_trailing_dot_hostname_is_normalised(self, resolver):
        """api.example.com. and api.example.com are the same host."""
        resolver.map("api.example.com", "127.0.0.1")
        assert reason("https://api.example.com./") == "blocked_address"

    def test_uppercase_hostname_is_normalised(self, resolver):
        resolver.map("api.example.com", "127.0.0.1")
        assert reason("https://API.EXAMPLE.COM/") == "blocked_address"


class TestCredentialsInUrl:
    def test_credentials_in_the_url_are_refused(self):
        """They would be sent on every check and logged by the target."""
        assert (
            reason("https://admin:hunter2@api.example.com/v1")
            == "credentials_in_url"
        )

    def test_username_alone_is_refused(self):
        assert reason("https://admin@api.example.com/v1") == "credentials_in_url"


class TestMalformedInput:
    def test_empty_url_is_refused(self):
        assert reason("") == "missing_url"

    def test_whitespace_only_url_is_refused(self):
        assert reason("   ") == "missing_url"

    def test_url_with_no_host_is_refused(self):
        assert reason("https:///path") == "missing_host"

    def test_overlong_url_is_refused(self):
        assert reason("https://api.example.com/" + "a" * 3000) == "url_too_long"

    def test_invalid_port_is_refused(self):
        assert reason("https://api.example.com:notaport/") in {
            "invalid_port",
            "invalid_host",
        }


class TestDevelopmentOverride:
    """The override exists for local development and must be explicit."""

    def test_loopback_is_allowed_when_private_destinations_are_permitted(self):
        destination = validate_destination(
            "http://127.0.0.1:8000/api/health", allow_private=True
        )
        assert destination.host == "127.0.0.1"

    def test_the_override_does_not_relax_the_scheme_allowlist(self):
        """Permitting private addresses must not permit arbitrary schemes."""
        assert (
            reason("file:///etc/passwd", allow_private=True) == "scheme_not_allowed"
        )

    def test_the_override_does_not_permit_credentials_in_the_url(self):
        assert (
            reason("http://u:p@127.0.0.1/", allow_private=True)
            == "credentials_in_url"
        )

    def test_the_default_policy_refuses_private_destinations(self):
        """The safe behaviour must be what happens when nothing is configured."""
        assert reason("http://127.0.0.1:8000/api/health") == "blocked_address"
