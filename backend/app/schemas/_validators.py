"""Shared validators for user-supplied URL fields on boards/presentations."""

from __future__ import annotations

import functools
import re
import socket
from collections.abc import Callable
from ipaddress import ip_address
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator

# Allowlist instead of a scheme blocklist: browsers strip ASCII control
# characters when parsing URLs, so "java\tscript:alert(1)" bypasses any
# startswith("javascript:") check yet still executes on click. Rejecting
# control characters outright and allowlisting schemes closes that class.
# Beyond the web schemes, monitoring boards traditionally link remote-access
# handlers on host objects (NagVis heritage) — those are user-mediated OS
# handlers, not script-capable, so they stay allowed.
# Keep in sync with SAFE_URL_SCHEMES in frontend/src/utils/sanitize.ts.
_ALLOWED_URL_SCHEMES = frozenset(
    {"http", "https", "mailto", "tel", "ssh", "telnet", "rdp", "vnc", "ftp"}
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_URL_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):")

# These four are handed to a local OS handler that splits the URL into command
# arguments, so the authority needs more than a scheme check: a user or host
# starting with "-" arrives as an option (``ssh://-oProxyCommand=…@host`` runs a
# command), and whitespace or a percent escape hides one argument inside another.
# Keep in sync with OS_HANDLER_URL in frontend/src/utils/sanitize.ts.
_OS_HANDLER_SCHEMES = frozenset({"ssh", "telnet", "rdp", "vnc"})
_OS_HANDLER_URL = re.compile(
    r"(?://)?(?:[A-Za-z0-9_.~][A-Za-z0-9_.~-]*@)?"
    r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?"
    r"(?:[/?#][^\s%\\]*)?"
)


# A click-through link may open a new tab or stay in the same frame. _top,
# _parent or a named frame would let an object link replace the whole Checkmk
# UI with an external page (phishing).
_ALLOWED_URL_TARGETS = frozenset({"_blank", "_self"})


def coerce_url_target(value: object) -> object:
    """Fold any link target other than ``_blank``/``_self`` to ``_blank``.

    Coerces rather than rejects so boards stored with ``_top`` keep loading.
    """
    if value is None or value == "":
        return value
    if isinstance(value, str) and value in _ALLOWED_URL_TARGETS:
        return value
    return "_blank"


def validate_user_url(value: str | None) -> str | None:
    """Allow scheme-less (relative) URLs plus the allowlisted schemes."""
    if not value:
        return value
    if len(value) > 4096:
        raise ValueError("URL too long")
    s = value.strip()
    if _CONTROL_CHARS.search(s):
        raise ValueError("URL must not contain control characters")
    # Protocol-relative URLs (``//host/...``) inherit the page scheme and point
    # off-site. A browser reads a backslash in a web URL as a slash.
    if s.replace("\\", "/").startswith("//"):
        raise ValueError("Protocol-relative URLs are not allowed")
    m = _URL_SCHEME.match(s)
    if m:
        scheme = m.group(1).lower()
        if scheme not in _ALLOWED_URL_SCHEMES:
            raise ValueError(f"URL scheme {m.group(1)!r} is not allowed")
        if scheme in _OS_HANDLER_SCHEMES and not _OS_HANDLER_URL.fullmatch(s[m.end() :]):
            raise ValueError("Remote access URL must start with [user@]host[:port]")
    return s


def _lenient(validate: Callable[[str | None], str | None]) -> Callable[[object], object]:
    """Read-side companion of a strict validator: drop a now-invalid stored value.

    Same contract as ``_coerce_color``: stored JSON may pre-date the rule;
    dropping the offending value keeps the board loadable while API saves stay
    strict.
    """

    def coerce(value: object) -> object:
        if value is None or value == "":
            return value
        if not isinstance(value, str):
            return None
        try:
            return validate(value)
        except ValueError:
            return None

    return coerce


coerce_user_url = _lenient(validate_user_url)


# Icon and background references are uploaded filenames the frontend expands
# into an images/ or boards/backgrounds/ asset URL. A separator, ``..`` or a
# scheme would let the reference climb out of the asset directory and turn a
# viewer's page load into a same-origin GET (e.g. ``../../check_mk/logout.py``).
_ASSET_REF_UNSAFE = re.compile(r"[/\\:\x00-\x1f\x7f]|\.\.")


def validate_asset_ref(value: str | None) -> str | None:
    """Accept a bare asset filename; reject anything that could leave its directory."""
    if not value:
        return value
    if len(value) > 255 or _ASSET_REF_UNSAFE.search(value):
        raise ValueError("Image reference must be a plain filename")
    return value


coerce_asset_ref = _lenient(validate_asset_ref)

AssetRef = Annotated[str | None, AfterValidator(validate_asset_ref)]


def normalize_host(hostname: str) -> str:
    """One spelling of a host: lowercase, no trailing dot, IP literals canonical."""
    host = hostname.strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ip_address(host)
    except ValueError:
        return host
    mapped = getattr(address, "ipv4_mapped", None)
    return str(mapped or address)


def is_loopback_host(host: str) -> bool:
    """Whether a host spelled as :func:`normalize_host` gives it names this machine."""
    try:
        return host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        return False


@functools.cache
def _own_host_names() -> frozenset[str]:
    names = {socket.gethostname(), socket.getfqdn()}
    return frozenset(normalize_host(n) for n in names if n)


def is_own_host(host: str) -> bool:
    """Whether a host spelled as :func:`normalize_host` names this machine."""
    return is_loopback_host(host) or host in _own_host_names()


def credentialed_url_allowed(url: str, peer_host: str | None) -> bool:
    """Whether a connection's REST credentials may be sent to *url*.

    A path on this site always may. An absolute URL must name the connection's
    Livestatus host, or this machine (by a loopback address or its own host
    name) for a connection without one.
    """
    url = url.strip()
    if url.startswith("/") and not url.replace("\\", "/").startswith("//"):
        return True
    host = normalize_host(urlsplit(url).hostname or "")
    if not peer_host:
        return is_own_host(host)
    return host == normalize_host(peer_host)
