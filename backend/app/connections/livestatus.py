"""MK Livestatus connection via asyncio Unix/TCP socket."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import math
import random
import re
import ssl
import threading
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, cast, override
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from cmk.livestatus_client import MultiSiteConnection, Query, SingleSiteConnection

import httpx

from app.connections.base import (
    BI_INT_TO_STATE,
    UNSCOPED,
    ConnectionBase,
    FolderInfo,
    FolderTreeData,
    FolderTreeHostRow,
    GeoHost,
    GraphGroup,
    GroupMemberRow,
    MetricHistoryResult,
    MonitoringScope,
    ServiceMatchRow,
    ServiceRow,
    TopologyRow,
)
from app.core.config import settings
from app.integrations import checkmk as _cmk_integration
from app.integrations import checkmk_sites as _cmk_sites
from app.integrations.checkmk import FolderScope
from app.integrations.cmk_plugins import load_cmk_graphing_data
from app.schemas._validators import credentialed_url_allowed, is_loopback_host, normalize_host
from app.schemas.board import AggregationInfo, AggregationNode
from app.schemas.state import (
    CommentInfo,
    DowntimeInfo,
    ObjectDetails,
    ObjectState,
    ServicesSummary,
)
from app.services.perfometer_service import (
    metric_title,
    metric_titles,
    perf_parts,
    translate_metric_names,
)

logger = logging.getLogger(__name__)


class LivestatusProtocolError(RuntimeError):
    """Raised when the Livestatus wire response is missing or malformed.

    Distinct from connect-level errors (refused / timeout) so callers can
    tell "I couldn't reach the socket" apart from "I reached something but
    it didn't speak Livestatus" — the latter is the classic symptom of a
    plain TCP probe against a TLS-wrapped listener.
    """


# Every Livestatus query in the current asyncio task is scoped to it: with
# ``AuthUser: <username>`` Livestatus only returns objects the user is a contact
# for, and only the user's sites are asked. Every cache of query results is
# keyed by it.
_scope_ctx: ContextVar[MonitoringScope] = ContextVar("_scope_ctx", default=UNSCOPED)


def _site_ca_file() -> str | None:
    if not settings.checkmk_omd_root:
        return None
    return str(Path(settings.checkmk_omd_root) / "var" / "ssl" / "ca-certificates.crt")


# Read again once Activate Changes wrote the site's trusted authorities anew.
@lru_cache(maxsize=1)
def _trusted_cas(ca_file: str, _mtime: int) -> ssl.SSLContext:
    # The site's authorities on top of the system's, hostname matching kept.
    context = ssl.create_default_context()
    context.load_verify_locations(ca_file)
    return context


# The requesting user's SETUP-folder read visibility, used by ``get_folder_tree``
# to mark which (otherwise unscoped) folders the user may see. Distinct from
# ``_scope_ctx``: a see-all guest scopes folders by contact group yet has no
# Livestatus AuthUser. ``None`` means unrestricted (standalone / not set).
_folder_scope_ctx: ContextVar[FolderScope | None] = ContextVar("_folder_scope_ctx", default=None)


def _match_graphs(available: set[str], name_map: dict[str, str] | None = None) -> list[GraphGroup]:
    """Return CMK graph groups whose compound metrics overlap with ``available``.

    ``available`` holds the metric ids present in the series. CMK graph templates
    key on *canonical* metric names, but a service's perfvars often differ from
    those (interface ``in`` / ``out`` vs ``if_in_octets`` / ``if_out_octets``).
    ``name_map`` (raw → canonical, from ``translate_metric_names``) bridges that:
    matching runs on canonical names, but the returned ``metrics`` / ``mirrored``
    stay in the original (raw) names so they line up with the series keys.

    Graphs with conflicting metrics present are excluded. When multiple graphs
    share the same title, only the best-matching one (most metrics) is kept.
    """
    if name_map:
        canon_to_raw: dict[str, str] = {}
        for raw in available:
            canon_to_raw.setdefault(name_map.get(raw, raw), raw)
        canon_available = set(canon_to_raw)
    else:
        canon_to_raw = {}
        canon_available = available

    def to_raw(canon: str) -> str:
        return canon_to_raw.get(canon, canon)

    candidates: list[GraphGroup] = []
    for graph_id, (
        title,
        metrics,
        conflicting,
        mirrored,
    ) in load_cmk_graphing_data().graphs.items():
        if conflicting & canon_available:
            continue
        matching = [m for m in metrics if m in canon_available]
        if matching:
            candidates.append(
                GraphGroup(
                    id=graph_id,
                    title=title,
                    metrics=[to_raw(m) for m in matching],
                    mirrored=[to_raw(m) for m in matching if m in mirrored],
                )
            )

    # Deduplicate by title: keep the group with the most matching metrics
    best: dict[str, GraphGroup] = {}
    for g in candidates:
        existing = best.get(g.title)
        if existing is None or len(g.metrics) > len(existing.metrics):
            best[g.title] = g
    return list(best.values())


def _title_case(label: str) -> str:
    return " ".join(w.capitalize() for w in label.split("_"))


def _cmk_metric_title(label: str) -> str:
    return metric_title(label) or _title_case(label)


def _default_site_id(sid: str | None = None) -> str:
    """Resolve a row's site id, falling back to the configured default site.

    ``sid`` is the per-row site tag from a multisite query (``None`` on
    single-site connections, where :meth:`_query_with_site` yields no tag).
    An empty/``None`` tag falls back to the configured ``checkmk_site``, then
    to ``"local"`` for standalone setups. Centralised here so every state /
    command path resolves the site the same way.
    """
    return sid or settings.checkmk_site or "local"


# A plain decimal degree. ``float()`` alone would also take "nan", "inf",
# exponents and digit-grouping underscores ("48_1" is 481.0).
_DEGREES_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", re.ASCII)


def _to_degrees(value: object, limit: float) -> float | None:
    if value is None or not _DEGREES_RE.fullmatch(text := str(value).strip()):
        return None
    degrees = float(text)
    return degrees if -limit <= degrees <= limit else None


def _to_coords(lat: object, lng: object) -> tuple[float, float] | None:
    """``(lat, lng)`` if both are plain decimal degrees within range, else ``None``."""
    lat_degrees = _to_degrees(lat, 90.0)
    lng_degrees = _to_degrees(lng, 180.0)
    if lat_degrees is None or lng_degrees is None:
        return None
    return lat_degrees, lng_degrees


def _resolve_host_coords(
    labels: dict[str, object], names: list[object], values: list[object]
) -> tuple[float, float] | None:
    """The ``orbvis_lat``/``orbvis_lng`` labels win; if either is missing, not a
    decimal number or out of range, the legacy ``LAT``/``LONG`` custom variables
    are tried."""
    coords = _to_coords(labels.get("orbvis_lat"), labels.get("orbvis_lng"))
    if coords is not None:
        return coords
    cv = {str(n): v for n, v in zip(names, values, strict=False) if isinstance(n, str)}
    return _to_coords(cv.get("LAT"), cv.get("LONG"))


# How long the rows of a site that died are shown, greyed out, instead of none:
# twice the longest state refresh interval the settings allow.
_FOLDER_TREE_REPLAY_FOR = 2 * 300


def _auth_user_header(auth_user: str | None) -> str:
    """``AuthUser:`` header for a contact-scoped query; a name that would end
    the header line early is refused, as the GUI's Livestatus client does."""
    if not auth_user:
        return ""
    if "\n" in auth_user or "\r" in auth_user:
        raise ValueError("AuthUser must not contain a line break")
    return f"AuthUser: {auth_user}\n"


def _ls_escape(value: str) -> str:
    """Strip newline/carriage-return characters to prevent Livestatus query injection.

    LQL filter values are terminated by a newline; embedding one would allow injecting
    additional filter lines or commands into the query.
    """
    return value.replace("\r", "").replace("\n", "")


def _object_filter_lines(object_filter: str | None) -> str:
    """Render a schema-validated object filter as LQL header lines ("" if unset).

    ``normalize_object_filter`` has already restricted it to Filter:/And:/Or:/
    Negate: lines; this only restores NagVis-style literal ``\\n`` separators
    and the trailing newline, like the dyngroup queries do.
    """
    if not object_filter:
        return ""
    lines = object_filter.replace("\\n", "\n")
    return lines if lines.endswith("\n") else lines + "\n"


# ---------------------------------------------------------------------------
# Typed Livestatus row helpers
# ---------------------------------------------------------------------------

# A Livestatus row is a heterogeneous JSON array: each column can hold a scalar,
# a list, or an object. We treat it as list[object] and use the _row_* helpers
# below for typed extraction with sensible defaults.
LivestatusRow = list[object]


def _row_str(row: LivestatusRow, idx: int, default: str = "") -> str:
    if idx >= len(row):
        return default
    v = row[idx]
    return v if isinstance(v, str) else default


def _row_int(row: LivestatusRow, idx: int, default: int = 0) -> int:
    if idx >= len(row):
        return default
    v = row[idx]
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int | float):
        return int(v)
    if isinstance(v, str):
        try:
            return int(v)
        except ValueError:
            return default
    return default


def _row_float(row: LivestatusRow, idx: int, default: float = 0.0) -> float:
    if idx >= len(row):
        return default
    v = row[idx]
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, int | float):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return default
    return default


def _row_bool(row: LivestatusRow, idx: int, *, default: bool = True) -> bool:
    if idx >= len(row):
        return default
    return bool(_row_int(row, idx, default=1 if default else 0))


def _row_float_or_none(row: LivestatusRow, idx: int) -> float | None:
    """Return float for the cell, or None when livestatus reports the missing
    sentinel 0 (used for never-checked services) or the column is absent."""
    if idx >= len(row):
        return None
    v = _row_float(row, idx, default=0.0)
    return v if v > 0 else None


def _row_list(row: LivestatusRow, idx: int) -> list[object]:
    if idx >= len(row):
        return []
    v = row[idx]
    return v if isinstance(v, list) else []


def _row_dict(row: LivestatusRow, idx: int) -> dict[str, object]:
    if idx >= len(row):
        return {}
    v = row[idx]
    return v if isinstance(v, dict) else {}


def _services_summary_from_row(row: LivestatusRow, base: int) -> ServicesSummary:
    """Build ``ServicesSummary`` from 5 consecutive ``num_services_*`` columns
    starting at ``base`` (order: ok, warn, crit, unknown, pending)."""
    return ServicesSummary(
        ok=_row_int(row, base),
        warning=_row_int(row, base + 1),
        critical=_row_int(row, base + 2),
        unknown=_row_int(row, base + 3),
        pending=_row_int(row, base + 4),
    )


def _folder_path_from_filename(filename: str) -> str:
    """WATO ``host.filename`` → normalised folder path (concept v3 §1).

    ``/wato/datacenters/muc/hosts.mk`` → ``datacenters/muc``; the root folder
    (``/wato/hosts.mk``) and non-WATO/empty filenames → ``""``.
    """
    fn = filename.strip().removeprefix("/").removeprefix("wato/")
    fn = fn.removesuffix("hosts.mk")
    return fn.strip("/")


# Folder-tree Phase 3: the real SETUP structure (incl. empty folders) and titles
# come from the WATO ``.wato`` files, not Livestatus (which only knows folders
# that contain hosts). Cached briefly — structure changes rarely, but the walk
# would otherwise run on every state tick.
_WATO_FOLDERS_TTL = 30.0
_wato_folders_cache: dict[str, tuple[float, list[FolderInfo]]] = {}


def _read_wato_info(wato_file: Path) -> dict[str, object] | None:
    """Parse one SETUP folder's ``.wato`` file (a Python dict literal).

    Uses ``ast.literal_eval`` (never ``exec``) — the file is config data, not
    code. Mirrors ``cmk.gui.watolib`` ``WATOFolderInfo`` (top-level ``title`` and
    ``__id``).
    """
    try:
        data = ast.literal_eval(wato_file.read_text(encoding="utf-8"))
    except (ValueError, SyntaxError, OSError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _folder_cgconf(info: dict[str, object] | None) -> tuple[list[str], bool]:
    """Read a folder's own contact-group config from its ``.wato`` ``attributes``.

    Returns ``(groups, recurse_perms)``. Mirrors Checkmk's ``HostContactGroupSpec``
    (``cmk.gui.watolib.host_attributes``): the modern form is a dict
    ``{"groups": [...], "recurse_perms": bool, ...}``; older Checkmk stored a
    ``(use, [groups])`` tuple (no separate recurse flag).
    """
    if not info:
        return [], False
    attrs = info.get("attributes")
    if not isinstance(attrs, dict):
        return [], False
    cg = attrs.get("contactgroups")
    if isinstance(cg, dict):
        raw = cg.get("groups", [])
        groups = [g for g in raw if isinstance(g, str)] if isinstance(raw, list) else []
        return groups, bool(cg.get("recurse_perms", False))
    if isinstance(cg, (list, tuple)) and len(cg) >= 2:
        raw = cg[1]
        groups = [g for g in raw if isinstance(g, str)] if isinstance(raw, (list, tuple)) else []
        return groups, False
    return [], False


def _parent_folder_path(path: str) -> str | None:
    """Parent folder path; "" for a top-level folder, None for the root ("")."""
    if path == "":
        return None
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _walk_wato_folders(wato_root: Path) -> list[FolderInfo]:
    """Every SETUP folder (incl. the "Main" root and empty ones) with its real
    title, stable id, and the effective read-permitted contact groups.

    The root folder ("") is included so the tree carries Checkmk's real root
    title ("Main") — both the List root row and the Map breadcrumb show it.
    ``__id`` survives folder rename/move, so it feeds ``folder_id`` for stable
    ``root_folder`` scoping.

    ``permitted_groups`` mirrors Checkmk's ``Folder.groups()``: a folder's own
    contact groups plus those inherited from any ancestor whose ``recurse_perms``
    is set. Used to scope the folder skeleton to what a non-see-all user may see,
    so empty SETUP folders aren't disclosed to users outside their contact groups.
    """
    titles: dict[str, str] = {}
    fids: dict[str, str] = {}
    own_groups: dict[str, list[str]] = {}
    recurse_perms: dict[str, bool] = {}
    for wato_file in wato_root.rglob(".wato"):
        rel = wato_file.parent.relative_to(wato_root)
        path = "" if rel == Path(".") else rel.as_posix()
        info = _read_wato_info(wato_file)
        title = info.get("title") if info else None
        fallback = path.rsplit("/", 1)[-1] if path else "Main"
        titles[path] = title if isinstance(title, str) and title else fallback
        fid = info.get("__id") if info else None
        fids[path] = fid if isinstance(fid, str) and fid else ""
        own_groups[path], recurse_perms[path] = _folder_cgconf(info)

    # Resolve effective permitted groups top-down (parents before children) so a
    # folder inherits an ancestor's groups exactly when that ancestor recurses.
    effective: dict[str, set[str]] = {}
    inherited: dict[str, set[str]] = {}
    for path in sorted(titles, key=lambda p: (p.count("/") if p else -1, p)):
        parent = _parent_folder_path(path)
        if parent is None:
            inh: set[str] = set()
        else:
            par_eff = effective.get(parent, set())
            inh = inherited.get(parent, set()) | (
                par_eff if recurse_perms.get(parent, False) else set()
            )
        inherited[path] = inh
        effective[path] = set(own_groups[path]) | inh

    folders: list[FolderInfo] = []
    for path, title in titles.items():
        entry: FolderInfo = {
            "path": path,
            "title": title,
            "permitted_groups": sorted(effective[path]),
        }
        if fids[path]:
            entry["folder_id"] = fids[path]
        folders.append(entry)
    return folders


async def _load_wato_folders() -> list[FolderInfo]:
    """Cached, off-event-loop read of the SETUP folder structure (CMK mode only)."""
    root = settings.checkmk_omd_root
    if not root:
        return []
    wato_root = Path(root) / "etc" / "check_mk" / "conf.d" / "wato"
    key = str(wato_root)
    now = time.monotonic()
    cached = _wato_folders_cache.get(key)
    if cached is not None and now - cached[0] < _WATO_FOLDERS_TTL:
        return cached[1]
    if not wato_root.is_dir():
        logger.warning("Folder-tree: WATO dir not found at %s (omd_root=%r)", wato_root, root)
        return []
    folders = await asyncio.to_thread(_walk_wato_folders, wato_root)
    logger.debug("Folder-tree: loaded %d WATO folders from %s", len(folders), wato_root)
    _wato_folders_cache[key] = (now, folders)
    return folders


class _MetricInfo(TypedDict):
    """Parsed perf_data entry (label + unit) used for rrddata queries."""

    label: str
    unit: str


def _rrd_metric_id(label: str) -> str:
    """Sanitize a perf_data metric label for use in a Livestatus rrddata column spec.

    CMC stores metrics with underscores in place of spaces and colons. The column
    name must not contain spaces or colons because those are delimiters in the LQL
    Columns header.
    """
    return label.replace(" ", "_").replace(":", "_")


# Livestatus state code → string mapping
_HOST_STATE_MAP = {0: "UP", 1: "DOWN", 2: "UNREACHABLE"}
_SERVICE_STATE_MAP = {0: "OK", 1: "WARNING", 2: "CRITICAL", 3: "UNKNOWN"}
# Checkmk BI aggregation states (cmk.bi.bi_aggregation.BIStates).
# -2 = ERROR / 4 = UNREACHABLE — both rare; collapsed onto UNKNOWN for OrbVis.


_HOST_MEMBER_COLUMNS = (
    "name state plugin_output acknowledged "
    "scheduled_downtime_depth notifications_enabled last_state_change"
)
_SVC_MEMBER_COLUMNS = (
    "host_name description state plugin_output acknowledged "
    "scheduled_downtime_depth notifications_enabled last_state_change"
)


def _host_member_rows(rows: list[LivestatusRow]) -> list[GroupMemberRow]:
    """Map ``_HOST_MEMBER_COLUMNS`` rows to GroupMemberRow (drawer triage list).

    Plugin output is cut to the first line so a one-line preview shows next to
    each member without bloating the response.
    """
    out: list[GroupMemberRow] = []
    for r in rows:
        name = _row_str(r, 0)
        if not name:
            continue
        out.append(
            GroupMemberRow(
                host=name,
                service="",
                state=_HOST_STATE_MAP.get(_row_int(r, 1), "UNKNOWN"),
                output=_row_str(r, 2).split("\n", 1)[0],
                acknowledged=bool(_row_int(r, 3)),
                in_downtime=_row_int(r, 4) > 0,
                notifications_enabled=bool(_row_int(r, 5)),
                last_state_change=_row_float(r, 6) or None,
            )
        )
    return out


def _service_member_rows(rows: list[LivestatusRow]) -> list[GroupMemberRow]:
    """Service counterpart of :func:`_host_member_rows` (``_SVC_MEMBER_COLUMNS``)."""
    out: list[GroupMemberRow] = []
    for r in rows:
        host = _row_str(r, 0)
        svc = _row_str(r, 1)
        if not host or not svc:
            continue
        out.append(
            GroupMemberRow(
                host=host,
                service=svc,
                state=_SERVICE_STATE_MAP.get(_row_int(r, 2), "UNKNOWN"),
                output=_row_str(r, 3).split("\n", 1)[0],
                acknowledged=bool(_row_int(r, 4)),
                in_downtime=_row_int(r, 5) > 0,
                notifications_enabled=bool(_row_int(r, 6)),
                last_state_change=_row_float(r, 7) or None,
            )
        )
    return out


def _parse_bi_state(state_raw: object) -> int:
    """Parse a BI state value (-1..3) from in-process or REST/ajax payloads.

    NOT ``state_raw or -1``: state 0 (OK) is falsy and the ``or`` collapsed
    every healthy aggregation to -1 → "PENDING". Strings appear in ajax
    payloads; non-numeric values degrade to -1 instead of raising.
    """
    if isinstance(state_raw, int | float):
        return int(state_raw)
    if isinstance(state_raw, str):
        try:
            return int(state_raw)
        except ValueError:
            return -1
    return -1


def _aggregations_to_object_states(
    raw: Mapping[str, object] | object, requested_ids: list[str]
) -> dict[str, ObjectState]:
    """Map a Checkmk BI result dict to OrbVis ObjectState entries.

    *raw* is a mapping ``{aggregation_id: {state, output, acknowledged, in_downtime}}``,
    produced either by the in-process cmk.bi path or by the REST API. Missing
    entries get a stale PENDING placeholder so the caller never sees gaps.
    """
    aggrs: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}
    out: dict[str, ObjectState] = {}
    for aid in requested_ids:
        entry = aggrs.get(aid)
        if not isinstance(entry, dict):
            out[aid] = ObjectState(object_id="", type="aggregation", state="PENDING", stale=True)
            continue
        out[aid] = ObjectState(
            object_id="",
            type="aggregation",
            state=BI_INT_TO_STATE.get(_parse_bi_state(entry.get("state", -1)), "UNKNOWN"),
            output=str(entry.get("output", "") or ""),
            acknowledged=bool(entry.get("acknowledged", False)),
            in_downtime=bool(entry.get("in_downtime", False)),
        )
    return out


def _hierarchy_to_node(node: Mapping[str, object], depth: int, max_depth: int) -> AggregationNode:
    """Convert one node from Checkmks ajax_fetch_aggregation_data hierarchy.

    Standalone-mode shape (per ``cmk.gui.nodevis.aggregation``): ``node_type``,
    ``name``, ``children`` plus state info under ``type_specific.core`` and
    leaf host/service identifiers in the same dict.
    """
    type_specific = node.get("type_specific")
    core: Mapping[str, object] = {}
    if isinstance(type_specific, Mapping):
        c = type_specific.get("core")
        if isinstance(c, Mapping):
            core = c

    node_type: Literal["bi_aggregator", "bi_leaf"] = (
        "bi_aggregator" if str(node.get("node_type") or "") == "bi_aggregator" else "bi_leaf"
    )
    host_name = str(core.get("hostname") or "") or None
    service = str(core.get("service") or "") or None

    children_raw = node.get("children") if depth < max_depth else None
    children: list[AggregationNode] = []
    if isinstance(children_raw, list):
        for child in children_raw:
            if isinstance(child, Mapping):
                children.append(_hierarchy_to_node(child, depth + 1, max_depth))

    return AggregationNode(
        name=str(node.get("name") or ""),
        node_type=node_type,
        state=_parse_bi_state(core.get("state", -1)),
        in_downtime=bool(core.get("in_downtime", False)),
        acknowledged=bool(core.get("acknowledged", False)),
        host_name=host_name,
        service_description=service,
        output=str(core.get("output", "") or ""),
        children=children,
    )


# Aggregate: worst state wins (higher = worse)
_HOST_SEVERITY = {"UP": 0, "UNREACHABLE": 1, "DOWN": 2, "PENDING": -1}
_SERVICE_SEVERITY = {"OK": 0, "UNKNOWN": 1, "WARNING": 2, "CRITICAL": 3, "PENDING": -1}
_STATE_TYPE_MAP = {0: "SOFT", 1: "HARD"}

_HOST_EXTRA_COLS = (
    "address alias last_check next_check state_type current_attempt max_check_attempts"
    " last_state_change notifications_enabled active_checks_enabled"
)
_SVC_EXTRA_COLS = (
    "last_check next_check state_type current_attempt max_check_attempts last_state_change"
    " notifications_enabled active_checks_enabled"
)
# Labels feed {{label:KEY}} and the object-label template on static and
# worldmap boards. Only the targeted per-object queries append them; the
# all_hosts / all_services bulk queries behind radar boards stay lean.
_HOST_LABEL_COLS = "labels"
_SVC_LABEL_COLS = "labels host_labels"

# Column lists for the on-demand object-details endpoint. Order matters —
# _build_details indexes positionally.
_HOST_DETAIL_COLS = (
    "long_plugin_output check_command latency execution_time is_flapping"
    " in_notification_period notification_period check_interval"
    " parents childs groups contact_groups labels"
)
_SVC_DETAIL_COLS = (
    "long_plugin_output check_command latency execution_time is_flapping"
    " in_notification_period notification_period check_interval"
    " host_groups groups contact_groups labels last_time_ok"
)
_COMMENT_COLS = "id author comment entry_time expire_time"
_DOWNTIME_COLS = "id author comment start_time end_time fixed"


def _apply_extra(
    state: ObjectState,
    row: LivestatusRow,
    offset: int = 5,
    *,
    include_address: bool = False,
    with_labels: bool = False,
) -> ObjectState:
    """Fill the tail ObjectState fields (address, timings, attempt counters) from the row."""
    col = offset
    if include_address:
        state.address = _row_str(row, col)
        state.alias = _row_str(row, col + 1)
        col += 2
    lc = _row_float(row, col)
    nc = _row_float(row, col + 1)
    lsc = _row_float(row, col + 5)
    state.last_check = lc if lc > 0 else None
    state.next_check = nc if nc > 0 else None
    state.state_type = _STATE_TYPE_MAP.get(_row_int(row, col + 2, default=1), "HARD")
    state.current_attempt = _row_int(row, col + 3)
    state.max_attempts = _row_int(row, col + 4)
    state.last_state_change = lsc if lsc > 0 else None
    state.notifications_enabled = _row_bool(row, col + 6, default=True)
    state.active_checks_enabled = _row_bool(row, col + 7, default=True)
    if not with_labels:
        return state
    # Service rows carry their host's labels in a trailing host_labels column
    # (rack, location, ... usually live on the host). The object's own labels
    # win on conflicts. Host rows end at labels, so the lookup yields {}.
    labels = {**_row_dict(row, col + 9), **_row_dict(row, col + 8)}
    state.labels = {str(k): str(v) for k, v in labels.items()}
    return state


def _is_central_local_socket(host: str | None, socket_path: str) -> bool:
    if not settings.checkmk_omd_root or host is not None:
        return False
    return socket_path == str(Path(settings.checkmk_omd_root) / "tmp" / "run" / "live")


@lru_cache(maxsize=1)
def _cmk_livestatus_client_available() -> bool:
    """True when Checkmks ``cmk.livestatus_client`` is importable.

    Cached: the import either succeeds for the process lifetime (OMD
    site-packages were injected by ``checkmk.setup()``) or never does
    (standalone). Symbols are imported top-level only — the ``_connection``
    submodule exists from 2.5 onwards, the top-level names are stable 2.3+.
    """
    try:
        from cmk.livestatus_client import SingleSiteConnection  # noqa: F401
    except ImportError:
        return False
    return True


def _lql_to_query(lql: str) -> Query:
    """Parse bare LQL into a structured ``Query`` for the cmk client.

    Only structured queries (``QuerySpecification``) get ``OutputFormat: json``
    from the client; plain strings are parsed with ``ast.literal_eval``, which
    is ~25x slower on large responses (5k rows: 144ms vs 6ms). Queries with
    blob columns automatically fall back to the python3 format inside the
    client. On anything unexpected (no GET line, repeated Columns) return the
    string query unchanged — correct, just slower.
    """
    from cmk.livestatus_client import Query, QuerySpecification

    # At "\n" only, as Livestatus ends a line, so a value with another line break
    # stays in its header; strip("\n"), not strip(), as an empty filter value
    # ("Filter: name != \n") carries a meaningful trailing space.
    lines = lql.strip("\n").split("\n")
    if not lines or not lines[0].startswith("GET "):
        return Query(lql)
    columns: list[str] = []
    headers: list[str] = []
    for line in lines[1:]:
        if line.startswith("Columns:"):
            if columns:
                return Query(lql)
            columns = line.split(":", 1)[1].split()
        else:
            headers.append(line)
    header_str = "\n".join(headers) + "\n" if headers else ""
    return Query(QuerySpecification(lines[0][4:].strip(), columns, header_str))


def _build_state_from_row(
    row: LivestatusRow,
    state_map: dict[int, str],
    type_: str,
    *,
    include_address: bool = False,
    with_labels: bool = False,
    site_id: str | None = None,
) -> ObjectState:
    """Construct an ObjectState from a livestatus row with the standard 5-column prefix."""
    state = ObjectState(
        object_id="",
        type=type_,
        state=state_map.get(_row_int(row, 0), "UNKNOWN"),
        output=_row_str(row, 1),
        perf_data=_row_str(row, 2),
        acknowledged=_row_bool(row, 3, default=False),
        in_downtime=_row_int(row, 4) > 0,
        site_id=site_id,
    )
    return _apply_extra(state, row, include_address=include_address, with_labels=with_labels)


def _parse_host_state_row(
    row: LivestatusRow, *, site_id: str | None = None, with_labels: bool = False
) -> tuple[str, ObjectState]:
    """Parse host row [name, state, output, perf_data, ack, downtime, ...extra]."""
    state = ObjectState(
        object_id="",
        type="host",
        state=_HOST_STATE_MAP.get(_row_int(row, 1), "UNKNOWN"),
        output=_row_str(row, 2),
        perf_data=_row_str(row, 3),
        acknowledged=_row_bool(row, 4, default=False),
        in_downtime=_row_int(row, 5) > 0,
        site_id=site_id,
    )
    return _row_str(row, 0), _apply_extra(
        state, row, offset=6, include_address=True, with_labels=with_labels
    )


def _parse_service_state_row(
    row: LivestatusRow, *, site_id: str | None = None, with_labels: bool = False
) -> tuple[tuple[str, str], ObjectState]:
    """Parse service row [host_name, description, state, output, perf_data, ack, downtime, ...extra]."""
    state = ObjectState(
        object_id="",
        type="service",
        state=_SERVICE_STATE_MAP.get(_row_int(row, 2), "UNKNOWN"),
        output=_row_str(row, 3),
        perf_data=_row_str(row, 4),
        acknowledged=_row_bool(row, 5, default=False),
        in_downtime=_row_int(row, 6) > 0,
        site_id=site_id,
    )
    return (_row_str(row, 0), _row_str(row, 1)), _apply_extra(
        state, row, offset=7, with_labels=with_labels
    )


def _row_strs(row: LivestatusRow, idx: int) -> list[str]:
    """Return a string list from a Livestatus list-typed column."""
    return [str(x) for x in _row_list(row, idx) if x]


def _build_details(
    type_: Literal["host", "service"],
    host: str,
    service: str | None,
    row: LivestatusRow,
    comment_rows: list[LivestatusRow],
    downtime_rows: list[LivestatusRow],
) -> ObjectDetails:
    """Map a host/service detail row + comments/downtimes onto ObjectDetails.

    Column order must mirror ``_HOST_DETAIL_COLS`` / ``_SVC_DETAIL_COLS``.
    The leading 9 columns are common; the trailing group list differs (host:
    parents, children, groups · service: host_groups, groups + last_time_ok).
    """
    common_count = 8
    d = ObjectDetails(
        type=type_,
        host_name=host,
        service_description=service,
        # Livestatus encodes line breaks in the agent output as the literal "\n"
        # so they survive the line-based wire protocol; the UI wants real newlines.
        long_output=_row_str(row, 0).replace("\\n", "\n").replace("\\r", ""),
        check_command=_row_str(row, 1),
        latency=_row_float_or_none(row, 2),
        execution_time=_row_float_or_none(row, 3),
        is_flapping=_row_bool(row, 4, default=False),
        in_notification_period=_row_bool(row, 5, default=True),
        notification_period=_row_str(row, 6),
        check_interval=_row_float_or_none(row, 7),
    )

    if type_ == "host":
        d.parents = _row_strs(row, common_count)
        d.children = _row_strs(row, common_count + 1)
        d.host_groups = _row_strs(row, common_count + 2)
        d.contact_groups = _row_strs(row, common_count + 3)
        d.labels = {str(k): str(v) for k, v in _row_dict(row, common_count + 4).items()}
    else:
        d.host_groups = _row_strs(row, common_count)
        d.service_groups = _row_strs(row, common_count + 1)
        d.contact_groups = _row_strs(row, common_count + 2)
        d.labels = {str(k): str(v) for k, v in _row_dict(row, common_count + 3).items()}
        d.last_time_ok = _row_float_or_none(row, common_count + 4)

    d.comments = [
        CommentInfo(
            id=_row_int(r, 0),
            author=_row_str(r, 1),
            comment=_row_str(r, 2),
            entry_time=_row_float(r, 3),
            expire_time=_row_float_or_none(r, 4),
        )
        for r in comment_rows
    ]
    d.downtimes = [
        DowntimeInfo(
            id=_row_int(r, 0),
            author=_row_str(r, 1),
            comment=_row_str(r, 2),
            start_time=_row_float(r, 3),
            end_time=_row_float(r, 4),
            fixed=_row_bool(r, 5, default=True),
        )
        for r in downtime_rows
    ]
    return d


def _perf_metric_names(perf_data: str) -> list[str]:
    return [m.split("=")[0].strip() for m in perf_data.split() if "=" in m]


def _parse_metrics_from_perf(perf_data: str) -> list[_MetricInfo]:
    """Parse perf_data string into [{label, unit}] for rrddata queries."""
    results: list[_MetricInfo] = []
    for label, rest in perf_parts(perf_data):
        # Extract unit from the value part (digits/dots/minus, then unit letters)
        m = re.match(r"[-\d.]+([a-zA-Z%]*)", rest.split(";")[0])
        unit = m.group(1) if m else ""
        results.append({"label": label, "unit": unit})
    return results


class LivestatusConnection(ConnectionBase):
    """Connects to a Livestatus socket (Unix or TCP) and queries host/service states."""

    connection_id: str = "live_1"

    def __init__(
        self,
        socket_path: str = "/var/run/nagios/rw/live",
        host: str | None = None,
        port: int = 6557,
        tls: bool = True,
        tls_verify: bool = False,
        timeout: float = 10.0,
        checkmk_url: str | None = None,
        automation_user: str | None = None,
        automation_secret: str | None = None,
        verify_ssl: bool = True,
    ) -> None:
        self._socket_path = socket_path
        self._host = host
        self._port = port
        # TLS only applies to the TCP path. OMD's `LIVESTATUS_TLS=on` wraps
        # the 6557 listener in stunnel; opening a plain TCP socket against
        # it succeeds at the TCP layer but the stunnel side drops the bytes,
        # so every query silently returns garbage. Built once at init so a
        # high-fanout flow-board burst doesn't rebuild the context per
        # connection.
        self._tls = tls
        self._tls_verify = tls_verify
        self._ssl_ctx: ssl.SSLContext | None = self._build_ssl_context() if (tls and host) else None
        self._timeout = timeout
        self._checkmk_url = checkmk_url
        self._automation_user = automation_user
        self._automation_secret = automation_secret
        self._verify_ssl = verify_ssl
        self._unbound_credentials_logged = False
        self._semaphore = asyncio.Semaphore(settings.connection_pool_size)
        # Separate, tighter cap on bulk-services fan-out so 500-host top-K
        # fetches don't blast the unix-socket listen backlog (EAGAIN). Held
        # at chunk granularity in get_hosts_services_batch.
        self._bulk_chunk_semaphore = asyncio.Semaphore(
            settings.flow_board_bulk_max_concurrent_chunks
        )
        # Keyed by AuthUser scope (None = unscoped): contact-scoped users get
        # a filtered aggregation list, so entries must not leak across scopes.
        self._aggregations_cache: dict[MonitoringScope, tuple[float, list[AggregationInfo]]] = {}
        # Per-site trust: last successful foldertree host rows per
        # (auth-scope, site-filter) -> site_id, replayed when a site dies.
        self._ft_rows_cache: dict[
            tuple[MonitoringScope, bool, tuple[str, ...] | None],
            dict[str, tuple[float, list[FolderTreeHostRow]]],
        ] = {}
        # Per (auth-scope, host-set) cache for get_services_summary
        # (TTL=_SERVICES_SUMMARY_CACHE_TTL).
        self._services_summary_cache: dict[
            tuple[MonitoringScope, frozenset[str]], tuple[float, dict[str, ServicesSummary]]
        ] = {}

        # Auto-federate when this connection points at the central site's local
        # Livestatus socket — the socket only sees local data, so MultiSiteConnection
        # is required to also reach remote-site hosts/services.
        self._local_socket = _is_central_local_socket(host, socket_path)
        # The site a TCP connection reaches, as sites.mk names it (None: unknown).
        # Spellings are matched here; a name for an IP only once a user kept to
        # some sites asks, as that blocks on DNS (see _settle_socket_site).
        tcp_in_cmk = bool(host and settings.checkmk_omd_root)
        self._socket_site = (
            _cmk_sites.site_at(host, port, resolve=False) if host and tcp_in_cmk else None
        )
        self._socket_site_unsettled = tcp_in_cmk and self._socket_site is None
        self._sites: dict[str, dict[str, object]] | None = (
            _cmk_sites.load_sites() if self._local_socket else None
        )
        self._mc: MultiSiteConnection | None = None  # lazy
        self._mc_mtime: float = 0.0
        # monotonic timestamp of the last MC (re)build — drives the dead-site
        # reconnect retry (see _mc_needs_rebuild).
        self._mc_built_at: float = 0.0
        self._mc_lock = threading.Lock()
        self._mc_dead: set[str] = set()
        if self._sites:
            logger.info(
                "Livestatus federation enabled: %d sites (%s)",
                len(self._sites),
                ", ".join(sorted(self._sites)),
            )

        # Standalone deliberately keeps the native asyncio path (_query_raw);
        # in OMD context the maintained cmk client replaces it.
        self._use_cmk_client: bool = (
            self._sites is None
            and _cmk_integration.available
            and _cmk_livestatus_client_available()
        )
        self._ss_socketurl = f"tcp:{host}:{port}" if host else f"unix:{socket_path}"
        # Explicit because the client's verify=True fallback reads $OMD_ROOT
        # from the environment, which OrbVis does not rely on.
        self._ss_ca_file: str | None = _site_ca_file()
        if self._use_cmk_client:
            logger.info("Livestatus single-site via cmk.livestatus_client (%s)", self._ss_socketurl)

    @asynccontextmanager
    @override
    async def with_monitoring_scope(self, scope: MonitoringScope) -> AsyncIterator[None]:
        """Context manager: scope Livestatus queries to what *scope* may see.

        While active, every query in this asyncio task carries
        ``AuthUser: <username>``, so Livestatus only returns hosts and services
        the user is a contact for, and asks only the sites of *scope*.
        """
        token = _scope_ctx.set(scope)
        try:
            yield
        finally:
            _scope_ctx.reset(token)

    @asynccontextmanager
    async def with_folder_scope(self, scope: FolderScope | None) -> AsyncIterator[None]:
        """Context manager: scope the SETUP folder skeleton (``get_folder_tree``)
        to *scope*'s readable folders. Independent of ``with_monitoring_scope`` because
        folder-read permission and monitoring host visibility differ."""
        token = _folder_scope_ctx.set(scope)
        try:
            yield
        finally:
            _folder_scope_ctx.reset(token)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def get_host_state(self, hostname: str) -> ObjectState:
        query = (
            f"GET hosts\n"
            f"Columns: state plugin_output perf_data acknowledged scheduled_downtime_depth {_HOST_EXTRA_COLS} {_HOST_LABEL_COLS}\n"
            f"Filter: name = {_ls_escape(hostname)}\n"
        )
        tagged = await self._query_with_site(query)
        if not tagged:
            return ObjectState(object_id="", type="host", state="PENDING")
        sid, row = tagged[0]
        return _build_state_from_row(
            row,
            _HOST_STATE_MAP,
            "host",
            with_labels=True,
            include_address=True,
            site_id=_default_site_id(sid),
        )

    async def get_service_state(self, host: str, service: str) -> ObjectState:
        query = (
            f"GET services\n"
            f"Columns: state plugin_output perf_data acknowledged scheduled_downtime_depth {_SVC_EXTRA_COLS} {_SVC_LABEL_COLS}\n"
            f"Filter: host_name = {_ls_escape(host)}\n"
            f"Filter: description = {_ls_escape(service)}\n"
        )
        tagged = await self._query_with_site(query)
        if not tagged:
            return ObjectState(object_id="", type="service", state="PENDING")
        sid, row = tagged[0]
        return _build_state_from_row(
            row,
            _SERVICE_STATE_MAP,
            "service",
            with_labels=True,
            site_id=_default_site_id(sid),
        )

    async def host_visible(self, hostname: str, site_id: str | None = None) -> bool:
        """Whether *hostname* exists on *site_id* and is visible in the current auth scope.

        Run inside ``with_monitoring_scope`` this answers "is the user a contact for
        this host" — the commands API uses it so the livestatus pipe (which
        itself enforces no ACLs) can't be used on objects outside the user's
        contact groups or sites. *site_id* (None: the own site) is where the
        command goes; a host of the same name elsewhere does not count.
        """
        query = f"GET hosts\nColumns: name\nFilter: name = {_ls_escape(hostname)}\n"
        return await self._visible_on(query, site_id)

    async def service_visible(self, host: str, service: str, site_id: str | None = None) -> bool:
        """Service counterpart of :meth:`host_visible`."""
        query = (
            "GET services\nColumns: description\n"
            f"Filter: host_name = {_ls_escape(host)}\n"
            f"Filter: description = {_ls_escape(service)}\n"
        )
        return await self._visible_on(query, site_id)

    async def _visible_on(self, query: str, site_id: str | None) -> bool:
        await self._settle_socket_site()
        if not self.site_in_scope(site_id):
            return False
        rows = await self._query_with_site(query)
        if not self._sites:
            return bool(rows)
        target = _default_site_id(site_id)
        return any(_default_site_id(site) == target for site, _row in rows)

    async def get_service_perf_and_cmd(self, host: str, service: str) -> tuple[str, str]:
        """Return (perf_data, check_command) for a single service."""
        return await self._visible_perf_and_cmd(host, service) or ("", "")

    async def get_host_details(self, hostname: str) -> ObjectDetails | None:
        return await self._fetch_details("host", hostname, None)

    async def get_service_details(self, hostname: str, service: str) -> ObjectDetails | None:
        return await self._fetch_details("service", hostname, service)

    async def _get_metric_titles(self, host: str, service: str | None) -> dict[str, str]:
        """Lookup display titles for the host/service's perf_data metric IDs via
        Checkmk's own metric registry. For a service the check command drives
        Checkmk's translation (renames); the raw label stays the key."""
        if service:
            perf_data, check_command = await self.get_service_perf_and_cmd(host, service)
            cmk = await asyncio.to_thread(metric_titles, perf_data, check_command)
            names = [m.split("=", 1)[0].strip("'") for m in perf_data.split() if "=" in m]
            return {n: cmk.get(n) or _title_case(n) for n in names}
        try:
            visible = await self._visible_perf_and_cmd(host, None)
        except Exception as exc:
            logger.debug("Failed to get perf_data from Livestatus: %s", exc)
            visible = None
        names = _perf_metric_names(visible[0]) if visible else []
        return {n: _cmk_metric_title(n) for n in names}

    async def _fetch_details(
        self, type_: Literal["host", "service"], host: str, service: str | None
    ) -> ObjectDetails | None:
        is_host = type_ == "host"
        now = int(time.time())
        if is_host:
            row_table, row_filter = "hosts", f"Filter: name = {_ls_escape(host)}\n"
            scope_filter = (
                f"Filter: host_name = {_ls_escape(host)}\nFilter: is_service = 0\nAnd: 2\n"
            )
        else:
            assert service is not None
            row_table = "services"
            row_filter = (
                f"Filter: host_name = {_ls_escape(host)}\n"
                f"Filter: description = {_ls_escape(service)}\n"
            )
            scope_filter = (
                f"Filter: host_name = {_ls_escape(host)}\n"
                f"Filter: service_description = {_ls_escape(service)}\nAnd: 2\n"
            )
        cols = _HOST_DETAIL_COLS if is_host else _SVC_DETAIL_COLS
        # Drop expired comments and ended downtimes — the drawer header reads
        # "Active downtimes", and stale comments add noise without value.
        active_cmt = f"Filter: expire_time = 0\nFilter: expire_time >= {now}\nOr: 2\n"
        active_dt = f"Filter: end_time >= {now}\n"
        rows, cmt_rows, dt_rows, metric_titles = await asyncio.gather(
            self._query(f"GET {row_table}\nColumns: {cols}\n{row_filter}"),
            self._query(f"GET comments\nColumns: {_COMMENT_COLS}\n{scope_filter}{active_cmt}"),
            self._query(f"GET downtimes\nColumns: {_DOWNTIME_COLS}\n{scope_filter}{active_dt}"),
            self._get_metric_titles(host, service),
        )
        if not rows:
            return None
        details = _build_details(type_, host, service, rows[0], cmt_rows, dt_rows)
        details.metric_titles = metric_titles
        return details

    async def get_host_hard_state(self, hostname: str) -> ObjectState:
        query = (
            f"GET hosts\n"
            f"Columns: last_hard_state plugin_output perf_data acknowledged scheduled_downtime_depth {_HOST_EXTRA_COLS} {_HOST_LABEL_COLS}\n"
            f"Filter: name = {_ls_escape(hostname)}\n"
        )
        tagged = await self._query_with_site(query)
        if not tagged:
            return ObjectState(object_id="", type="host", state="PENDING")
        sid, row = tagged[0]
        return _build_state_from_row(
            row,
            _HOST_STATE_MAP,
            "host",
            with_labels=True,
            include_address=True,
            site_id=_default_site_id(sid),
        )

    async def get_service_hard_state(self, host: str, service: str) -> ObjectState:
        query = (
            f"GET services\n"
            f"Columns: last_hard_state plugin_output perf_data acknowledged scheduled_downtime_depth {_SVC_EXTRA_COLS} {_SVC_LABEL_COLS}\n"
            f"Filter: host_name = {_ls_escape(host)}\n"
            f"Filter: description = {_ls_escape(service)}\n"
        )
        tagged = await self._query_with_site(query)
        if not tagged:
            return ObjectState(object_id="", type="service", state="PENDING")
        sid, row = tagged[0]
        return _build_state_from_row(
            row,
            _SERVICE_STATE_MAP,
            "service",
            with_labels=True,
            site_id=_default_site_id(sid),
        )

    async def get_hostgroup_states(self, group: str) -> ObjectState:
        # Distinguish "group does not exist" (NOT_FOUND) from "group exists but
        # is empty / hosts not yet checked" (PENDING) so the UI can render them
        # differently. Two queries are intentional — `GET hosts ... Filter:
        # groups >=` returns 0 rows for both cases, which is what the user
        # complained about.
        exists_q = f"GET hostgroups\nColumns: name\nFilter: name = {_ls_escape(group)}\n"
        exists_rows = await self._query(exists_q)
        if not exists_rows:
            return ObjectState(object_id="", type="hostgroup", state="NOT_FOUND")
        query = f"GET hosts\nColumns: state\nFilter: groups >= {_ls_escape(group)}\n"
        rows = await self._query(query)
        if not rows:
            return ObjectState(object_id="", type="hostgroup", state="PENDING")
        states = [_HOST_STATE_MAP.get(_row_int(r, 0), "UNKNOWN") for r in rows]
        worst = max(states, key=lambda s: _HOST_SEVERITY.get(s, 0))
        # Map host states onto the services_summary slots so the hover/tooltip
        # can render counts the same way it does for host objects: UP=ok,
        # DOWN=critical, UNREACHABLE=unknown.
        summary = ServicesSummary(
            ok=sum(1 for s in states if s == "UP"),
            critical=sum(1 for s in states if s == "DOWN"),
            unknown=sum(1 for s in states if s == "UNREACHABLE"),
            pending=sum(1 for s in states if s == "PENDING"),
        )
        return ObjectState(object_id="", type="hostgroup", state=worst, services_summary=summary)

    async def get_servicegroup_states(self, group: str) -> ObjectState:
        exists_q = f"GET servicegroups\nColumns: name\nFilter: name = {_ls_escape(group)}\n"
        exists_rows = await self._query(exists_q)
        if not exists_rows:
            return ObjectState(object_id="", type="servicegroup", state="NOT_FOUND")
        query = f"GET services\nColumns: state\nFilter: groups >= {_ls_escape(group)}\n"
        rows = await self._query(query)
        if not rows:
            return ObjectState(object_id="", type="servicegroup", state="PENDING")
        states = [_SERVICE_STATE_MAP.get(_row_int(r, 0), "UNKNOWN") for r in rows]
        worst = max(states, key=lambda s: _SERVICE_SEVERITY.get(s, 0))
        summary = ServicesSummary(
            ok=sum(1 for s in states if s == "OK"),
            warning=sum(1 for s in states if s == "WARNING"),
            critical=sum(1 for s in states if s == "CRITICAL"),
            unknown=sum(1 for s in states if s == "UNKNOWN"),
            pending=sum(1 for s in states if s == "PENDING"),
        )
        return ObjectState(object_id="", type="servicegroup", state=worst, services_summary=summary)

    async def get_dyngroup_member_states(
        self, object_types: str, object_filter: str
    ) -> list[GroupMemberRow]:
        lql_filter = object_filter.replace("\\n", "\n")
        if not lql_filter.endswith("\n"):
            lql_filter += "\n"
        if object_types == "service":
            query = f"GET services\nColumns: {_SVC_MEMBER_COLUMNS}\n{lql_filter}"
            return _service_member_rows(await self._query(query))
        query = f"GET hosts\nColumns: {_HOST_MEMBER_COLUMNS}\n{lql_filter}"
        return _host_member_rows(await self._query(query))

    async def get_dyngroup_state(self, object_types: str, object_filter: str) -> ObjectState:
        # NagVis-style: feed the validated filter into GET hosts/services and
        # aggregate worst-of. normalize_object_filter at the schema layer has
        # already restricted this to safe Filter:/And:/Or: lines.
        lql_filter = object_filter.replace("\\n", "\n")
        if not lql_filter.endswith("\n"):
            lql_filter += "\n"
        if object_types == "service":
            rows = await self._query(f"GET services\nColumns: state\n{lql_filter}")
            if not rows:
                return ObjectState(object_id="", type="dyngroup", state="PENDING")
            states = [_SERVICE_STATE_MAP.get(_row_int(r, 0), "UNKNOWN") for r in rows]
            worst = max(states, key=lambda s: _SERVICE_SEVERITY.get(s, 0))
            summary = ServicesSummary(
                ok=sum(1 for s in states if s == "OK"),
                warning=sum(1 for s in states if s == "WARNING"),
                critical=sum(1 for s in states if s == "CRITICAL"),
                unknown=sum(1 for s in states if s == "UNKNOWN"),
                pending=sum(1 for s in states if s == "PENDING"),
            )
            return ObjectState(object_id="", type="dyngroup", state=worst, services_summary=summary)
        # Host dyngroups report two rollups: member host states and their
        # aggregated service states (the O(1) num_services_* counters).
        rows = await self._query(
            "GET hosts\nColumns: state num_services_ok num_services_warn "
            f"num_services_crit num_services_unknown num_services_pending\n{lql_filter}"
        )
        if not rows:
            return ObjectState(object_id="", type="dyngroup", state="PENDING")
        states = [_HOST_STATE_MAP.get(_row_int(r, 0), "UNKNOWN") for r in rows]
        worst = max(states, key=lambda s: _HOST_SEVERITY.get(s, 0))
        hosts_summary = ServicesSummary(
            ok=sum(1 for s in states if s == "UP"),
            critical=sum(1 for s in states if s == "DOWN"),
            unknown=sum(1 for s in states if s == "UNREACHABLE"),
            pending=sum(1 for s in states if s == "PENDING"),
        )
        services_summary = ServicesSummary(
            ok=sum(_row_int(r, 1) for r in rows),
            warning=sum(_row_int(r, 2) for r in rows),
            critical=sum(_row_int(r, 3) for r in rows),
            unknown=sum(_row_int(r, 4) for r in rows),
            pending=sum(_row_int(r, 5) for r in rows),
        )
        return ObjectState(
            object_id="",
            type="dyngroup",
            state=worst,
            services_summary=services_summary,
            hosts_summary=hosts_summary,
        )

    async def get_objects(
        self, obj_type: str, host: str | None = None, search: str | None = None
    ) -> list[str]:
        # CMK-style server-side autocompleter: filter by the typed substring
        # (`~~` = case-insensitive regex) AND hard-cap with `Limit`, so a
        # multi-million-host site filters+bounds at the source instead of
        # streaming every name into the editor. Mirrors cmk.gui
        # monitored_hostname_autocompleter (which uses set_limit). The cap is
        # logged when hit so truncation isn't silent.
        limit = settings.object_autocomplete_limit
        q = (search or "").strip()

        def _capped(names: list[str], what: str) -> list[str]:
            if len(names) >= limit:
                logger.info(
                    "%s autocomplete truncated to %d; site has more — type to narrow", what, limit
                )
            return names

        def _name_filter(column: str) -> str:
            # ``~~`` is a case-insensitive *regex* match — escape the typed
            # substring (same as search_services) or a literal `(`/`[`/`+`
            # makes livestatus reject the whole query.
            return f"Filter: {column} ~~ {_ls_escape(re.escape(q))}\n" if q else ""

        if obj_type == "host":
            rows = await self._query(
                f"GET hosts\nColumns: name\n{_name_filter('name')}Limit: {limit}\n"
            )
            return _capped([_row_str(r, 0) for r in rows], "host")
        if obj_type == "service":
            # Scope to one host — fetching every service times out at scale.
            host_filter = f"Filter: host_name = {_ls_escape(host)}\n" if host else ""
            rows = await self._query(
                f"GET services\nColumns: host_name description\n"
                f"{host_filter}{_name_filter('description')}Limit: {limit}\n"
            )
            return _capped([f"{_row_str(r, 0)};{_row_str(r, 1)}" for r in rows], "service")
        if obj_type == "hostgroup":
            rows = await self._query(
                f"GET hostgroups\nColumns: name\n{_name_filter('name')}Limit: {limit}\n"
            )
            return _capped([_row_str(r, 0) for r in rows], "hostgroup")
        if obj_type == "servicegroup":
            rows = await self._query(
                f"GET servicegroups\nColumns: name\n{_name_filter('name')}Limit: {limit}\n"
            )
            return _capped([_row_str(r, 0) for r in rows], "servicegroup")
        return []

    async def get_group_members(self, group_type: str, group_name: str) -> list[str]:
        if group_type == "all_hosts":
            rows = await self._query("GET hosts\nColumns: name\n")
            return [_row_str(r, 0) for r in rows]
        if group_type == "all_services":
            rows = await self._query("GET services\nColumns: host_name description\n")
            return [f"{_row_str(r, 0)};{_row_str(r, 1)}" for r in rows]
        if group_type == "hostgroup":
            query = f"GET hosts\nColumns: name\nFilter: groups >= {_ls_escape(group_name)}\n"
            rows = await self._query(query)
            return [_row_str(r, 0) for r in rows]
        if group_type == "servicegroup":
            query = f"GET services\nColumns: host_name description\nFilter: groups >= {_ls_escape(group_name)}\n"
            rows = await self._query(query)
            return [f"{_row_str(r, 0)};{_row_str(r, 1)}" for r in rows]
        return []

    async def get_topology(self) -> list[TopologyRow]:
        # Fetch hosts + status-detail columns + per-host service-state counters.
        # The num_services_* columns are O(1) on the hosts table (Livestatus
        # core maintains them) so the donut summary comes for free in this
        # single query — no separate Stats round-trip, multisite-safe because
        # each row is self-contained per host.
        tagged = await self._query_with_site(
            "GET hosts\n"
            "Columns: name parents state plugin_output "
            "alias address acknowledged scheduled_downtime_depth last_check next_check "
            "state_type current_attempt max_check_attempts last_state_change "
            "notifications_enabled active_checks_enabled "
            "num_services_ok num_services_warn num_services_crit "
            "num_services_unknown num_services_pending\n"
        )
        result: list[TopologyRow] = []
        for site_id, r in tagged:
            name = _row_str(r, 0)
            if not name:
                continue
            raw_parents = r[1] if len(r) > 1 else ""
            if isinstance(raw_parents, list):
                parents = [p for p in raw_parents if isinstance(p, str) and p]
            elif isinstance(raw_parents, str):
                parents = [p.strip() for p in raw_parents.split(",") if p.strip()]
            else:
                parents = []
            lc = _row_float(r, 8)
            nc = _row_float(r, 9)
            lsc = _row_float(r, 13)
            row: TopologyRow = {
                "name": name,
                "parents": parents,
                "state": _HOST_STATE_MAP.get(_row_int(r, 2), "UNKNOWN"),
                "output": _row_str(r, 3),
                "alias": _row_str(r, 4),
                "address": _row_str(r, 5),
                "acknowledged": _row_bool(r, 6, default=False),
                "in_downtime": _row_int(r, 7) > 0,
                "last_check": lc if lc > 0 else None,
                "next_check": nc if nc > 0 else None,
                "state_type": _STATE_TYPE_MAP.get(_row_int(r, 10, default=1), "HARD"),
                "current_attempt": _row_int(r, 11),
                "max_attempts": _row_int(r, 12),
                "last_state_change": lsc if lsc > 0 else None,
                "notifications_enabled": _row_bool(r, 14, default=True),
                "active_checks_enabled": _row_bool(r, 15, default=True),
                "services_summary": _services_summary_from_row(r, 16),
            }
            # Federated multisite tags rows with site_id; single-site connections
            # don't, but consumers (FlowBoard site umbrella, drawer aggregation)
            # still want a stable identifier to group hosts under.
            row["site_id"] = _default_site_id(site_id)
            result.append(row)
        return result

    async def get_host_services(self, hostname: str, only_hard: bool = False) -> list[ServiceRow]:
        state_col = "last_hard_state" if only_hard else "state"
        rows = await self._query(
            "GET services\n"
            f"Filter: host_name = {_ls_escape(hostname)}\n"
            f"Columns: description {state_col} plugin_output acknowledged scheduled_downtime_depth "
            "last_state_change is_flapping\n"
        )
        return [
            ServiceRow(
                name=_row_str(r, 0),
                state=_SERVICE_STATE_MAP.get(_row_int(r, 1), "UNKNOWN"),
                output=_row_str(r, 2),
                acknowledged=bool(_row_int(r, 3)),
                in_downtime=_row_int(r, 4) > 0,
                last_state_change=_row_float_or_none(r, 5),
                is_flapping=bool(_row_int(r, 6)),
            )
            for r in rows
        ]

    async def search_services(
        self,
        *,
        host_terms: list[str],
        service_terms: list[str],
        any_terms: list[str],
        limit: int,
        only_hard: bool = False,
    ) -> list[ServiceMatchRow]:
        conds = len(service_terms) + len(host_terms) + len(any_terms)
        if conds == 0:
            return []
        state_col = "last_hard_state" if only_hard else "state"

        # ``~~`` is a case-insensitive *regex* match, so the needle is regex-escaped
        # to behave as a literal substring — otherwise a service name with a regex
        # metachar (``Filesystem /var (NFS)``, ``CPU (3)``, ``c++``) would mis-match
        # or, with an unbalanced ``(``/``+``, make Livestatus reject the query.
        # Livestatus combines bare Filter lines with AND by default; each bare term
        # collapses its two columns with ``Or: 2`` first, then a trailing ``And:``
        # ANDs all the resulting conditions together.
        def _rx(needle: str) -> str:
            return _ls_escape(re.escape(needle))

        filters = ""
        for t in service_terms:
            filters += f"Filter: description ~~ {_rx(t)}\n"
        for t in host_terms:
            filters += f"Filter: host_name ~~ {_rx(t)}\n"
        for t in any_terms:
            filters += f"Filter: host_name ~~ {_rx(t)}\nFilter: description ~~ {_rx(t)}\nOr: 2\n"
        if conds > 1:
            filters += f"And: {conds}\n"
        # limit + 1 so the caller can distinguish a full page from a truncated one.
        tagged = await self._query_with_site(
            f"GET services\n"
            f"Columns: host_name description {state_col} plugin_output acknowledged "
            f"scheduled_downtime_depth last_state_change is_flapping\n"
            f"{filters}Limit: {limit + 1}\n"
        )
        return [
            ServiceMatchRow(
                host_name=_row_str(r, 0),
                name=_row_str(r, 1),
                state=_SERVICE_STATE_MAP.get(_row_int(r, 2), "UNKNOWN"),
                output=_row_str(r, 3),
                acknowledged=bool(_row_int(r, 4)),
                in_downtime=_row_int(r, 5) > 0,
                last_state_change=_row_float_or_none(r, 6),
                is_flapping=bool(_row_int(r, 7)),
                site_id=_default_site_id(sid),
            )
            for sid, r in tagged
        ]

    async def get_host_geo(self, hostname: str) -> tuple[float, float] | None:
        query = (
            f"GET hosts\n"
            f"Columns: labels custom_variable_names custom_variable_values\n"
            f"Filter: name = {_ls_escape(hostname)}\n"
        )
        rows = await self._query(query)
        if not rows or not rows[0]:
            return None
        r = rows[0]
        return _resolve_host_coords(_row_dict(r, 0), _row_list(r, 1), _row_list(r, 2))

    async def get_group_member_states(
        self, group_type: str, group_name: str
    ) -> list[GroupMemberRow]:
        """Fetch per-member state details for a host- or service-group.

        Single Livestatus query per group — the drawer renders the triage
        list straight from the result without a follow-up round-trip. Plugin
        output is the first non-empty line so a one-line preview shows next
        to each member without bloating the response.
        """
        if group_type == "hostgroup":
            query = (
                f"GET hosts\nColumns: {_HOST_MEMBER_COLUMNS}\n"
                f"Filter: groups >= {_ls_escape(group_name)}\n"
            )
            return _host_member_rows(await self._query(query))
        if group_type == "servicegroup":
            query = (
                f"GET services\nColumns: {_SVC_MEMBER_COLUMNS}\n"
                f"Filter: groups >= {_ls_escape(group_name)}\n"
            )
            return _service_member_rows(await self._query(query))
        return []

    async def get_hosts_with_geo(
        self, *, group_type: str | None = None, group_name: str | None = None
    ) -> list[GeoHost]:
        """Return every host whose monitoring data carries geo-coordinates.

        Reads the same label/custom-variable conventions as ``get_host_geo``:
        orbvis_lat / orbvis_lng labels first, legacy LAT / LONG custom vars as
        fallback. Hosts without geo data are filtered out so the worldmap
        automap source receives a clean list.
        """
        filt = ""
        if group_type == "hostgroup" and group_name:
            filt = f"Filter: groups >= {_ls_escape(group_name)}\n"
        elif group_type == "servicegroup" and group_name:
            # servicegroup membership lives on the services table; resolve to
            # the unique host names that own a member service.
            svc_rows = await self._query(
                f"GET services\nColumns: host_name\nFilter: groups >= {_ls_escape(group_name)}\n"
            )
            host_names = {_row_str(r, 0) for r in svc_rows if _row_str(r, 0)}
            if not host_names:
                return []
            host_filters = "".join(f"Filter: name = {_ls_escape(h)}\n" for h in host_names)
            filt = f"{host_filters}Or: {len(host_names)}\n"

        query = (
            "GET hosts\n"
            "Columns: name alias labels custom_variable_names custom_variable_values\n" + filt
        )
        rows = await self._query(query)
        out: list[GeoHost] = []
        for r in rows:
            name = _row_str(r, 0)
            if not name:
                continue
            alias = _row_str(r, 1) or name
            coords = _resolve_host_coords(_row_dict(r, 2), _row_list(r, 3), _row_list(r, 4))
            if coords is not None:
                out.append(GeoHost(name=name, alias=alias, lat=coords[0], lng=coords[1]))
        return out

    async def get_graph_templates(self, host: str, service: str | None) -> list[GraphGroup]:
        try:
            if service:
                perf_data, check_command = await self.get_service_perf_and_cmd(host, service)
            else:
                perf_data, check_command = (await self.get_host_state(host)).perf_data or "", ""
            metrics = {label for label, _ in perf_parts(perf_data)}
            name_map = translate_metric_names(perf_data, check_command)
            return _match_graphs(metrics, name_map)
        except Exception as exc:
            logger.debug("Graph template lookup failed for %s/%s: %s", host, service, exc)
            return []

    async def get_metric_history(
        self,
        host: str,
        service: str | None,
        start: int,
        end: int,
    ) -> MetricHistoryResult:
        """Fetch metric history.

        Uses Checkmk Web API (webapi.py) when automation credentials are configured
        (Checkmk Raw / Nagios core). Falls back to Livestatus rrddata column otherwise
        (Checkmk Enterprise / CMC only).
        """
        # The REST path queries with the connection's automation credentials,
        # which see every object; only the viewer's AuthUser-scoped perf_data
        # lookup decides whether the object may be read at all (fail closed).
        try:
            visible = await self._visible_perf_and_cmd(host, service)
        except Exception as exc:
            logger.warning(
                "Metric history: perf_data lookup for %r/%r failed: %s", host, service, exc
            )
            return MetricHistoryResult()
        if visible is None:
            return MetricHistoryResult()
        perf_data, check_command = visible
        if self._cmk_base_and_auth() is not None:
            return await self._fetch_cmk_graph_history(host, service, perf_data, start, end)
        return await self._fetch_rrddata_history(
            host, service, perf_data, check_command, start, end
        )

    async def _visible_perf_and_cmd(self, host: str, service: str | None) -> tuple[str, str] | None:
        """(perf_data, check_command), or None when the object is outside the
        requesting user's monitoring scope."""
        if service:
            query = (
                f"GET services\n"
                f"Columns: perf_data check_command\n"
                f"Filter: host_name = {_ls_escape(host)}\n"
                f"Filter: description = {_ls_escape(service)}\n"
            )
        else:
            query = f"GET hosts\nColumns: perf_data\nFilter: name = {_ls_escape(host)}\n"
        rows = await self._query(query)
        if not rows:
            return None
        return _row_str(rows[0], 0), (_row_str(rows[0], 1) if service else "")

    async def _fetch_cmk_graph_history(
        self,
        host: str,
        service: str | None,
        perf_data: str,
        start: int,
        end: int,
    ) -> MetricHistoryResult:
        """Fetch metric history via Checkmk 2.x REST API (works with Nagios/Raw core)."""
        base_auth = self._cmk_base_and_auth()
        if base_auth is None:
            return MetricHistoryResult()
        base_url, auth_header = base_auth
        parts = base_url.rstrip("/").split("/")
        site = parts[-2] if len(parts) >= 2 and parts[-1] == "check_mk" else parts[-1]
        api_url = base_url + "/api/1.0/domain-types/metric/actions/get/invoke"

        metric_names = _perf_metric_names(perf_data)
        if not metric_names:
            metric_names = await self._get_cmk_metric_names(host, service, base_url, auth_header)
        if not metric_names:
            return MetricHistoryResult()

        start_dt = datetime.fromtimestamp(start, tz=UTC).isoformat()
        end_dt = datetime.fromtimestamp(end, tz=UTC).isoformat()

        series: dict[str, list[tuple[float, float, str]]] = {}
        titles: dict[str, str] = {}
        try:
            async with self._rest_client(base_url) as client:
                for metric_id in metric_names[:5]:
                    body = {
                        "time_range": {"start": start_dt, "end": end_dt},
                        "site": site,
                        "host_name": host,
                        "service_description": service or "",
                        "type": "single_metric",
                        "metric_id": metric_id,
                    }
                    try:
                        resp = await client.post(
                            api_url,
                            json=body,
                            headers={"Authorization": auth_header, "Accept": "application/json"},
                        )
                        if resp.status_code != 200:
                            logger.debug("CMK REST API %s: HTTP %s", metric_id, resp.status_code)
                            continue
                        data = resp.json()
                    except Exception as exc:
                        logger.debug("CMK REST API request failed for %s: %s", metric_id, exc)
                        continue

                    step = float(data.get("step", 60))
                    try:
                        ts_start = datetime.fromisoformat(
                            data.get("time_range", {}).get("start", "")
                        ).timestamp()
                    except Exception:
                        ts_start = float(start)

                    for metric in data.get("metrics", []):
                        unit_obj = metric.get("unit", {}) or {}
                        unit = unit_obj.get("symbol", "") or ""
                        points: list[tuple[float, float, str]] = [
                            (ts_start + i * step, float(v), unit)
                            for i, v in enumerate(metric.get("data_points", []))
                            if v is not None
                        ]
                        if points:
                            series[metric_id] = points
                            title = metric.get("title", "") or ""
                            if title:
                                titles[metric_id] = title
                            break
        except Exception as exc:
            logger.warning("CMK REST API metric history failed: %s", exc)
        return MetricHistoryResult(series=series, titles=titles)

    async def _get_cmk_metric_names(
        self,
        host: str,
        service: str | None,
        base_url: str,
        auth_header: str,
    ) -> list[str]:
        """Fallback: get metric names via Checkmk REST API service endpoint."""
        if not service:
            return []
        # 2.5 removed the GET flavour of /domain-types/service/collections/all
        # (deprecated since 2.4); the POST endpoint takes host_name and
        # columns in the JSON body.
        url = base_url + "/api/1.0/domain-types/service/collections/all"
        try:
            async with self._rest_client(base_url) as client:
                resp = await client.post(
                    url,
                    headers={
                        "Authorization": auth_header,
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                    json={"host_name": host, "columns": ["metrics", "description"]},
                )
                if resp.status_code != 200:
                    return []
                data = resp.json()
                for item in data.get("value", []):
                    ext = item.get("extensions", {})
                    if ext.get("description") == service:
                        metrics = ext.get("metrics", [])
                        return list(metrics) if metrics else []
                return []
        except Exception as exc:
            logger.warning("CMK REST API metric names fallback failed: %s", exc)
            return []

    async def _fetch_rrddata_history(
        self,
        host: str,
        service: str | None,
        perf_data: str,
        check_command: str,
        start: int,
        end: int,
    ) -> MetricHistoryResult:
        """Fetch metric history via Livestatus rrddata column (Checkmk Enterprise/CMC only)."""
        logger.debug("rrddata fetch: host=%r service=%r start=%d end=%d", host, service, start, end)

        metrics = _parse_metrics_from_perf(perf_data)
        if not metrics:
            logger.debug("rrddata: no metrics in perf_data for %r/%r", host, service)
            return MetricHistoryResult()

        # CMC/CEE rrddata column format:
        #   rrddata:m1:{metric}.average:{start}:{end}:{step}:{max_entries}
        # step=1 lets CMC pick the finest available RRD archive automatically.
        # max_entries caps the number of returned data points.
        window = end - start
        max_entries = min(max(window // 60, 60), 500)

        rrd_cols = " ".join(
            f"rrddata:m1:{_rrd_metric_id(m['label'])}.average:{start}:{end}:1:{max_entries}"
            for m in metrics
        )
        if service:
            query = (
                f"GET services\n"
                f"Columns: {rrd_cols}\n"
                f"Filter: host_name = {_ls_escape(host)}\n"
                f"Filter: description = {_ls_escape(service)}\n"
            )
        else:
            query = f"GET hosts\nColumns: {rrd_cols}\nFilter: name = {_ls_escape(host)}\n"

        try:
            rows = await self._query(query)
        except Exception as exc:
            logger.warning(
                "rrddata query failed for %r/%r (CMC/Enterprise required): %s",
                host,
                service,
                exc,
            )
            logger.debug("rrddata failed query was:\n%s", query)
            return MetricHistoryResult()

        if not rows or not rows[0]:
            logger.debug(
                "rrddata: empty result for %r/%r (no rrddata support or no data in range)",
                host,
                service,
            )
            return MetricHistoryResult()

        # CMC returns each rrddata column as a flat list:
        #   [actual_start, actual_end, actual_step, v0, v1, ..., vN]
        # A value of None means no RRD file / metric exists for this column.
        # Raw values + raw unit are returned as-is; the canonical scale and unit
        # are applied client-side from the metric registry (useMetricUnits), the
        # same path gadgets and line labels use — avoids a duplicate scale here.
        name_map = translate_metric_names(perf_data, check_command)
        series: dict[str, list[tuple[float, float, str]]] = {}
        titles: dict[str, str] = {}
        row = rows[0]
        for i, m in enumerate(metrics):
            if i >= len(row):
                continue
            rrd = row[i]
            if not rrd or not isinstance(rrd, list) or len(rrd) < 4:
                continue
            try:
                actual_start = float(rrd[0])
                actual_step = float(rrd[2])
                values = rrd[3:]
                label = m["label"]
                perf_unit = m["unit"]
                points: list[tuple[float, float, str]] = [
                    (actual_start + j * actual_step, float(v), perf_unit)
                    for j, v in enumerate(values)
                    if v is not None
                ]
                if points:
                    series[label] = points
                    titles[label] = _cmk_metric_title(name_map.get(label, label))
            except (IndexError, TypeError, ValueError) as exc:
                logger.debug("rrddata: failed to parse metric %r: %s, raw=%r", m["label"], exc, rrd)
                continue

        logger.debug("rrddata: returning %d metrics for %r/%r", len(series), host, service)
        return MetricHistoryResult(
            series=series,
            titles=titles,
            graphs=_match_graphs(set(series.keys()), name_map),
        )

    async def is_available(self) -> bool:
        # ``_query_raw`` now raises ``LivestatusProtocolError`` for empty /
        # unparseable wire responses, so a missing exception here genuinely
        # means the connection talked Livestatus end-to-end. The query
        # itself can return zero rows for an empty cluster — that's fine.
        try:
            await self._query("GET hosts\nColumns: name\nLimit: 1\n")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Checkmk BI (Business Intelligence) — REST API
    # ------------------------------------------------------------------

    def _cmk_base_and_auth(self) -> tuple[str, str] | None:
        """Normalised GUI base URL + Bearer header, or None without REST creds.

        A site-relative ``checkmk_url`` (``/<site>/check_mk``) is reachable via
        the local webserver, so it gets the ``http://127.0.0.1`` origin.
        """
        if not (self._checkmk_url and self._automation_user and self._automation_secret):
            return None
        if not credentialed_url_allowed(self._checkmk_url, self._host):
            if not self._unbound_credentials_logged:
                self._unbound_credentials_logged = True
                logger.warning(
                    "Not sending REST API credentials to Checkmk URL %r: it must be a path "
                    "on this site (/<site>/check_mk) or name the connection's host",
                    self._checkmk_url,
                )
            return None
        cmk_url = self._checkmk_url.rstrip("/")
        if cmk_url.startswith("/"):
            cmk_url = "http://127.0.0.1" + cmk_url
        return cmk_url, f"Bearer {self._automation_user} {self._automation_secret}"

    def _rest_client(self, base_url: str) -> httpx.AsyncClient:
        """A client for the Checkmk GUI at *base_url*.

        The own site is reached directly, past any proxy the environment names;
        another site through that proxy, as Checkmk's own calls to remote sites.
        """
        return httpx.AsyncClient(
            verify=self._rest_tls,
            timeout=self._timeout,
            trust_env=not is_loopback_host(normalize_host(urlsplit(base_url).hostname or "")),
        )

    @property
    def _rest_tls(self) -> ssl.SSLContext | bool:
        """The site's trusted certificate authorities on top of the system's."""
        if not self._verify_ssl:
            return False
        if not self._ss_ca_file:
            return True
        try:
            mtime = Path(self._ss_ca_file).stat().st_mtime_ns
        except OSError:
            return True
        return _trusted_cas(self._ss_ca_file, mtime)

    async def _cmk_rest(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        """Call a Checkmk REST endpoint and return parsed JSON; None on any failure."""
        base_auth = self._cmk_base_and_auth()
        if base_auth is None:
            return None
        base_url, auth = base_auth
        url = base_url + "/api/1.0" + path
        try:
            async with self._rest_client(base_url) as client:
                resp = await client.request(
                    method,
                    url,
                    json=json,
                    headers={"Authorization": auth, "Accept": "application/json"},
                )
                if resp.status_code != 200:
                    logger.debug("CMK REST %s %s: HTTP %s", method, path, resp.status_code)
                    return None
                data = resp.json()
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("CMK REST %s %s failed: %s", method, path, exc)
            return None

    async def get_aggregation_state(self, aggregation_id: str) -> ObjectState:
        states = await self.get_aggregations_states([aggregation_id])
        return states.get(
            aggregation_id, ObjectState(object_id="", type="aggregation", state="PENDING")
        )

    def _bi_query_sync(
        self,
        query: object,
        only_sites: object = None,
        fetch_full_data: bool = False,
    ) -> object:
        """Sync Livestatus query for cmk.bi's SitesCallback.

        Runs inside an ``asyncio.to_thread`` worker; uses the sync cmk client
        directly or spins up a fresh event loop to drive our async
        ``_query_raw``. ``AuthUser:`` is injected automatically via the
        ``_scope_ctx`` ContextVar set by ``with_monitoring_scope(...)``.

        Three pieces of compatibility shimming:
        - cmk.bi hardcodes ``Cache: reload`` in compiler.py + data_fetcher.py.
          Some Livestatus connections reject the header with HTTP 400 ("undefined
          request header") — strip it; it's only a perf hint, not correctness.
        - cmk.gui.bi.bi_manager wraps every query in ``sites.prepend_site()``,
          which prepends the site_id column to each row. cmk.bi consumers
          (compiler:309, data_fetcher:363/424) read ``row[0]`` as site_id and
          ``row[1]+`` as actual data — we replicate that here.
        - ``fetch_full_data`` marks BIStructureFetcher queries. cmk.gui runs
          those in the ``bi_fetch_full_data`` auth domain, which NEVER carries
          an AuthUser (sites.py only sets auth users for read/action/bi/ec) —
          the compiled host/service structure is site-global and persisted to
          ``tmp/check_mk/bi_cache``, which the Checkmk GUI shares. Letting a
          contact-scoped AuthUser leak in would persist a partial (or, for
          non-contact admins, empty) structure for EVERY consumer until the
          next core restart. Suppress the auth context for these queries.
        """
        from cmk.livestatus_client import LivestatusResponse

        lql = "\n".join(line for line in str(query).split("\n") if not line.startswith("Cache:"))

        auth_token = _scope_ctx.set(UNSCOPED) if fetch_full_data else None
        try:
            if self._sites:
                sites_filter: list[str] | None = None
                if isinstance(only_sites, list):
                    sites_filter = [str(s) for s in only_sites if s]
                return LivestatusResponse(self._run_multisite_sync(lql, only_sites=sites_filter))

            if self._use_cmk_client:
                # Already inside a worker thread — call the sync client directly,
                # no event-loop detour needed.
                rows = self._run_singlesite_sync(lql)
            else:
                loop = asyncio.new_event_loop()
                try:
                    rows = loop.run_until_complete(self._query_raw(lql))
                finally:
                    loop.close()
        finally:
            if auth_token is not None:
                _scope_ctx.reset(auth_token)
        site_id = _default_site_id()
        return LivestatusResponse([[site_id, *row] for row in rows])

    async def get_aggregations_states(self, aggregation_ids: list[str]) -> dict[str, ObjectState]:
        if not aggregation_ids:
            return {}

        # Site-mode: in-process cmk.bi (preferred — per-user permissions, no auth)
        if _cmk_integration.cmk_bi_available():
            site_id = _default_site_id()
            site_data = await asyncio.to_thread(
                _cmk_integration.cmk_bi_get_aggregations_states,
                self._bi_query_sync,
                site_id,
                aggregation_ids,
            )
            if site_data:
                return _aggregations_to_object_states(site_data, aggregation_ids)

        # Standalone-mode fallback: REST API with whatever auth the connection
        # connection has (typically Bearer with automation_user/secret).
        rest_data = await self._cmk_rest(
            "POST",
            "/domain-types/bi_aggregation/actions/aggregation_state/invoke",
            json={"filter_names": aggregation_ids},
        )
        if rest_data is None:
            return {
                aid: ObjectState(object_id="", type="aggregation", state="PENDING", stale=True)
                for aid in aggregation_ids
            }
        return _aggregations_to_object_states(rest_data.get("aggregations") or {}, aggregation_ids)

    async def list_aggregations(self) -> list[AggregationInfo]:

        # Contact-scoped callers get a per-user filtered list (branch titles
        # can be as sensitive as SETUP folder names), so the cache must be
        # keyed by the auth scope — one unscoped entry would leak across users.
        scope = _scope_ctx.get()
        now = time.time()
        cached = self._aggregations_cache.get(scope)
        if cached is not None and now - cached[0] < 60.0:
            return cached[1]
        # Drop expired entries so the per-user keying can't grow unbounded
        # over a long-running daemon's lifetime.
        self._aggregations_cache = {
            k: v for k, v in self._aggregations_cache.items() if now - v[0] < 60.0
        }

        # Site-mode: in-process cmk.bi
        if _cmk_integration.cmk_bi_available():
            site_id = _default_site_id()
            entries = await asyncio.to_thread(
                _cmk_integration.cmk_bi_list_aggregations,
                self._bi_query_sync,
                site_id,
                scope.restricted,
            )
            if entries:
                result = [
                    AggregationInfo(id=e["id"], title=e["title"], pack_id=e["pack_id"])
                    for e in entries
                ]
                self._aggregations_cache[scope] = (now, result)
                return result

        # Standalone-mode fallback: REST API
        data = await self._cmk_rest("GET", "/domain-types/bi_pack/collections/all")
        if data is None:
            return cached[1] if cached is not None else []

        result_rest: list[AggregationInfo] = []
        packs = data.get("value")
        for pack in packs if isinstance(packs, list) else []:
            if not isinstance(pack, dict):
                continue
            pack_id = str(pack.get("id", "") or "")
            members_raw = pack.get("members")
            members = members_raw.get("aggregations") if isinstance(members_raw, dict) else None
            aggrs = members.get("value") if isinstance(members, dict) else None
            for aggr in aggrs if isinstance(aggrs, list) else []:
                if not isinstance(aggr, dict):
                    continue
                aid = str(aggr.get("id", "") or "")
                if not aid:
                    continue
                title = str(aggr.get("title", "") or aid)
                result_rest.append(AggregationInfo(id=aid, title=title, pack_id=pack_id))

        self._aggregations_cache[scope] = (now, result_rest)
        return result_rest

    async def get_aggregation_tree(
        self, aggregation_id: str, max_depth: int
    ) -> AggregationNode | None:
        if not aggregation_id:
            return None
        max_depth = max(0, min(max_depth, 10))

        if _cmk_integration.cmk_bi_available():
            site_id = _default_site_id()
            tree = await asyncio.to_thread(
                _cmk_integration.cmk_bi_get_aggregation_tree,
                self._bi_query_sync,
                site_id,
                aggregation_id,
                max_depth,
                _scope_ctx.get().restricted,
            )
            if tree is not None:
                return AggregationNode.model_validate(tree)

        # Standalone-mode fallback: ajax_fetch_aggregation_data GUI page.
        # Bearer-auth-capable since CMK 2.4; older versions silently return None.
        ajax = await self._cmk_gui_get(
            "/ajax_fetch_aggregation_data.py",
            params={"aggregations": json.dumps([aggregation_id])},
        )
        if not isinstance(ajax, dict):
            return None
        node_config = ajax.get("node_config")
        hierarchy = node_config.get("hierarchy") if isinstance(node_config, dict) else None
        if not isinstance(hierarchy, dict):
            return None
        return _hierarchy_to_node(hierarchy, depth=0, max_depth=max_depth)

    async def _cmk_gui_get(
        self, path: str, *, params: dict[str, str] | None = None
    ) -> object | None:
        """GET a Checkmk GUI ajax page with the configured Bearer auth.

        ``self._checkmk_url`` is the GUI base (e.g. ``/<site>/check_mk``) so the
        page lives at ``{cmk_url}{path}``. Returns parsed JSON or None.
        """
        base_auth = self._cmk_base_and_auth()
        if base_auth is None:
            return None
        cmk_url, auth = base_auth
        url = cmk_url + path
        try:
            async with self._rest_client(cmk_url) as client:
                resp = await client.get(
                    url,
                    params=params,
                    headers={"Authorization": auth, "Accept": "application/json"},
                )
                if resp.status_code != 200:
                    logger.debug("CMK GUI GET %s: HTTP %s", path, resp.status_code)
                    return None
                data: object = resp.json()
                return data
        except Exception as exc:
            logger.debug("CMK GUI GET %s failed: %s", path, exc)
            return None

    # ------------------------------------------------------------------
    # Batch query methods
    # ------------------------------------------------------------------

    async def get_hosts_states(
        self, hostnames: list[str], only_hard: bool = False
    ) -> dict[str, ObjectState]:
        if not hostnames:
            return {}
        state_col = "last_hard_state" if only_hard else "state"
        filters = "".join(f"Filter: name = {_ls_escape(h)}\n" for h in hostnames)
        if len(hostnames) > 1:
            filters += f"Or: {len(hostnames)}\n"
        tagged = await self._query_with_site(
            f"GET hosts\n"
            f"Columns: name {state_col} plugin_output perf_data acknowledged "
            f"scheduled_downtime_depth {_HOST_EXTRA_COLS} {_HOST_LABEL_COLS}\n"
            f"{filters}"
        )
        return dict(
            _parse_host_state_row(r, site_id=_default_site_id(sid), with_labels=True)
            for sid, r in tagged
        )

    async def get_all_hosts_states(
        self, only_hard: bool = False, object_filter: str | None = None
    ) -> dict[str, ObjectState]:
        state_col = "last_hard_state" if only_hard else "state"
        tagged = await self._query_with_site(
            f"GET hosts\n"
            f"Columns: name {state_col} plugin_output perf_data acknowledged "
            f"scheduled_downtime_depth {_HOST_EXTRA_COLS}\n"
            f"{_object_filter_lines(object_filter)}"
        )
        return dict(_parse_host_state_row(r, site_id=_default_site_id(sid)) for sid, r in tagged)

    async def get_sites(self) -> list[dict[str, str]]:
        # Title format mirrors cmk.gui.user_sites.site_choices ("<id> - <alias>"
        # when an alias is set). A non-federated connection still offers its one
        # local site so the picker is never empty.
        if not self._sites:
            sid = _default_site_id()
            return [{"id": sid, "alias": sid}]
        out: list[dict[str, str]] = []
        for sid in self._sites:
            alias = self._sites[sid].get("alias")
            title = f"{sid} - {alias}" if alias else str(sid)
            out.append({"id": str(sid), "alias": title})
        return sorted(out, key=lambda s: s["alias"].lower())

    async def get_folder_tree(
        self, *, only_hard: bool = False, sites: list[str] | None = None
    ) -> FolderTreeData:
        # Host rows tagged with their WATO folder (from ``filename``) + a
        # service-count summary for worst-state bubbling. Real folder titles and
        # empty folders come from the ``.wato`` walk below (Phase 3).
        state_col = "last_hard_state" if only_hard else "state"
        tagged = await self._query_with_site(
            f"GET hosts\n"
            f"Columns: name filename {state_col} plugin_output acknowledged "
            f"scheduled_downtime_depth num_services_ok num_services_warn "
            f"num_services_crit num_services_unknown num_services_pending "
            f"is_flapping last_state_change\n"
        )
        site_filter = set(sites) if sites else None
        hosts: list[FolderTreeHostRow] = []
        rows_by_site: dict[str, list[FolderTreeHostRow]] = {}
        for sid, row in tagged:
            site = _default_site_id(sid)
            if site_filter is not None and site not in site_filter:
                continue
            host_row: FolderTreeHostRow = {
                "host_name": _row_str(row, 0),
                "folder_path": _folder_path_from_filename(_row_str(row, 1)),
                "state": _HOST_STATE_MAP.get(_row_int(row, 2), "UNKNOWN"),
                "output": _row_str(row, 3),
                "site_id": site,
                "acknowledged": _row_int(row, 4) > 0,
                "in_downtime": _row_int(row, 5) > 0,
                "services_summary": _services_summary_from_row(row, 6),
                "is_flapping": _row_int(row, 11) > 0,
                "last_state_change": _row_float_or_none(row, 12),
            }
            hosts.append(host_row)
            rows_by_site.setdefault(site, []).append(host_row)

        # Per-site trust (distributed): a federation site that stops answering
        # silently drops out of MultiSiteConnection results — its hosts would
        # vanish from the tree and the board would read "all green". Replay the
        # last successful fetch for dead sites instead, marked ``stale`` so the
        # UI greys them out. The cache is keyed by all a request's rows depend
        # on: a contact-scoped user must never see another user's host rows, nor
        # current states for hard ones; the site filter narrows the rows.
        dead_sites = self.dead_sites()
        cache_key = (_scope_ctx.get(), only_hard, tuple(sorted(sites)) if sites else None)
        now = time.monotonic()
        # Bound the per-scope cache: SSE groups are few, but REST calls from
        # rotating contact-scoped users would otherwise accumulate forever.
        # FIFO eviction via dict insertion order is plenty here.
        while len(self._ft_rows_cache) > 32 and cache_key not in self._ft_rows_cache:
            self._ft_rows_cache.pop(next(iter(self._ft_rows_cache)))
        site_cache = self._ft_rows_cache.setdefault(cache_key, {})
        for site, site_rows in rows_by_site.items():
            site_cache[site] = (now, site_rows)
        replayed_dead: list[str] = []
        for site in dead_sites:
            if site_filter is not None and site not in site_filter:
                continue
            replayed_dead.append(site)
            cached = site_cache.get(site)
            # Rows older than any refresh interval would show a long gone state.
            if cached is None or now - cached[0] > _FOLDER_TREE_REPLAY_FOR:
                continue
            for cached_row in cached[1]:
                hosts.append(cast("FolderTreeHostRow", {**cached_row, "stale": True}))
        # Scope the (otherwise unscoped) folder skeleton to what the requesting
        # user may *read* in SETUP, mirroring Checkmk folder permissions
        # (``wato.see_all_folders`` OR membership in a folder's contact groups).
        # This is deliberately NOT the monitoring scope: a see-all guest sees
        # every host yet must not see SETUP folder names outside their groups.
        # ``None`` scope = unrestricted (standalone). Empty folders the user
        # can't read are then pruned by the state service.
        folders = await _load_wato_folders()
        scope = _folder_scope_ctx.get()
        scoped: list[FolderInfo] = [
            cast(
                "FolderInfo",
                {**f, "permitted": scope is None or scope.permits(f.get("permitted_groups", []))},
            )
            for f in folders
        ]
        return FolderTreeData(folders=scoped, hosts=hosts, dead_sites=replayed_dead)

    async def get_all_services_states(
        self, only_hard: bool = False, object_filter: str | None = None
    ) -> dict[tuple[str, str], ObjectState]:
        state_col = "last_hard_state" if only_hard else "state"
        tagged = await self._query_with_site(
            f"GET services\n"
            f"Columns: host_name description {state_col} plugin_output perf_data "
            f"acknowledged scheduled_downtime_depth {_SVC_EXTRA_COLS}\n"
            f"{_object_filter_lines(object_filter)}"
        )
        return dict(_parse_service_state_row(r, site_id=_default_site_id(sid)) for sid, r in tagged)

    async def get_services_states(
        self, pairs: list[tuple[str, str]], only_hard: bool = False
    ) -> dict[tuple[str, str], ObjectState]:
        if not pairs:
            return {}
        state_col = "last_hard_state" if only_hard else "state"
        filter_lines = ""
        for host, svc in pairs:
            filter_lines += (
                f"Filter: host_name = {_ls_escape(host)}\n"
                f"Filter: description = {_ls_escape(svc)}\n"
                f"And: 2\n"
            )
        if len(pairs) > 1:
            filter_lines += f"Or: {len(pairs)}\n"
        tagged = await self._query_with_site(
            f"GET services\n"
            f"Columns: host_name description {state_col} plugin_output perf_data "
            f"acknowledged scheduled_downtime_depth {_SVC_EXTRA_COLS} {_SVC_LABEL_COLS}\n"
            f"{filter_lines}"
        )
        return dict(
            _parse_service_state_row(r, site_id=_default_site_id(sid), with_labels=True)
            for sid, r in tagged
        )

    # Above this host count we drop the per-host filter list and post-filter
    # in Python — mirrors cmk.gui.nodevis.topology._fetch_data: the core
    # spends more on filter evaluation than on returning all rows.
    _SERVICES_SUMMARY_FILTER_THRESHOLD = 500
    # Result cache TTL — slightly under the default refresh interval so a
    # second concurrent refresh of the same board (multi-tab, multi-user) can
    # hit the cache.
    _SERVICES_SUMMARY_CACHE_TTL = 4.0

    async def get_services_summary(self, hostnames: list[str]) -> dict[str, ServicesSummary]:
        """Return service-state counts per host.

        Reads the per-host ``num_services_{ok,warn,crit,unknown,pending}``
        columns straight from the ``hosts`` table — Livestatus core maintains
        them as O(1) counters, so this is a single round-trip regardless of
        host count and multisite-safe (each row is self-contained per host;
        sites merge by simple row concatenation).
        """
        if not hostnames:
            return {}

        cache_key = (_scope_ctx.get(), frozenset(hostnames))
        cached = self._services_summary_cache.get(cache_key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < self._SERVICES_SUMMARY_CACHE_TTL:
            return dict(cached[1])

        query_all = len(hostnames) > self._SERVICES_SUMMARY_FILTER_THRESHOLD
        if query_all:
            filters = ""
        else:
            filters = "".join(f"Filter: name = {_ls_escape(h)}\n" for h in hostnames)
            if len(hostnames) > 1:
                filters += f"Or: {len(hostnames)}\n"
        query = (
            "GET hosts\n"
            "Columns: name num_services_ok num_services_warn num_services_crit "
            "num_services_unknown num_services_pending\n"
            f"{filters}"
        )
        try:
            rows = await self._query(query)
        except Exception:
            logger.warning("services-summary query failed", exc_info=True)
            return {h: ServicesSummary() for h in hostnames}

        wanted = set(hostnames) if query_all else None
        merged: dict[str, ServicesSummary] = {h: ServicesSummary() for h in hostnames}
        for r in rows:
            name = _row_str(r, 0)
            if not name:
                continue
            if wanted is not None and name not in wanted:
                continue
            merged[name] = _services_summary_from_row(r, 1)

        for k in [
            k
            for k, (ts, _) in self._services_summary_cache.items()
            if now - ts >= self._SERVICES_SUMMARY_CACHE_TTL
        ]:
            self._services_summary_cache.pop(k, None)
        self._services_summary_cache[cache_key] = (now, merged)
        if len(self._services_summary_cache) > 32:
            oldest = next(iter(self._services_summary_cache))
            self._services_summary_cache.pop(oldest, None)
        return dict(merged)

    async def get_hosts_services_batch(self, hostnames: list[str]) -> dict[str, list[ServiceRow]]:
        if not hostnames:
            return {}
        chunk_size = settings.flow_board_bulk_service_chunk_size

        async def _query_chunk(hosts: list[str]) -> list[LivestatusRow]:
            filters = "".join(f"Filter: host_name = {_ls_escape(h)}\n" for h in hosts)
            if len(hosts) > 1:
                filters += f"Or: {len(hosts)}\n"
            return await self._query(
                "GET services\n"
                "Columns: host_name description state plugin_output "
                "acknowledged scheduled_downtime_depth notifications_enabled "
                "last_state_change last_check next_check\n" + filters
            )

        async def _bounded_query_chunk(hosts: list[str]) -> list[LivestatusRow]:
            async with self._bulk_chunk_semaphore:
                return await _query_chunk(hosts)

        # Split top-K into smaller parallel queries: one slow host stalls only
        # its own chunk. The semaphore caps in-flight chunks so high host counts
        # (e.g. 500-host top-K → 100 chunks) don't exhaust the livestatus
        # listen backlog. ``return_exceptions=True`` lets a single failed chunk
        # degrade gracefully (those hosts get an empty service list) instead of
        # killing the whole topology broadcast.
        chunks = [hostnames[i : i + chunk_size] for i in range(0, len(hostnames), chunk_size)]
        chunk_results = await asyncio.gather(
            *(_bounded_query_chunk(c) for c in chunks),
            return_exceptions=True,
        )

        results: dict[str, list[ServiceRow]] = {h: [] for h in hostnames}
        for rows in chunk_results:
            if isinstance(rows, BaseException):
                logger.warning("services chunk failed", exc_info=rows)
                continue
            for r in rows:
                results[_row_str(r, 0)].append(
                    ServiceRow(
                        name=_row_str(r, 1),
                        state=_SERVICE_STATE_MAP.get(_row_int(r, 2), "UNKNOWN"),
                        output=_row_str(r, 3),
                        acknowledged=bool(_row_int(r, 4)),
                        in_downtime=_row_int(r, 5) > 0,
                        notifications_enabled=bool(_row_int(r, 6)),
                        last_state_change=_row_float_or_none(r, 7),
                        last_check=_row_float_or_none(r, 8),
                        next_check=_row_float_or_none(r, 9),
                    )
                )
        return results

    # ------------------------------------------------------------------
    # Low-level socket communication
    # ------------------------------------------------------------------

    async def _query(self, query: str) -> list[LivestatusRow]:
        """Run a Livestatus query, stripping the federated site_id prefix."""
        return [row for _, row in await self._query_with_site(query)]

    async def _query_with_site(self, query: str) -> list[tuple[str | None, LivestatusRow]]:
        """Run a query and return ``(site_id, row)`` tuples.

        Single-site connections yield ``site_id=None`` so callers can remain
        connection-agnostic.
        """
        if self._sites:
            rows = await asyncio.wait_for(
                asyncio.to_thread(self._run_multisite_sync, query),
                timeout=settings.connection_query_timeout,
            )
            return [
                (str(row[0]) if row and isinstance(row[0], str) else None, row[1:]) for row in rows
            ]
        if self._use_cmk_client:
            async with self._semaphore:
                rows = await asyncio.wait_for(
                    asyncio.to_thread(self._run_singlesite_sync, query),
                    timeout=settings.connection_query_timeout,
                )
            return [(None, r) for r in rows]
        async with self._semaphore:
            rows = await asyncio.wait_for(
                self._query_raw(query),
                timeout=settings.connection_query_timeout,
            )
        return [(None, r) for r in rows]

    async def send_command(self, command: str, site_id: str | None = None) -> None:
        """Send a Livestatus external command to the configured site.

        ``command`` is the bare command body — e.g.
        ``"SCHEDULE_FORCED_SVC_CHECK;hostname;service;1700000000"`` — *without*
        the ``COMMAND [<timestamp>]`` framing. SingleSiteConnection.command
        and the federated MultiSiteConnection both add the ``COMMAND``
        prefix and timestamp themselves, so the bare body is the right
        contract.

        The Checkmk REST API does not expose host/service action verbs like
        ``reschedule-active-checks`` or ``disable-notifications`` (no version
        between 2.3 and 2.6 carries these endpoints), so anything that the
        DetailDrawer would normally call out to CMK REST for has to be
        relayed through livestatus' command pipe instead. Federated sites
        get the request routed via ``MultiSiteConnection.command``;
        single-socket connections write the line straight to the unix
        socket — no response is expected from a COMMAND, livestatus just
        queues it.
        """
        if self._sites:
            await asyncio.to_thread(self._run_multisite_command, command, site_id)
            return
        if self._use_cmk_client:
            await asyncio.to_thread(self._run_singlesite_command, command)
            return
        # Single-socket path: livestatus expects ``COMMAND [<ts>] <body>``.
        ts = int(time.time())
        full = f"COMMAND [{ts}] {command}"
        _reader, writer = await self._open_connection()
        try:
            writer.write((full + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def _make_singlesite_connection(self) -> SingleSiteConnection:
        """Fresh connection per call — mirrors ``_query_raw``'s model so no
        socket is ever shared across worker threads."""
        from cmk.livestatus_client import SingleSiteConnection

        conn = SingleSiteConnection(
            self._ss_socketurl,
            tls=self._ssl_ctx is not None,
            verify=self._tls_verify,
            ca_file_path=self._ss_ca_file,
        )
        # ceil, not int(): set_timeout takes whole seconds and
        # socket.settimeout(0) would mean non-blocking, not "0.5s".
        conn.set_timeout(max(1, math.ceil(self._timeout)))
        return conn

    def _run_singlesite_sync(self, lql: str) -> list[LivestatusRow]:
        """Sync single-site query via Checkmks ``SingleSiteConnection``.

        Must run in a worker thread (``asyncio.to_thread``); the client is
        sync. The client adds OutputFormat/ResponseHeader framing itself, so
        *lql* is the bare query — same contract as ``_run_multisite_sync``.
        """
        scope = _scope_ctx.get()
        if scope.sites is not None:
            self._settle_socket_site_sync()
        if self._own_site_out_of_scope(scope):
            return []
        headers = _auth_user_header(scope.auth_user)
        conn = self._make_singlesite_connection()
        try:
            return list(conn.query(_lql_to_query(lql), add_headers=headers))
        finally:
            # The client sends ``KeepAlive: on`` and only disconnects on
            # query errors — close explicitly instead of relying on GC.
            conn.disconnect()

    def _run_singlesite_command(self, command_body: str) -> None:
        """Send an external command via ``SingleSiteConnection.command``.

        The client adds the ``COMMAND [<timestamp>]`` framing itself — bare
        body in, same contract as the multisite path.
        """
        conn = self._make_singlesite_connection()
        try:
            conn.command(command_body)
        finally:
            conn.disconnect()

    # MultiSiteConnection marks unreachable sites dead at CONNECT time and
    # never retries them for its lifetime (cmk.gui sidesteps this by building
    # a fresh connection per request). With our cached MC a dead federation
    # site would stay dead until the daemon restarts — rebuild periodically
    # while anything is dead so recovered sites come back. Trade-off: the
    # rebuild happens under _mc_lock, so a SYN-blackholed site (machine gone,
    # not just process down) can stall concurrent queries for one connect
    # timeout every retry interval — still far less often than cmk.gui's
    # connect-per-request.
    _MC_DEAD_RETRY_SECONDS = 30.0

    def _mc_needs_rebuild(self, current_mtime: float) -> bool:
        if self._mc is None or current_mtime != self._mc_mtime:
            return True
        return bool(
            self._mc_dead and time.monotonic() - self._mc_built_at > self._MC_DEAD_RETRY_SECONDS
        )

    def _run_multisite_command(self, command_body: str, site_id: str | None) -> None:
        """Send a Livestatus external command via MultiSiteConnection.

        Parallel to ``_run_multisite_sync`` but uses ``mc.command()`` —
        which adds the ``COMMAND [<timestamp>]`` framing internally, so
        we pass the bare command body. Sync; must run in a worker thread.
        """
        from cmk.livestatus_client import MultiSiteConnection, SiteConfigurations

        if not self._sites:
            return
        with self._mc_lock:
            current_mtime = _cmk_sites.sites_mk_mtime()
            if self._mc_needs_rebuild(current_mtime):
                self._sites = _cmk_sites.load_sites()
                if not self._sites:
                    self._mc = None
                    self._mc_mtime = current_mtime
                    self._mc_dead = set()
                    return
                if self._mc is not None:
                    with contextlib.suppress(Exception):
                        self._mc.disconnect()
                self._mc = MultiSiteConnection(sites=SiteConfigurations(self._sites))
                self._mc.set_prepend_site(True)
                self._mc_mtime = current_mtime
                self._mc_built_at = time.monotonic()
            # `MultiSiteConnection.command` requires a real configured
            # sitename — "local" only matches when the literal site is
            # named "local". In OMD the site name comes from $OMD_SITE
            # (RTEST25C etc.).
            target = _default_site_id(site_id)
            mc = self._mc
            assert mc is not None  # rebuilt above when missing
            mc.command(command_body, target)

    def _run_multisite_sync(
        self, lql: str, only_sites: list[str] | None = None
    ) -> list[list[object]]:
        """Sync federated query via Checkmks ``MultiSiteConnection``.

        Must run in a worker thread (``asyncio.to_thread``); ``MultiSiteConnection``
        is sync. ``AuthUser:`` is sent per-query so the cached connection isn't
        mutated across concurrent users.
        """
        from cmk.livestatus_client import MultiSiteConnection, SiteConfigurations

        if not self._sites:
            return []

        with self._mc_lock:
            current_mtime = _cmk_sites.sites_mk_mtime()
            if self._mc_needs_rebuild(current_mtime):
                if self._mc is not None and current_mtime != self._mc_mtime:
                    logger.info("sites.mk changed — reloading enabled sites")
                self._sites = _cmk_sites.load_sites()
                if not self._sites:
                    self._mc = None
                    self._mc_mtime = current_mtime
                    self._mc_dead = set()
                    return []
                if self._mc is not None:
                    # Close the superseded connection's sockets — dead-retry
                    # rebuilds every 30s would otherwise leak FDs until GC.
                    with contextlib.suppress(Exception):
                        self._mc.disconnect()
                self._mc = MultiSiteConnection(sites=SiteConfigurations(self._sites))
                self._mc.set_prepend_site(True)
                self._mc_mtime = current_mtime
                self._mc_built_at = time.monotonic()
                # Deliberately NOT clearing _mc_dead here: a still-dead site
                # must stay marked until the post-query dead_sites() refresh,
                # or its stale foldertree leaves would flicker out for a tick.
            mc = self._mc
            assert mc is not None  # rebuilt above when missing

            scope = _scope_ctx.get()
            headers = _auth_user_header(scope.auth_user)
            if scope.sites is not None:
                wanted = self._sites if only_sites is None else only_sites
                only_sites = [s for s in wanted if s in scope.sites]
                if not only_sites:
                    return []

            mc.set_only_sites(only_sites)
            try:
                rows = mc.query(lql, add_headers=headers)
            finally:
                mc.set_only_sites(None)

            self._log_dead_site_transitions(mc.dead_sites())
            return list(rows)

    def _settle_socket_site_sync(self) -> None:
        """Resolve the site of a TCP socket by name; blocks, so off the loop."""
        if not self._socket_site_unsettled:
            return
        self._socket_site = _cmk_sites.site_at(self._host or "", self._port)
        self._socket_site_unsettled = False
        if self._socket_site is None:
            logger.warning(
                "Livestatus %s:%s is no site of this Checkmk (sites.mk); users with "
                "restricted monitored sites get no data through it",
                self._host,
                self._port,
            )

    async def _settle_socket_site(self) -> None:
        if self._socket_site_unsettled and _scope_ctx.get().sites is not None:
            await asyncio.to_thread(self._settle_socket_site_sync)

    def _own_site_out_of_scope(self, scope: MonitoringScope) -> bool:
        """Whether the site of an unfederated connection is outside the user's sites.

        The own socket serves only the own site, a TCP socket the site sites.mk
        names for its address. Of any other socket the site is unknown, so a
        user kept to some sites gets nothing from it.
        """
        if scope.sites is None:
            return False
        site = _default_site_id() if self._local_socket else self._socket_site
        return site is None or site not in scope.sites

    def site_in_scope(self, site_id: str | None) -> bool:
        """Whether *site_id* (None: the own site) is one the current scope may see."""
        scope = _scope_ctx.get()
        if scope.sites is None:
            return True
        if not self._sites:
            return not self._own_site_out_of_scope(scope)
        return _default_site_id(site_id) in scope.sites

    def dead_sites(self) -> list[str]:
        """The dead sites of the federation the current scope may see."""
        if not self._sites:
            return []
        allowed = _scope_ctx.get().sites
        return sorted(self._mc_dead if allowed is None else self._mc_dead & allowed)

    def _log_dead_site_transitions(self, dead: Mapping[str, Mapping[str, object]]) -> None:
        """Log only when a site enters or leaves the dead set, not every query."""
        current = set(dead)
        for sid in current - self._mc_dead:
            logger.warning("Livestatus site %s dead: %s", sid, dead[sid].get("exception"))
        for sid in self._mc_dead - current:
            logger.info("Livestatus site %s recovered", sid)
        self._mc_dead = current

    def _build_ssl_context(self) -> ssl.SSLContext:
        """Build the SSLContext for TLS-wrapped Livestatus TCP connections.

        ``tls_verify`` flips both peer-cert validation and hostname matching:
        OMD's stunnel ships a self-signed per-site CA, so verify-on without
        a manually pre-trusted CA bundle would always fail. The default
        (off) follows the same pragmatic choice as ``icinga2_verify_ssl``.
        """
        ctx = ssl.create_default_context()
        if not self._tls_verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        ca_file = _site_ca_file()
        if ca_file:
            with contextlib.suppress(OSError, ssl.SSLError):
                ctx.load_verify_locations(ca_file)
        return ctx

    async def _open_connection(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open a TCP/Unix connection to livestatus, retrying on transient EAGAIN.

        High-fanout flow-board fetches (top-K with hundreds of hosts) burst many
        concurrent connects which can momentarily exhaust the unix-socket
        listen backlog. The kernel surfaces this as
        ``BlockingIOError: [Errno 11] Resource temporarily unavailable``.
        Short jittered backoff resolves it without hammering further; the cap
        keeps total latency bounded so a genuinely-down livestatus still fails
        the per-query timeout.
        """
        attempts = 4
        for i in range(attempts):
            try:
                if self._host:
                    return await asyncio.wait_for(
                        asyncio.open_connection(
                            self._host,
                            self._port,
                            ssl=self._ssl_ctx,
                            server_hostname=self._host if self._ssl_ctx else None,
                        ),
                        timeout=self._timeout,
                    )
                return await asyncio.wait_for(
                    asyncio.open_unix_connection(self._socket_path),
                    timeout=self._timeout,
                )
            except (BlockingIOError, ConnectionResetError, ConnectionRefusedError):
                if i == attempts - 1:
                    raise
                await asyncio.sleep(0.05 + random.random() * 0.1)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _query_raw(self, query: str) -> list[LivestatusRow]:
        await self._settle_socket_site()
        scope = _scope_ctx.get()
        if self._own_site_out_of_scope(scope):
            return []
        lql = query.rstrip("\n") + "\nOutputFormat: json\nResponseHeader: fixed16\n"
        lql += _auth_user_header(scope.auth_user)
        lql += "\n"

        reader, writer = await self._open_connection()

        # asyncio.shield() prevents a second CancelledError from aborting
        # wait_closed() when the caller cancels this coroutine mid-cleanup.
        try:
            writer.write(lql.encode())
            await writer.drain()

            # Fixed-16 response header: "200          42\n". An empty read
            # means the peer closed before sending any response — typically
            # a TLS-wrapped listener rejecting our plain LQL. Surface as a
            # protocol error so callers don't mistake it for "0 rows".
            header = await asyncio.wait_for(reader.read(16), timeout=self._timeout)
            if not header:
                raise LivestatusProtocolError(
                    "Livestatus closed connection before sending a response header "
                    "(TLS mismatch or remote shutdown?)"
                )
            status: int
            length: int
            try:
                status = int(header[:3])
                length = int(header[4:15].strip())
            except ValueError as exc:
                # Garbage in the first 16 bytes is the standard symptom of a
                # plain-TCP probe against a TLS-wrapped listener.
                raise LivestatusProtocolError(
                    f"Livestatus returned unparseable response header {header!r}"
                ) from exc

            body = b""
            while len(body) < length:
                chunk = await asyncio.wait_for(
                    reader.read(length - len(body)), timeout=self._timeout
                )
                if not chunk:
                    break
                body += chunk

            if status != 200:
                # Body carries the human-readable error from livestatus
                # (bad filter, unknown column, …). Surface it instead of
                # silently returning [] so the caller sees the cause.
                raise LivestatusProtocolError(
                    f"Livestatus error {status}: {body.decode(errors='replace')}"
                )

            text = body.decode("utf-8").strip()
            if not text:
                return []
            parsed: list[LivestatusRow] = json.loads(text)
            return parsed
        finally:
            writer.close()
            try:
                await asyncio.shield(writer.wait_closed())
            except Exception:
                pass
