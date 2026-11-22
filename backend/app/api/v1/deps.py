"""Shared FastAPI dependencies."""

from __future__ import annotations

import sqlite3
import time

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.connections.base import UNSCOPED, MonitoringScope
from app.core.config import settings
from app.core.database import get_db
from app.integrations import checkmk as cmk_integration
from app.models.user import User
from app.services.auth_service import authenticate_bearer_token

bearer = HTTPBearer()


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> User:
    user = await authenticate_bearer_token(db, credentials.credentials)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
        )
    return user


async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


def can_configure(user: User) -> bool:
    """True if the user may manage connections, images and global settings.

    In Checkmk deployments this honours the ``orbvis.configure`` permission so
    non-admin roles can be granted access. Standalone has no such permission, so
    it stays admin-only.
    """
    if settings.checkmk_omd_root:
        return user.is_admin or cmk_integration.check_configure_permission(user.name)
    return user.is_admin


def can_create_board(user: User) -> bool:
    """True if the user may create or delete boards.

    In Checkmk deployments this honours ``orbvis.edit_all`` (which grants board
    creation per the WATO declaration). Standalone falls back to the native
    ``map/edit`` RBAC permission.
    """
    if settings.checkmk_omd_root:
        return user.is_admin or cmk_integration.check_create_permission(user.name)
    return user_has_permission(user, "map", "edit", "*")


# Keep in sync with the verbs in connections.py and the CmkAction union in
# frontend/src/api/client.ts. "remove_downtime" is gate-only: the frontend
# routes it through the CMK REST downtime-delete endpoint, never host/service
# -action, so it is here purely so mayCommand() can show/hide the button.
COMMAND_ACTION_PERMISSIONS: dict[str, str] = {
    "acknowledge": "action.acknowledge",
    "remove_acknowledgement": "action.acknowledge",
    "force_check": "action.reschedule",
    "schedule_downtime": "action.downtimes",
    "remove_downtime": "action.downtimes",
    "add_comment": "action.addcomment",
    "enable_notifications": "action.notifications",
    "disable_notifications": "action.notifications",
    "enable_checks": "action.enablechecks",
    "disable_checks": "action.enablechecks",
}


def can_run_command(user: User, action: str) -> bool:
    """True if the user may run the given host/service command verb.

    Checkmk deployments honour the granular command permissions so any role with
    the right — not just admins — can issue commands. Standalone has no such
    permissions, so it stays admin-only.
    """
    perm = COMMAND_ACTION_PERMISSIONS.get(action)
    if perm is None:
        return False
    if settings.checkmk_omd_root:
        return user.is_admin or cmk_integration.check_checkmk_permission(user.name, perm)
    return user.is_admin


def allowed_command_actions(user: User) -> list[str]:
    return [verb for verb in COMMAND_ACTION_PERMISSIONS if can_run_command(user, verb)]


async def require_configure(current_user: User = Depends(get_current_user)) -> User:
    if not can_configure(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="OrbVis configuration access required"
        )
    return current_user


async def require_create_board(current_user: User = Depends(get_current_user)) -> User:
    if not can_create_board(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Board creation access required"
        )
    return current_user


async def require_connection_read(current_user: User = Depends(get_current_user)) -> User:
    """Read-only access to the connection list.

    Board creators need it to pick a connection when creating a board, so this
    admits ``can_create_board`` in addition to ``can_configure``. Mutating a
    connection still requires ``require_configure``.
    """
    if not (can_configure(current_user) or can_create_board(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="OrbVis configuration access required"
        )
    return current_user


def _check_board_permission(user: User, board_name: str, action: str) -> bool:
    if settings.checkmk_omd_root:
        return user.is_admin or cmk_integration.check_board_permission(
            user.name, board_name, action
        )
    return user_has_permission(user, "map", action, board_name)


def can_view_board(user: User, board_name: str) -> bool:
    return _check_board_permission(user, board_name, "view")


# Checkmk answers who may see what from files read per user; within a few
# seconds a user's polling requests and stream joins ask the same.
_SCOPE_RECHECK_SECONDS = 10.0
_SCOPE_CACHE_LIMIT = 4096
_scope_cache: dict[tuple[str, bool], tuple[float, MonitoringScope]] = {}


def resolve_monitoring_scope(username: str, is_admin: bool) -> MonitoringScope:
    """What the monitoring shows *username*, as the Checkmk GUI scopes it.

    Admins and users with ``general.see_all`` see the hosts and services of
    every contact; everyone sees only their monitored sites. Outside Checkmk
    there is neither, so nothing is scoped.
    """
    if not settings.checkmk_omd_root:
        return UNSCOPED
    now = time.monotonic()
    cached = _scope_cache.get((username, is_admin))
    if cached is not None and cached[0] > now:
        return cached[1]
    profile = cmk_integration.user_profile(username)
    see_all = is_admin or cmk_integration.profile_has_permission(profile, "general.see_all")
    scope = MonitoringScope(
        auth_user=None if see_all else username,
        # A profile that could not be read names no site, not every site.
        sites=cmk_integration.authorized_sites(profile) if profile or is_admin else frozenset(),
    )
    if not profile:
        # Asked again next time: the file may just have been rewritten.
        return scope
    if len(_scope_cache) >= _SCOPE_CACHE_LIMIT:
        _scope_cache.clear()
    _scope_cache[(username, is_admin)] = (now + _SCOPE_RECHECK_SECONDS, scope)
    return scope


def can_view_board_by_name(username: str, board_name: str) -> bool:
    """Permission check using only a username string (for background tasks).

    Applicable only when CHECKMK_OMD_ROOT is configured; non-CMK setups need a
    User object for OrbVis RBAC and return True here.
    """
    if settings.checkmk_omd_root:
        return cmk_integration.check_board_permission(username, board_name, "view")
    return True


def can_edit_board(user: User, board_name: str) -> bool:
    return _check_board_permission(user, board_name, "edit")


def user_has_permission(
    user: User, mod: str, act: str, obj: str, require_explicit: bool = False
) -> bool:
    """Return True if user has the requested permission.

    is_admin grants all permissions by default. Set require_explicit=True for
    sensitive operations (e.g. changing another user's password) where an
    explicit role assignment is required regardless of admin status.
    """
    if not require_explicit and user.is_admin:
        return True
    for role in user.roles:
        for perm in role.permissions:
            if perm.mod == mod and perm.act == act and perm.obj in ("*", obj):
                return True
    return False
