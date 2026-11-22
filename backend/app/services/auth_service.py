"""Authentication business logic — stdlib sqlite3, no ORM."""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac as _hmac
import logging
import pathlib
import re
import secrets
import sqlite3
import time
from typing import Any

import bcrypt as _bcrypt

from app.core import _jwt
from app.core.config import settings
from app.core.database import _connect
from app.core.security import (
    create_access_token,
    create_refresh_token,
    hash_password,
    verify_password,
)
from app.integrations import checkmk as cmk_integration
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.schemas.auth import TokenResponse
from app.schemas.user import UserCreate

logger = logging.getLogger(__name__)


def _hmac_sha256_hex(secret: bytes, msg: bytes) -> str:
    return _hmac.new(key=secret, msg=msg, digestmod=hashlib.sha256).digest().hex()


# Checkmk usernames: letters, digits, @, dot, hyphen, underscore.
# Validated before use in filesystem paths to prevent path traversal.
_USERNAME_RE = re.compile(r"[a-zA-Z0-9@._-]+")
_SUPPORTED_LANGUAGES = {"en", "de"}

# Timing dummy: derived deterministically from SECRET_KEY so every worker uses
# the *same* pre-image and bcrypt-verify cost matches a real user's path.
_DUMMY_HASH: str = hash_password(
    hashlib.sha256(f"orbvis-dummy|{settings.secret_key}".encode()).hexdigest()
)

_USER_COLS = "user_id, name, password, is_active, is_admin, must_change_password, theme, language"


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        user_id=row["user_id"],
        name=row["name"],
        password=row["password"],
        is_active=bool(row["is_active"]),
        is_admin=bool(row["is_admin"]),
        must_change_password=bool(row["must_change_password"]),
        theme=row["theme"],
        language=row["language"],
    )


def _load_roles_for_user(conn: sqlite3.Connection, user_id: int) -> list[Role]:
    role_rows = conn.execute(
        """
        SELECT r.role_id, r.name
        FROM roles r
        JOIN users2roles u2r ON u2r.role_id = r.role_id
        WHERE u2r.user_id = ?
        """,
        (user_id,),
    ).fetchall()
    if not role_rows:
        return []
    roles = {r["role_id"]: Role(role_id=r["role_id"], name=r["name"]) for r in role_rows}
    placeholders = ",".join(["?"] * len(roles))
    perm_rows = conn.execute(
        f"""
        SELECT p.perm_id, p.mod, p.act, p.obj, r2p.role_id
        FROM permissions p
        JOIN roles2perms r2p ON r2p.perm_id = p.perm_id
        WHERE r2p.role_id IN ({placeholders})
        """,  # nosec B608 — placeholders are "?" markers, not user input
        tuple(roles.keys()),
    ).fetchall()
    for row in perm_rows:
        roles[row["role_id"]].permissions.append(
            Permission(perm_id=row["perm_id"], mod=row["mod"], act=row["act"], obj=row["obj"])
        )
    return list(roles.values())


def _fetch_user(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> User | None:
    # `where` is hand-written by the caller (not user input); the f-string is
    # safe and the placeholders bind real parameters.
    row = conn.execute(
        f"SELECT {_USER_COLS} FROM users WHERE {where}",  # nosec B608
        params,
    ).fetchone()
    if row is None:
        return None
    user = _row_to_user(row)
    user.roles = _load_roles_for_user(conn, user.user_id)
    return user


def find_active_user(user_id: int) -> User | None:
    """The active user *user_id*, read on a connection of its own (outside a request)."""
    conn = _connect()
    try:
        user = _fetch_user(conn, "user_id = ?", (user_id,))
    finally:
        conn.close()
    return user if user is not None and user.is_active else None


def list_users_sync(conn: sqlite3.Connection) -> list[User]:
    """All users with roles, ordered by id — single home for row hydration."""
    # _USER_COLS is a fixed module constant, no user input reaches the f-string.
    rows = conn.execute(f"SELECT {_USER_COLS} FROM users ORDER BY user_id").fetchall()  # nosec B608
    users = []
    for row in rows:
        user = _row_to_user(row)
        user.roles = _load_roles_for_user(conn, user.user_id)
        users.append(user)
    return users


def get_cmk_language(username: str) -> str | None:
    """Return the CMK UI language for a user mapped to a supported OrbVis language.

    Returns a language code ('en', 'de', …) if the CMK language is supported,
    None if CMK is not configured or the language is unknown/unsupported.
    Fallback on the caller's side should be 'en'.
    """
    if not settings.checkmk_omd_root or not _USERNAME_RE.fullmatch(username):
        return None

    if cmk_integration.available:
        raw_value = cmk_integration.load_user(username).get("language")
        raw = raw_value if isinstance(raw_value, str) else None
    else:
        lang_file = (
            pathlib.Path(settings.checkmk_omd_root)
            / "var"
            / "check_mk"
            / "web"
            / username
            / "language.mk"
        )
        raw = lang_file.read_text().strip() if lang_file.is_file() else None
    if not raw:
        return None
    return raw if raw in _SUPPORTED_LANGUAGES else "en"


def get_cmk_theme(username: str) -> str | None:
    """Return the CMK theme for a user.

    Returns 'light', 'dark', or None when CMK_OMD_ROOT is not configured.
    """
    if not settings.checkmk_omd_root or not _USERNAME_RE.fullmatch(username):
        return None

    if cmk_integration.available:
        raw = cmk_integration.load_user(username).get("ui_theme")
    else:
        theme_file = (
            pathlib.Path(settings.checkmk_omd_root)
            / "var"
            / "check_mk"
            / "web"
            / username
            / "ui_theme.mk"
        )
        raw = theme_file.read_text().strip() if theme_file.is_file() else None
    return "light" if raw == "facelift" else "dark"


def _verify_checkmk_cookie_hmac(cookie_value: str) -> tuple[pathlib.Path, str, str] | None:
    """Validate the HMAC of a Checkmk auth cookie.

    Cookie format: username:session_id:hmac_hex
    HMAC = HMAC-SHA256(auth_secret, b"username" + b"session_id" + b"serial").hex()

    Returns ``(omd_root, username, session_id)`` if the signature checks out,
    otherwise ``None``. The HMAC alone does *not* prove the session has finished
    every login step — callers must additionally inspect the session state.
    """
    omd_root = settings.checkmk_omd_root
    if not omd_root:
        logger.warning("SSO: CHECKMK_OMD_ROOT not set, skipping cookie validation")
        return None
    try:
        parts = cookie_value.split(":", 2)
        if len(parts) != 3:
            logger.warning("SSO: cookie has unexpected format (parts=%d)", len(parts))
            return None
        username, session_id, cookie_hash = parts

        # Validate username before using it in a filesystem path.
        # An attacker-controlled username with ".." could traverse outside OMD_ROOT.
        if not _USERNAME_RE.fullmatch(username):
            logger.warning("SSO: rejecting cookie with unsafe username: %r", username)
            return None

        root = pathlib.Path(omd_root)
        secret_path = root / "etc" / "auth.secret"
        if not secret_path.is_file():
            logger.warning("SSO: auth.secret not found at %s", secret_path)
            return None
        secret = secret_path.read_bytes()

        serial = _read_serial(root, username)

        msg_25 = f"{username}:{session_id}:{serial}".encode()
        msg_24 = f"{username}{session_id}{serial}".encode()
        if not (
            _hmac.compare_digest(_hmac_sha256_hex(secret, msg_25), cookie_hash)
            | _hmac.compare_digest(_hmac_sha256_hex(secret, msg_24), cookie_hash)
        ):
            logger.warning("SSO: HMAC mismatch for user %r (serial=%d)", username, serial)
            return None

        return root, username, session_id
    except Exception as e:
        logger.warning("SSO: cookie validation failed: %s", e)
        return None


def _read_serial(root: pathlib.Path, username: str) -> int:
    """The serial Checkmk raises to end every session of a user (password change)."""
    serial_path = root / "var" / "check_mk" / "web" / username / "serial.mk"
    if not serial_path.is_file():
        return 0
    try:
        return int(serial_path.read_text().strip())
    except (OSError, ValueError):
        logger.warning("SSO: could not parse serial from %s", serial_path)
        return -1


def validate_checkmk_session(cookie_value: str) -> tuple[str, str] | None:
    """Validate a Checkmk auth cookie and return its user and session id.

    The HMAC alone is *not* enough: Checkmk sets the cookie immediately after
    the password step, before WebAuthn/TOTP, so we additionally require that
    the persisted session has reached the fully-logged-in state.
    """
    verified = _verify_checkmk_cookie_hmac(cookie_value)
    if verified is None:
        return None
    root, username, session_id = verified
    if not _is_session_fully_authenticated(root, username, session_id):
        logger.warning(
            "SSO: rejecting cookie for %r — session %s has not completed 2FA / login",
            username,
            session_id[:8] + "…",
        )
        return None
    return username, session_id


# A token issued inside Checkmk carries what ties it to the Checkmk account
# under this claim: the user's serial, and the GUI session for an SSO login.
# ``None`` marks a user Checkmk does not know, who exists in OrbVis only.
CHECKMK_CLAIM = "cmk"
_ACCOUNT_RECHECK_SECONDS = 60.0
_REFUSAL_RECHECK_SECONDS = 5.0
_ACCOUNT_CACHE_LIMIT = 4096
_account_checks: dict[tuple[str, int | None, str | None], tuple[float, bool]] = {}


def checkmk_token_claims(username: str, session_id: str | None = None) -> dict[str, object]:
    """The claims that end a token of *username* with their Checkmk account or session."""
    if not settings.checkmk_omd_root:
        return {}
    root = pathlib.Path(settings.checkmk_omd_root)
    # A Checkmk session always belongs to a Checkmk user.
    if session_id is None and not (
        _USERNAME_RE.fullmatch(username) and _checkmk_user_exists(root, username)
    ):
        return {CHECKMK_CLAIM: None}
    binding: dict[str, object] = {"ser": _read_serial(root, username)}
    if session_id is not None:
        binding["sid"] = session_id
    return {CHECKMK_CLAIM: binding}


def carried_checkmk_claims(payload: dict[str, object]) -> dict[str, object]:
    """The Checkmk claims of a token, for the tokens issued in exchange for it."""
    return {CHECKMK_CLAIM: payload[CHECKMK_CLAIM]} if CHECKMK_CLAIM in payload else {}


def checkmk_claims_valid(username: str, payload: dict[str, object]) -> bool:
    """Whether the Checkmk account or session a token was issued for still stands.

    Checkmk ends a session on logout, a user on deletion or lock, and every
    session of a user when the password changes; a token must not outlive
    them. The answer is kept for a minute per session, as the files behind
    it are read on every request otherwise.
    """
    if not settings.checkmk_omd_root:
        return True
    if CHECKMK_CLAIM not in payload:
        return False
    binding = payload[CHECKMK_CLAIM]
    if binding is None:
        serial, session_id = None, None
    elif isinstance(binding, dict):
        serial, session_id = binding.get("ser"), binding.get("sid")
        if not isinstance(serial, int) or not isinstance(session_id, str | None):
            return False
    else:
        return False
    key = (username, serial, session_id)
    now = time.monotonic()
    cached = _account_checks.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]
    valid = _checkmk_account_stands(username, serial, session_id)
    if len(_account_checks) >= _ACCOUNT_CACHE_LIMIT:
        for stale in [k for k, (until, _v) in _account_checks.items() if until <= now]:
            del _account_checks[stale]
        if len(_account_checks) >= _ACCOUNT_CACHE_LIMIT:
            _account_checks.clear()
    # A refusal is kept only briefly: a file Checkmk was rewriting must not
    # lock the user out of the fresh login that follows.
    ttl = _ACCOUNT_RECHECK_SECONDS if valid else _REFUSAL_RECHECK_SECONDS
    _account_checks[key] = (now + ttl, valid)
    return valid


def _checkmk_account_stands(username: str, serial: int | None, session_id: str | None) -> bool:
    # A name Checkmk cannot hold is no Checkmk user, and must not reach a path.
    if not _USERNAME_RE.fullmatch(username):
        return serial is None
    root = pathlib.Path(settings.checkmk_omd_root)
    if not _checkmk_user_exists(root, username):
        return serial is None
    if serial is None or cmk_integration.user_profile(username).get("locked"):
        return False
    if _read_serial(root, username) != serial:
        return False
    return session_id is None or _is_session_fully_authenticated(root, username, session_id)


def _checkmk_user_exists(root: pathlib.Path, username: str) -> bool:
    """Mirror of Checkmk's ``user_exists``.

    Deleting a user keeps the cached profile and the sessions, and removes
    ``transids.mk`` and ``serial.mk`` only.
    """
    profile_dir = root / "var" / "check_mk" / "web" / username
    if (profile_dir / "transids.mk").exists() or (profile_dir / "serial.mk").exists():
        return True
    return _htpasswd_has(username)


def _htpasswd_has(username: str) -> bool:
    htpasswd = settings.checkmk_htpasswd
    if not htpasswd:
        return False
    try:
        lines = pathlib.Path(htpasswd).read_text().splitlines()
    except OSError:
        return False
    return any(line.split(":", 1)[0] == username for line in lines)


def checkmk_cookie_needs_two_factor(cookie_value: str) -> bool:
    """Whether a HMAC-valid cookie belongs to a session still awaiting its 2FA step.

    Lets the SSO endpoint tell "logged into Checkmk but second factor pending"
    apart from "no Checkmk session at all" — only the former should bounce the
    browser to Checkmk's ``user_login_two_factor.py`` challenge. Conservative:
    any parse/HMAC failure yields False.
    """
    verified = _verify_checkmk_cookie_hmac(cookie_value)
    if verified is None:
        return False
    root, username, session_id = verified
    return _session_needs_two_factor(root, username, session_id)


def _is_session_fully_authenticated(omd_root: pathlib.Path, username: str, session_id: str) -> bool:
    """Return True iff the CMK session has finished every login step.

    Mirrors the gate ``cmk.gui.wsgi.applications.utils.ensure_authentication``
    applies inside the GUI. The on-disk session-info layout differs between
    Checkmk versions — 2.3/2.4 use the boolean fields ``logged_out`` and
    ``two_factor_completed``, 2.5+ collapsed both into a ``session_state``
    state machine where only ``"logged_in"`` is fully authenticated.

    Conservative on failure: if the session can't be located or parsed, we
    return False so an attacker can't ride a stale or evicted cookie.
    """
    info = _load_session_info(omd_root, username, session_id)
    if info is None:
        return False

    # CMK 2.5+: explicit state machine wins when present.
    state = info.get("session_state")
    if isinstance(state, str):
        return state == "logged_in"

    # CMK 2.3/2.4: boolean flags. Logged-out blocks first; 2FA gate only
    # applies when the user actually has 2FA credentials registered.
    if info.get("logged_out") is True:
        return False
    if _user_has_two_factor_configured(omd_root, username):
        return info.get("two_factor_completed") is True
    return True


def _session_needs_two_factor(omd_root: pathlib.Path, username: str, session_id: str) -> bool:
    """Return True iff the session passed the password step but still owes 2FA.

    Mirrors CMK's ``second_factor_auth_needed`` gate that triggers the redirect
    to ``user_login_two_factor.py`` (cmk.gui.login). Same on-disk version split
    as :func:`_is_session_fully_authenticated`: 2.5+ exposes an explicit state
    machine, 2.3/2.4 use boolean flags.
    """
    info = _load_session_info(omd_root, username, session_id)
    if info is None:
        return False

    state = info.get("session_state")
    if isinstance(state, str):
        return state == "second_factor_auth_needed"

    if info.get("logged_out") is True:
        return False
    if not _user_has_two_factor_configured(omd_root, username):
        return False
    return info.get("two_factor_completed") is not True


def _load_session_info(
    omd_root: pathlib.Path, username: str, session_id: str
) -> dict[str, Any] | None:
    """Parse ``var/check_mk/web/<user>/session_info.mk`` and pick one session.

    CMK writes the file with ``repr({k: asdict(v) for ...})`` in every
    supported version, so ``ast.literal_eval`` round-trips it safely.
    """
    path = omd_root / "var" / "check_mk" / "web" / username / "session_info.mk"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    try:
        sessions = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        logger.warning("SSO: could not parse %s", path)
        return None
    if not isinstance(sessions, dict):
        return None
    info = sessions.get(session_id)
    return info if isinstance(info, dict) else None


def _user_has_two_factor_configured(omd_root: pathlib.Path, username: str) -> bool:
    """Mirror of CMK's ``is_two_factor_login_enabled`` (2.3 – 2.6+).

    The credentials file holds a dict with ``webauthn_credentials`` and
    ``totp_credentials`` mappings; the user is 2FA-enabled iff either has at
    least one entry.
    """
    path = omd_root / "var" / "check_mk" / "web" / username / "two_factor_credentials.mk"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    if not raw:
        return False
    try:
        creds = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return False
    if not isinstance(creds, dict):
        return False
    return bool(creds.get("webauthn_credentials") or creds.get("totp_credentials"))


def user_has_two_factor_enabled(username: str) -> bool:
    """Whether the Checkmk user has a second factor (WebAuthn/TOTP) registered.

    Password-only form logins must be refused for these users: OrbVis cannot run
    Checkmk's WebAuthn/TOTP challenge itself, so a 2FA user has to enter through
    the SSO cookie path, which enforces the full Checkmk login state machine via
    :func:`_is_session_fully_authenticated`. Without this gate the form login is
    a 2FA bypass — the htpasswd fallback in :func:`authenticate_user` accepts a
    bare password regardless of registered factors.

    Returns False in standalone deployments where no OMD root is configured.
    """
    omd_root = settings.checkmk_omd_root
    if not omd_root or not _USERNAME_RE.fullmatch(username):
        return False
    return _user_has_two_factor_configured(pathlib.Path(omd_root), username)


def _crypt_verify(password: str, hashed: str) -> bool:
    """Verify a password against a crypt(3)-style hash (MD5/APR1/SHA-crypt).

    The ``crypt`` standard-library module was removed in Python 3.13 (PEP 594).
    If it is not available this function returns False and logs a warning so that
    bcrypt and SHA1 htpasswd entries continue to work unaffected.
    Mitigation: migrate htpasswd entries to bcrypt ($2y$) format.
    """
    try:
        import crypt
    except ImportError:
        logger.warning(
            "crypt module is unavailable (removed in Python 3.13+). "
            "MD5/APR1/SHA-crypt htpasswd entries cannot be verified. "
            "Migrate the htpasswd file to bcrypt ($2y$) format."
        )
        return False
    return crypt.crypt(password, hashed) == hashed


def _verify_htpasswd(username: str, password: str) -> bool:
    """Validate credentials against a Checkmk/Apache htpasswd file."""
    htpasswd_path = settings.checkmk_htpasswd
    if not htpasswd_path:
        return False
    p = pathlib.Path(htpasswd_path)
    if not p.is_file():
        return False
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":", 1)
            if len(parts) != 2 or parts[0] != username:
                continue
            hashed = parts[1]
            try:
                if hashed.startswith("{SHA}"):
                    digest = base64.b64encode(
                        hashlib.sha1(password.encode(), usedforsecurity=False).digest()
                    ).decode()
                    return f"{{SHA}}{digest}" == hashed
                if hashed.startswith("$2y$") or hashed.startswith("$2b$"):
                    return _bcrypt.checkpw(
                        password.encode(), hashed.replace("$2y$", "$2b$").encode()
                    )
                return _crypt_verify(password, hashed)
            except Exception:
                return False
    except Exception as e:
        logger.warning("htpasswd check failed: %s", e)
    return False


async def authenticate_user(conn: sqlite3.Connection, username: str, password: str) -> User | None:
    """Return User if credentials are valid, else None.

    Checks orbvis DB first; falls back to Checkmk htpasswd if configured.

    Timing note: verify_password (bcrypt, ~100 ms) is always called – even when
    no DB user is found – to prevent response-timing attacks that enumerate
    valid usernames.
    """
    user = await asyncio.to_thread(_fetch_user, conn, "name = ?", (username,))

    if user is not None:
        if not user.is_active:
            # Still verify to maintain constant time, then reject.
            verify_password(password, user.password)
            return None
        if verify_password(password, user.password):
            return user
    else:
        verify_password(password, _DUMMY_HASH)

    # Checkmk htpasswd fallback
    if _verify_htpasswd(username, password):
        if user is None:
            user = await get_or_create_sso_user(conn, username)
        elif settings.checkmk_omd_root:
            is_admin = _is_checkmk_admin(username)
            if user.is_admin != is_admin:
                await asyncio.to_thread(_set_admin_flag, conn, user.user_id, is_admin)
                user.is_admin = is_admin
        return user

    return None


def _set_admin_flag(conn: sqlite3.Connection, user_id: int, is_admin: bool) -> None:
    conn.execute("UPDATE users SET is_admin = ? WHERE user_id = ?", (1 if is_admin else 0, user_id))


def create_tokens(user: User, claims: dict[str, object] | None = None) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(user.user_id, claims=claims),
        refresh_token=create_refresh_token(user.user_id, claims=claims),
    )


async def get_user_by_id(conn: sqlite3.Connection, user_id: int) -> User | None:
    return await asyncio.to_thread(_fetch_user, conn, "user_id = ?", (user_id,))


async def _authenticate_token(
    conn: sqlite3.Connection, token: str, allowed_types: tuple[str, ...]
) -> User | None:
    from app.core.security import decode_token, is_token_blocked

    try:
        payload = decode_token(token)
        if payload.get("type") not in allowed_types:
            return None
        user_id = int(str(payload["sub"]))
        jti = str(payload.get("jti", ""))
    except (_jwt.PyJWTError, KeyError, ValueError):
        return None

    if jti and is_token_blocked(jti):
        return None

    user = await get_user_by_id(conn, user_id)
    if user is None or not user.is_active:
        return None
    if not await asyncio.to_thread(checkmk_claims_valid, user.name, payload):
        return None
    return user


async def authenticate_bearer_token(conn: sqlite3.Connection, token: str) -> User | None:
    """Decode a bearer JWT, verify it's an active access token, load the user.

    Header-borne auth only accepts access tokens — a leaked stream ticket
    (URL-borne, may appear in proxy logs) must stay useless here.
    """
    return await _authenticate_token(conn, token, ("access",))


async def authenticate_url_token(conn: sqlite3.Connection, token: str) -> User | None:
    """Auth for URL-borne tokens (SSE handshake, tile proxy <img> fetches).

    Prefers the short-lived stream ticket (POST /auth/stream-ticket); regular
    access tokens stay accepted for older external callers, at the cost of a
    longer exposure window when proxies log the query string.
    """
    return await _authenticate_token(conn, token, ("stream", "access"))


def _is_checkmk_admin(username: str) -> bool:
    if not settings.checkmk_omd_root:
        logger.warning("CHECKMK_OMD_ROOT not set – cannot determine Checkmk role for %s", username)
        return False
    # load_user handles both the cmk.gui.userdb path and the users.mk fallback.
    roles = cmk_integration.load_user(username).get("roles", [])
    is_admin = isinstance(roles, list) and "admin" in roles
    logger.debug("Checkmk role check for %s: roles=%s is_admin=%s", username, roles, is_admin)
    return is_admin


def _insert_user_sync(
    conn: sqlite3.Connection,
    name: str,
    password: str,
    is_active: bool,
    is_admin: bool,
    must_change_password: bool = False,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO users (name, password, is_active, is_admin, must_change_password)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            name,
            password,
            1 if is_active else 0,
            1 if is_admin else 0,
            1 if must_change_password else 0,
        ),
    )
    user_id = cursor.lastrowid
    assert user_id is not None
    return user_id


async def get_or_create_sso_user(conn: sqlite3.Connection, username: str) -> User:
    is_admin = _is_checkmk_admin(username)

    user = await asyncio.to_thread(_fetch_user, conn, "name = ?", (username,))
    if user is not None:
        if user.is_admin != is_admin:
            await asyncio.to_thread(_set_admin_flag, conn, user.user_id, is_admin)
            user.is_admin = is_admin
        return user

    def _create() -> int:
        return _insert_user_sync(
            conn,
            name=username,
            password=hash_password(secrets.token_hex(32)),
            is_active=True,
            is_admin=is_admin,
        )

    user_id = await asyncio.to_thread(_create)
    logger.info("Created SSO user: %s (admin=%s)", username, is_admin)
    user = await get_user_by_id(conn, user_id)
    assert user is not None
    return user


async def create_user(conn: sqlite3.Connection, data: UserCreate) -> User:
    def _create() -> int:
        return _insert_user_sync(
            conn,
            name=data.name,
            password=hash_password(data.password),
            is_active=data.is_active,
            is_admin=data.is_admin,
            must_change_password=data.must_change_password,
        )

    user_id = await asyncio.to_thread(_create)
    user = await get_user_by_id(conn, user_id)
    assert user is not None
    return user
