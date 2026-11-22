"""Image content validation — magic-byte checks and SVG XML sandboxing.

These helpers reject uploads that lie about their Content-Type, and — for SVGs —
block the usual XXE / billion-laughs footguns by parsing with defusedxml.
"""

from __future__ import annotations

import re

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

# Icons are rendered as-is in the board. GIF is intentionally excluded — we
# don't want animated icons flickering in map overviews.
ICON_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/svg+xml", "image/webp"})
ICON_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".svg", ".webp"})

# Background images of static boards may include GIF — a common legacy
# asset format for imported maps.
BACKGROUND_MIME_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/svg+xml", "image/webp"}
)
BACKGROUND_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"})

# Raster magic bytes
_PNG_MAGIC = b"\x89PNG"
_JPEG_MAGIC = b"\xff\xd8\xff"
_GIF_MAGIC = (b"GIF87a", b"GIF89a")
_WEBP_RIFF = b"RIFF"
_WEBP_MARK = b"WEBP"


# Real-world SVGs (Illustrator/Inkscape exports) often carry an XML
# declaration, a DOCTYPE, and licence comments before the root element, so the
# sniff window has to be generous — a 512-byte window missed those exports.
_SVG_SNIFF_BYTES = 65536


def _looks_like_svg_header(content: bytes) -> bool:
    """Quick byte-level sniff — presence of '<svg' in the leading bytes."""
    return b"<svg" in content[:_SVG_SNIFF_BYTES].lower()


# SVG elements / attributes that can execute scripts. Rejected even though
# defusedxml accepts them — once an SVG sits under /images and is opened with
# image/svg+xml, scripts run with the application's origin (XSS). ``use`` is
# *not* blanket-rejected (internal `#fragment` references are both safe and
# common); instead its href is constrained below.
# SMIL animation elements are included: <set>/<animate*> can rewrite an href to
# a ``javascript:`` URI at runtime, and <handler> binds script.
# iframe/object/embed carry their own subresource (srcdoc/data/src) and can run
# script; the walk matches on the namespace-stripped local name, so listing them
# also catches a foreign-namespace smuggle (``<x:iframe>``).
# Lowercase and matched against the lowercased tag: an SVG parsed in an HTML
# context has its tag names case-folded, so a case variant must not slip through.
_SVG_FORBIDDEN_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "set",
        "animate",
        "animatetransform",
        "animatemotion",
        "handler",
    }
)
_SVG_FORBIDDEN_ATTR_PREFIXES = ("on",)

# Schemes that can execute or read local resources — never allowed in any href.
_DANGEROUS_URI_SCHEMES = ("javascript:", "vbscript:", "file:")
# Browsers drop ASCII whitespace and control chars from a URL before resolving
# its scheme, so ``java&#9;script:`` runs as ``javascript:``. The XML parser
# keeps the character reference as a literal control char and ``strip()`` only
# touches the ends, so every C0 control / space goes before the comparison.
_URL_IGNORED_CHARS = re.compile(r"[\x00-\x20]")
# data: URIs are allowed only for embedded raster images. text/html and
# image/svg+xml data URIs can carry script, so they stay rejected.
_SAFE_DATA_URI_PREFIXES = (
    "data:image/png",
    "data:image/jpeg",
    "data:image/jpg",
    "data:image/gif",
    "data:image/webp",
)

# Elements whose href pulls an external subresource: <use> clones a referenced
# fragment, <image>/<feImage> fetch an image. A remote target turns an icon into
# a tracker / client-side SSRF and, for <use>, can pull in and run external SVG.
_SVG_LOCAL_HREF_ONLY_TAGS = frozenset({"use", "image", "feimage"})

# CSS (a <style> block, a style attribute, a paint attribute like fill) can load
# a resource via @import, url(...) or an image function; an icon loads nothing
# external. Read as the browser does, escapes and comments resolved, only local
# url(#gradient) and embedded raster paints pass.
# One left-to-right pass like the CSS tokenizer: in ``\\\\e`` the backslashes
# pair up, so a hex-first pass would misread the last ``\e`` as an escape.
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(.))", re.DOTALL)
# A function is its name right before the parenthesis, so free text like
# "image (2)" in an attribute is none.
_CSS_LOADER = re.compile(r"@import|\b(?:image-set|image|cross-fade|element|src)\(", re.IGNORECASE)
# Each part stops at its delimiter, so the search stays linear in the text.
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^()"'\s]*))\s*\)""", re.IGNORECASE)
# Without a backslash, a parenthesis or an at-sign a value can neither load nor
# hide anything, which spares path data and numbers the character walk.
_CSS_ACTIVE_CHARS = frozenset("\\(@")
# What the walk below stops at; the text between is copied as it is.
_CSS_SPECIAL = re.compile(r"[\\\"'\n]|/\*")
_CSS_NEWLINES = re.compile(r"\r\n?|\f")
# Attributes that are never read as CSS: names, identifiers and metadata. An
# href has its own check, and an attribute in a namespace is no presentation
# attribute (Inkscape and Sodipodi keep free-text labels there).
_NON_CSS_ATTRS = frozenset({"id", "href", "lang", "class"})
_NON_CSS_ATTR_PREFIXES = ("aria-", "data-")

# The parser hands no processing instructions on, so the element check never sees a
# ``<?xml-stylesheet ...?>`` — yet the stored bytes keep it, and a browser opening
# the .svg directly applies the referenced XSLT, which can emit script in our
# origin. Only the XML declaration itself (target ``xml``) is allowed.
_XML_PI_TARGET = re.compile(rb"<\?\s*([^\s?>]+)")


def _href_is_safe(value: str, *, local_only: bool) -> bool:
    """Whether an href / xlink:href value is safe for a sandboxed SVG icon."""
    v = value.strip()
    low = _URL_IGNORED_CHARS.sub("", v).lower()
    if low.startswith(_DANGEROUS_URI_SCHEMES):
        return False
    if low.startswith("data:"):
        # Only embedded rasters; svg+xml/text data URIs could carry script.
        return low.startswith(_SAFE_DATA_URI_PREFIXES)
    if local_only:
        return v.startswith("#")
    return True


def _decode_css_escape(m: re.Match[str]) -> str:
    if m.group(1) is None:
        return m.group(2)
    cp = int(m.group(1), 16)
    return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"


def _css_plain(css: str) -> str:
    """The CSS with escapes decoded and comments dropped, in one pass from the left
    as a browser reads it: an escape never opens a comment, a string never holds one.

    Line breaks are normalised first, as the browser does before it tokenises:
    a CR it reads as a newline ends a string, so the walk must see it as one.
    """
    css = _CSS_NEWLINES.sub("\n", css).replace("\x00", "\ufffd")
    out: list[str] = []
    quote: str | None = None
    i = 0
    while m := _CSS_SPECIAL.search(css, i):
        start, token = m.start(), m.group()
        out.append(css[i:start])
        i = m.end()
        if token == "\\":
            if escape := _CSS_ESCAPE.match(css, start):
                out.append(_decode_css_escape(escape))
                i = escape.end()
            else:
                out.append(token)
        elif quote:
            if token in (quote, "\n"):
                quote = None
            out.append(token)
        elif token in "\"'":
            quote = token
            out.append(token)
        elif token == "/*":
            end = css.find("*/", i)
            i = len(css) if end < 0 else end + 2
            out.append(" ")
        else:
            out.append(token)
    out.append(css[i:])
    return "".join(out)


def _css_is_local(css: str) -> bool:
    if _CSS_ACTIVE_CHARS.isdisjoint(css):
        return True
    plain = _css_plain(css)
    if _CSS_LOADER.search(plain):
        return False
    urls = [next(part for part in m.groups() if part is not None) for m in _CSS_URL.finditer(plain)]
    if len(urls) != plain.lower().count("url("):
        return False
    return all(_href_is_safe(url, local_only=True) for url in urls)


def _has_unsafe_processing_instruction(content: bytes) -> bool:
    """True if *content* carries any XML PI other than the ``<?xml?>`` declaration."""
    return any(m.group(1).lower() != b"xml" for m in _XML_PI_TARGET.finditer(content))


# Far above real floor plans (10 MiB at some 200 bytes per path is about 50,000
# elements).
_SVG_ELEMENTS_MAX = 500_000


class _UnsafeSvgError(Exception):
    pass


class _SvgCheck:
    """Parser target that checks each element as the parser reaches it, so no
    tree is built; refuses with :class:`_UnsafeSvgError`."""

    def __init__(self) -> None:
        self._elements = 0
        self._in_style = False
        self._style_text: list[str] = []

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self._elements += 1
        local_tag = tag.rsplit("}", 1)[-1].lower()
        if self._elements == 1 and tag.rsplit("}", 1)[-1] != "svg":
            raise _UnsafeSvgError
        if self._elements > _SVG_ELEMENTS_MAX or local_tag in _SVG_FORBIDDEN_TAGS:
            raise _UnsafeSvgError
        local_only = local_tag in _SVG_LOCAL_HREF_ONLY_TAGS
        for attr_name, attr_val in attrib.items():
            local_attr = attr_name.rsplit("}", 1)[-1].lower()
            css_attr = not (
                attr_name.startswith("{")
                or local_attr in _NON_CSS_ATTRS
                or local_attr.startswith(_NON_CSS_ATTR_PREFIXES)
            )
            # Not only ``style``: presentation attributes (fill, filter, mask,
            # clip-path, marker-*) take a url() paint reference as well.
            if (
                local_attr.startswith(_SVG_FORBIDDEN_ATTR_PREFIXES)
                or (css_attr and not _css_is_local(attr_val))
                or (local_attr == "href" and not _href_is_safe(attr_val, local_only=local_only))
            ):
                raise _UnsafeSvgError
        if local_tag == "style":
            # A style in a style has no meaning in SVG; refused, so each
            # style's text is checked once.
            if self._in_style:
                raise _UnsafeSvgError
            self._in_style = True

    def data(self, text: str) -> None:
        # All text inside <style>, a child's included: the browser applies it all.
        if self._in_style:
            self._style_text.append(text)

    def end(self, tag: str) -> None:
        if tag.rsplit("}", 1)[-1].lower() != "style":
            return
        css = "".join(self._style_text)
        self._style_text.clear()
        self._in_style = False
        if not _css_is_local(css):
            raise _UnsafeSvgError

    def close(self) -> bool:
        return self._elements > 0


def is_safe_svg(content: bytes) -> bool:
    """Parse *content* as SVG with defusedxml; reject script vectors.

    Must be called only after a byte-level ``<svg`` sniff — defusedxml parses any
    well-formed XML, but only a real ``<svg>`` root element is acceptable here.

    A DOCTYPE is permitted (the standard SVG DTD reference is ubiquitous in
    exported assets) but ``forbid_entities``/``forbid_external`` stay on, so
    billion-laughs entity expansion and XXE external entities are still blocked.
    Each element is checked as it is parsed (see :class:`_SvgCheck`), without
    building a tree, to reject script-capable elements, on-event attributes,
    remote ``<use>``/``<image>`` targets, CSS loading anything but a local
    fragment or embedded raster, script-bearing URIs, and any processing
    instruction but ``<?xml?>``.
    """
    # The PI scan works on raw bytes, so only ASCII-compatible encodings are
    # accepted; a UTF-16 body would hide ``<?xml-stylesheet?>`` from it.
    if b"\x00" in content or _has_unsafe_processing_instruction(content):
        return False
    parser = DefusedET.DefusedXMLParser(
        target=_SvgCheck(), forbid_dtd=False, forbid_entities=True, forbid_external=True
    )
    try:
        parser.feed(content)
        return bool(parser.close())
    except (DefusedXmlException, DefusedET.ParseError, _UnsafeSvgError):
        return False


def is_valid_image(content: bytes, *, allow_svg: bool = True, allow_gif: bool = True) -> bool:
    """True if *content* starts with a recognised raster header or is a safe SVG.

    ``allow_gif=False`` for icon uploads — ICON_MIME_TYPES excludes GIF (no
    animated icons), and without the flag a GIF body with a faked PNG
    Content-Type would slip through the magic-byte check.
    """
    if not content:
        return False
    head = content[:16]
    if head[:4] == _PNG_MAGIC:
        return True
    if head[:3] == _JPEG_MAGIC:
        return True
    if allow_gif and head[:6] in _GIF_MAGIC:
        return True
    if head[:4] == _WEBP_RIFF and content[8:12] == _WEBP_MARK:
        return True
    if allow_svg and _looks_like_svg_header(content):
        return is_safe_svg(content)
    return False
