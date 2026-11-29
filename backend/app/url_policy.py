"""Deciding whether APIWatch is permitted to send a request to a URL.

APIWatch accepts a URL from a user and then makes its server send a request to
it. That is server-side request forgery by design, and the only thing
separating the intended feature from the vulnerability is this module.

The attack it prevents
----------------------
A server usually sits inside a network that holds things the public internet
cannot reach: internal admin panels, databases, and on every major cloud
provider an unauthenticated metadata service that hands out credentials to
anything that asks from the right address. A user who can choose the
destination of a server-side request, and read the response or even just its
status code and timing, can use the monitor as a proxy into that network.

Why validation happens after DNS resolution
-------------------------------------------
Checking the text of a hostname is not enough. An attacker controls their own
DNS, so `evil.example.com` can resolve to `127.0.0.1`. The name says nothing;
only the resolved address does. Every address a hostname resolves to is
therefore checked, not just the first, because a name can return several and a
client may connect to any of them.

What this module cannot fully prevent
-------------------------------------
Validation resolves the name, and then the HTTP client resolves it again when
it connects. Between those two moments a DNS record can change, which is
called DNS rebinding. Closing that window completely requires connecting to
the specific address that was validated rather than to the name, which means
a custom transport. Until then, re-validating immediately before each request
narrows the window, and the limitation is recorded rather than left implied.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import settings

ALLOWED_SCHEMES = frozenset({"http", "https"})

MAX_URL_LENGTH = 2048

# Hostnames that resolve to a metadata service or an internal resolver on at
# least one cloud provider. The address checks below catch these too, because
# metadata services live on link-local or shared address space, but matching
# the names as well means a misconfigured resolver cannot open the hole.
BLOCKED_HOSTNAMES = frozenset(
    {
        # Blocked by name as well as by address. Normally localhost resolves
        # to 127.0.0.1 and the address check catches it, but the name must not
        # depend on the resolver behaving: a host file entry or a split-horizon
        # resolver could map it elsewhere.
        "localhost",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)

BLOCKED_HOSTNAME_SUFFIXES = (
    ".internal",
    ".local",
    ".localdomain",
    ".localhost",
)


class DestinationNotAllowed(ValueError):
    """A URL may not be monitored.

    Carries a short machine-readable code alongside the message so that the
    API can report a stable reason and the UI can treat categories
    differently.
    """

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ValidatedDestination:
    """A URL that passed validation, with what it resolved to."""

    url: str
    scheme: str
    host: str
    port: int | None
    addresses: tuple[str, ...]


def _reject(message: str, code: str) -> None:
    raise DestinationNotAllowed(message, code)


def _normalize_hostname(host: str) -> str:
    """Lowercase a hostname and convert any unicode form to ASCII.

    A unicode hostname has an ASCII equivalent, and two spellings of the same
    name must not be able to produce different validation outcomes. Converting
    here means the name that is checked is the name that will be resolved.
    """
    host = host.strip().rstrip(".").lower()
    if not host:
        _reject("The URL has no hostname.", "missing_host")

    try:
        # IDNA encoding rejects malformed names as a side effect, which is
        # wanted: a name that cannot be encoded cannot be resolved either.
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        _reject("The hostname is not a valid domain name.", "invalid_host")
        raise  # unreachable; satisfies the type checker


def _address_is_permitted(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Decide whether an IP address may be contacted.

    An IPv4-mapped IPv6 address is unwrapped first. Without that,
    `::ffff:127.0.0.1` would be judged as an IPv6 address and could pass while
    naming the loopback interface.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    # is_global excludes private, loopback, link-local, multicast, reserved,
    # unspecified and shared address space in one check. The explicit tests
    # that follow are redundant by design: this is the decision that keeps an
    # internal network unreachable, so it does not rest on one property whose
    # definition may shift between Python versions.
    if not ip.is_global:
        return False

    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve(host: str, port: int) -> tuple[str, ...]:
    """Resolve a hostname to every address it currently maps to.

    All addresses are returned, not just the first. A name can resolve to
    several, the HTTP client may connect to any of them, and an attacker can
    deliberately return one permitted and one forbidden address.
    """
    try:
        infos = socket.getaddrinfo(
            host, port, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise DestinationNotAllowed(
            f"The hostname could not be resolved: {exc.strerror or exc}",
            "unresolvable_host",
        ) from exc

    addresses = {info[4][0] for info in infos}
    if not addresses:
        _reject("The hostname resolved to no addresses.", "unresolvable_host")

    return tuple(sorted(addresses))


def validate_destination(
    url: str, *, allow_private: bool | None = None
) -> ValidatedDestination:
    """Check that APIWatch may send a request to this URL.

    Raises DestinationNotAllowed with a reason code when it may not.

    Args:
        url: The URL to validate.
        allow_private: Override the configured policy. Intended for local
            development, where monitoring a service on localhost is the point.
            It defaults to the setting, which defaults to refusing.
    """
    if allow_private is None:
        allow_private = settings.allow_private_destinations

    if not url or not url.strip():
        _reject("A URL is required.", "missing_url")

    url = url.strip()

    if len(url) > MAX_URL_LENGTH:
        _reject(
            f"The URL is longer than {MAX_URL_LENGTH} characters.", "url_too_long"
        )

    try:
        parts = urlsplit(url)
    except ValueError:
        _reject("The URL could not be parsed.", "unparsable_url")
        raise

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        _reject(
            "Only http and https URLs can be monitored."
            + (f" Received {scheme!r}." if scheme else ""),
            "scheme_not_allowed",
        )

    # Credentials in a URL are refused rather than accepted and hidden. They
    # would be sent on every check, appear in the monitored service's own
    # access logs, and invite confusion over which part of the authority is
    # the real host. Authentication belongs in a header.
    if parts.username or parts.password:
        _reject(
            "Credentials in the URL are not supported. Use a request header "
            "instead.",
            "credentials_in_url",
        )

    try:
        raw_host = parts.hostname
    except ValueError:
        _reject("The URL's host could not be read.", "invalid_host")
        raise

    if not raw_host:
        _reject("The URL has no hostname.", "missing_host")

    host = _normalize_hostname(raw_host)

    try:
        port = parts.port
    except ValueError:
        _reject("The URL's port is not a valid number.", "invalid_port")
        raise

    effective_port = port or (443 if scheme == "https" else 80)

    if not allow_private:
        if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_HOSTNAME_SUFFIXES):
            _reject(
                "That hostname refers to an internal or metadata service.",
                "blocked_hostname",
            )

    # A URL may name an address directly, in which case there is nothing to
    # resolve and the address is checked as written. Obfuscated forms such as
    # http://2130706433/ are not valid addresses here, so they fall through to
    # DNS resolution, which returns the real address and is checked the same
    # way.
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None

    if literal is not None:
        if not allow_private and not _address_is_permitted(literal):
            _reject(
                f"The address {literal} is not a public internet address.",
                "blocked_address",
            )
        return ValidatedDestination(
            url=url,
            scheme=scheme,
            host=host,
            port=port,
            addresses=(str(literal),),
        )

    addresses = _resolve(host, effective_port)

    if not allow_private:
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if not _address_is_permitted(ip):
                _reject(
                    f"{host} resolves to {address}, which is not a public "
                    "internet address.",
                    "blocked_address",
                )

    return ValidatedDestination(
        url=url, scheme=scheme, host=host, port=port, addresses=addresses
    )
