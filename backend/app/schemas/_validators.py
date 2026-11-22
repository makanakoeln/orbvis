"""Shared validators for user-supplied URL fields on boards/presentations."""

from __future__ import annotations

import functools
import posixpath
import re
import socket
from collections.abc import Callable, Iterator
from ipaddress import ip_address
from typing import Annotated, Literal
from urllib.parse import unquote, urlsplit

from pydantic import AfterValidator

from app.core.request_hosts import request_hosts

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


# URLs a board loads by itself, with the viewer's session, as soon as it is
# shown: map tiles, embedded graphs and slide images. One on another host loads
# what it likes; one on this site must not name a page that acts on a GET.
# Keep in sync with frontend/src/utils/autoLoadUrl.ts.
AutoLoadKind = Literal["tile", "graph", "image"]

_TILE_PLACEHOLDER = re.compile(r"\{(?:s|z|x|y|-y|r)\}")
_IMAGE_FILE = re.compile(r"[^/]+\.(?:png|gif|jpe?g|svg|webp|bmp|ico)", re.IGNORECASE)
# A path segment the web server runs as a program, whatever path follows it.
_PROGRAM_SEGMENT = re.compile(r"[^/]*\.(?:py|php|cgi|pl|fcgi)", re.IGNORECASE)
# Read-only pages of the site a graph object may embed, as the path segments
# they end in; the segments before them must not run a program.
_EMBEDDABLE_SITE_PAGES: tuple[tuple[str, ...], ...] = (
    ("check_mk", "graph_image.py"),
    ("check_mk", "view.py"),
    ("check_mk", "dashboard.py"),
    ("pnp4nagios", "index.php", "image"),
    ("pnp4nagios", "index.php", "popup"),
    ("pnp4nagios", "image"),
    ("pnp4nagios", "popup"),
)
# Grafana renders a panel or dashboard below these, served by Grafana itself.
_GRAFANA_PAGES = frozenset({"render", "d-solo", "d"})


def _whatwg_ipv4(host: str) -> str | None:
    """*host* as the dotted IPv4 address a browser reads it as, or None.

    A browser takes a host whose last label is a number as an IPv4 address,
    each part decimal, hex (0x) or octal (leading 0): ``3232235786`` and
    ``0xc0.0250.1.10`` both are 192.168.1.10.
    """
    labels = host.split(".")
    if labels[-1] == "" and len(labels) > 1:
        labels.pop()
    if not re.fullmatch(r"(?:0x[0-9a-f]*|[0-9]+)", labels[-1]):
        return None
    parts: list[int] = []
    for label in labels:
        if re.fullmatch(r"0x[0-9a-f]*", label):
            parts.append(int(label[2:] or "0", 16))
        elif re.fullmatch(r"0[0-7]+", label):
            parts.append(int(label, 8))
        elif re.fullmatch(r"[0-9]+", label):
            parts.append(int(label))
        else:
            raise ValueError("The host of a URL the board loads by itself is not a valid address")
    if len(parts) > 4 or any(p > 255 for p in parts[:-1]) or parts[-1] >= 256 ** (5 - len(parts)):
        raise ValueError("The host of a URL the board loads by itself is not a valid address")
    value = sum(p << (8 * (3 - i)) for i, p in enumerate(parts[:-1])) + parts[-1]
    return str(ip_address(value))


def _browser_host(hostname: str) -> str:
    """*hostname* spelled as the browser will request it."""
    if "%" in hostname:
        raise ValueError("The host of a URL the board loads by itself must not be percent-encoded")
    if ":" in hostname:  # IPv6, unbracketed by urlsplit
        return normalize_host(hostname)
    try:
        ascii_host = hostname.encode("idna").decode("ascii") if hostname else ""
    except UnicodeError:
        raise ValueError("The host of a URL the board loads by itself is not valid") from None
    return _whatwg_ipv4(ascii_host.lower()) or normalize_host(ascii_host)


def _site_path(url: str) -> str | None:
    """The decoded path of *url* if it points at this site, else None.

    An http(s) URL without a host (``http:/x``) is one of this site: the
    browser resolves it against the page.
    """
    parts = urlsplit(url)
    if parts.netloc and not _is_this_site(_browser_host(parts.hostname or "")):
        return None
    return posixpath.normpath(unquote(parts.path) or "/")


def _is_this_site(host: str) -> bool:
    return is_own_host(host) or host in {normalize_host(h) for h in request_hosts.get()}


def _tile_requests(url: str) -> Iterator[str]:
    """Each URL Leaflet may request for the tile URL template *url*."""
    for sub in "abc":
        for retina in ("", "@2x"):
            filled = url.replace("{s}", sub).replace("{r}", retina)
            yield _TILE_PLACEHOLDER.sub("0", filled)


def _runs_no_program(segments: list[str]) -> bool:
    return not any(_PROGRAM_SEGMENT.fullmatch(s) for s in segments)


def _is_embeddable_page(path: str) -> bool:
    segments = [s for s in path.split("/") if s]
    for page in _EMBEDDABLE_SITE_PAGES:
        if tuple(segments[-len(page) :]) == page:
            return _runs_no_program(segments[: -len(page)])
    if "grafana" not in segments:
        return False
    after = segments[segments.index("grafana") + 1 :]
    return bool(after) and after[0] in _GRAFANA_PAGES and _runs_no_program(segments)


def _is_image_path(path: str) -> bool:
    *dirs, last = path.split("/")
    return bool(_IMAGE_FILE.fullmatch(last)) and not any(
        _PROGRAM_SEGMENT.fullmatch(d) for d in dirs
    )


def validate_auto_load_url(kind: AutoLoadKind, value: str | None) -> str | None:
    """Refuse an auto-loaded URL that would make every viewer request a page of
    this site, or the background of a board, which belongs to that board alone."""
    url = validate_user_url(value)
    if not url:
        return url
    if kind == "image" and not set(url) & {"/", ":", "\\", "?", "#"}:
        return validate_asset_ref(url)
    plain = url.replace("\\", "/")
    scheme = urlsplit(plain).scheme.lower()
    if scheme and scheme not in ("http", "https"):
        raise ValueError("A URL the board loads by itself must be an http or https URL")
    if not scheme and not plain.startswith("/"):
        # The browser would resolve it against whatever page shows the board.
        raise ValueError("A URL the board loads by itself must be absolute or start with /")
    if kind == "tile":
        if set(_TILE_PLACEHOLDER.sub("", plain)) & {"{", "}"}:
            raise ValueError(
                "A tile server URL may only hold the placeholders {s}, {z}, {x}, {y}, {-y} and {r}"
            )
        if "{" in urlsplit(plain).netloc.replace("{s}", ""):
            raise ValueError("The host of a tile server URL may only hold the placeholder {s}")
    for request in _tile_requests(plain) if kind == "tile" else (plain,):
        _check_site_target(kind, request)
    return url


def _check_site_target(kind: AutoLoadKind, url: str) -> None:
    path = _site_path(url)
    if path is None:
        return
    if "/boards/backgrounds/" in f"{path}/":
        raise ValueError("A URL the board loads by itself must not name the background of a board")
    if kind == "graph":
        allowed = _is_embeddable_page(path) or _is_image_path(path)
    else:
        # A tile of this site is an image file too: any other path may be a
        # page or an API route.
        allowed = _is_image_path(path)
    if not allowed:
        raise ValueError(
            {
                "tile": "A tile server URL of this site must name image files",
                "graph": "A graph of this site must be an image or a graph, view or dashboard page",
                "image": "An image of this site must be an image file",
            }[kind]
        )
