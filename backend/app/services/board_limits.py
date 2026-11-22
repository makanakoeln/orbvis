"""Limits a board keeps to be stored.

Checked whenever a board is written, so a board stored before a limit existed
still loads; a change that would break a limit is refused with 400.
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel
from pydantic_core import PydanticSerializationError, to_json

from app.schemas._validators import AutoLoadKind, validate_auto_load_url
from app.schemas.board import BoardConfig, FlowView, RadarView, WorldmapView
from app.schemas.presentation import DataElement, ImageElement, PresentationView

MAX_BOARD_BYTES = 4 * 1024 * 1024
MAX_OBJECTS = 5000
MAX_FLOW_POSITIONS = 10_000
MAX_BUNDLE_HOSTS = 1000
MAX_BUNDLE_HOSTS_TOTAL = 10_000
# The filter goes with every poll of the board to every site; real ones are a
# few lines.
MAX_FILTER_BYTES = 64 * 1024

# Not the Checkmk host name rule: OrbVis also reads Icinga2, whose names allow
# more. No control character, so a name can never end a Livestatus header line.
_HOST_NAME_RE = re.compile(r"[^\x00-\x1f\x7f]{1,255}")


logger = logging.getLogger(__name__)


class BoardLimitError(Exception):
    """A board change that would break a limit."""


def json_size(model: BaseModel) -> int:
    """Bytes of *model* as compact JSON; refuses text that is not valid UTF-8."""
    try:
        return len(to_json(model))
    except PydanticSerializationError:
        raise BoardLimitError("Board text must be valid UTF-8") from None


def measure(cfg: BoardConfig, size: int) -> dict[str, int]:
    """The figures of *cfg* the limits hold, each beside its limit."""
    view = cfg.view
    filters = [obj.object_filter for obj in cfg.objects]
    if isinstance(view, RadarView):
        filters.append(view.object_filter)
    bundles = [obj.bundle_hosts for obj in cfg.objects if obj.bundle_hosts]
    return {
        "size": size,
        "objects": len(cfg.objects),
        "elements": len(view.elements) if isinstance(view, PresentationView) else 0,
        "positions": len(view.positions) if isinstance(view, FlowView) else 0,
        "filter": max((len(f.encode("utf-8", "surrogatepass")) for f in filters if f), default=0),
        "bundle": max((len(b) for b in bundles), default=0),
        "bundle_total": sum(len(b) for b in bundles),
        "bad_host_names": sum(1 for b in bundles for h in b if not _HOST_NAME_RE.fullmatch(h)),
    }


def _limits() -> dict[str, tuple[int, str]]:
    return {
        "size": (MAX_BOARD_BYTES, "A board may take at most {} bytes"),
        "objects": (MAX_OBJECTS, "A board may hold at most {} objects"),
        "elements": (MAX_OBJECTS, "A presentation may hold at most {} elements"),
        "positions": (MAX_FLOW_POSITIONS, "A flow board may pin at most {} positions"),
        "filter": (MAX_FILTER_BYTES, "An object filter may take at most {} bytes"),
        "bundle": (MAX_BUNDLE_HOSTS, "A bundle may hold at most {} hosts"),
        "bundle_total": (
            MAX_BUNDLE_HOSTS_TOTAL,
            "The bundles of a board may hold at most {} hosts",
        ),
        "bad_host_names": (0, "A bundle host must be a host name"),
    }


def check_board(figures: dict[str, int], previous: dict[str, int] | None = None) -> None:
    """Refuse a board whose figures break a limit.

    With the *previous* figures of the stored board, only a change that makes
    a broken limit worse is refused: a board stored before a limit existed can
    still be edited, reordered and brought back within it.
    """
    for key, (limit, message) in _limits().items():
        value = figures[key]
        if value > limit and (previous is None or value > previous.get(key, 0)):
            raise BoardLimitError(message.format(limit))


def mend_lone_surrogates(text: str) -> str:
    """*text* with every lone surrogate replaced by U+FFFD.

    ``json.loads`` turns an escaped ``\\ud800`` into one; a stored board holding
    it must stay loadable and fixable, while a new one is refused.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


# Where a field sits on the board: the id of its object or element, or the view.
_Field = tuple[AutoLoadKind, str, BaseModel, str]


def _auto_load_fields(cfg: BoardConfig) -> list[_Field]:
    """Each field of *cfg* holding a URL the board loads by itself."""
    view = cfg.view
    fields: list[_Field] = [
        ("graph", obj.id, obj, "graph_url") for obj in cfg.objects if obj.graph_url
    ]
    if isinstance(view, WorldmapView) and view.tile_url:
        fields.append(("tile", "", view, "tile_url"))
    if isinstance(view, PresentationView):
        if view.background_image:
            fields.append(("image", "", view, "background_image"))
        for el in view.elements:
            if isinstance(el, ImageElement) and el.src:
                fields.append(("image", el.id, el, "src"))
            if isinstance(el, DataElement) and el.display.image:
                fields.append(("image", el.id, el.display, "image"))
    return fields


def _new_auto_load_urls(cfg: BoardConfig, stored: BoardConfig | None) -> list[_Field]:
    # A URL the stored board already loads stays where it is: a board saved
    # before the rule keeps working, and only what a change brings in is checked.
    known = (
        {(k, o, f, getattr(m, f)) for k, o, m, f in _auto_load_fields(stored)} if stored else set()
    )
    return [
        (kind, owner, model, field)
        for kind, owner, model, field in _auto_load_fields(cfg)
        if (kind, owner, field, getattr(model, field)) not in known
    ]


def check_auto_load_urls(cfg: BoardConfig, stored: BoardConfig | None) -> None:
    for kind, _, model, field in _new_auto_load_urls(cfg, stored):
        url = getattr(model, field)
        try:
            validate_auto_load_url(kind, url)
        except ValueError as exc:
            raise BoardLimitError(str(exc)) from None


def drop_refused_auto_load_urls(cfg: BoardConfig, stored: BoardConfig | None) -> None:
    """Drop the URLs an import brings in that a save would refuse, and log them."""
    for kind, _, model, field in _new_auto_load_urls(cfg, stored):
        url = getattr(model, field)
        try:
            validate_auto_load_url(kind, url)
        except ValueError as exc:
            logger.warning("Board %r: dropped %s %r on import: %s", cfg.name, field, url, exc)
            setattr(model, field, None)
