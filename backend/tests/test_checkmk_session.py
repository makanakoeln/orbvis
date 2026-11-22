"""A token issued inside Checkmk ends with the Checkmk session or account."""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.api.v1 import states as states_api
from app.connections.base import MonitoringScope
from app.core.security import blocklist_token, create_access_token, decode_token
from app.core.sse import Subscriber
from app.integrations import checkmk as cmk_integration
from app.integrations.checkmk import FolderScope
from app.models.user import User
from app.schemas.board import BoardConfig, FolderTreeView, StaticView
from app.services import auth_service, board_service


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", str(tmp_path))
    monkeypatch.setattr("app.core.config.settings.checkmk_site", "heute")
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "auth.secret").write_bytes(b"mysecret")
    profiles: dict[str, dict[str, object]] = {"alice": {"roles": ["user"]}}
    monkeypatch.setattr(cmk_integration, "user_profile", lambda name: profiles.get(name, {}))
    return tmp_path, profiles


def _session(root, username: str, session_id: str, state: str = "logged_in") -> str:
    user_dir = root / "var" / "check_mk" / "web" / username
    user_dir.mkdir(parents=True, exist_ok=True)
    if not (user_dir / "serial.mk").exists():
        (user_dir / "serial.mk").write_text("0")
    (user_dir / "session_info.mk").write_text(repr({session_id: {"session_state": state}}))
    serial = (user_dir / "serial.mk").read_text()
    digest = hmac.new(b"mysecret", f"{username}{session_id}{serial}".encode(), hashlib.sha256)
    return f"{username}:{session_id}:{digest.hexdigest()}"


async def _sso(client, cookie: str) -> dict[str, str]:
    response = await client.get("/api/v1/auth/sso", cookies={"auth_heute": cookie})
    assert response.status_code == 200
    return response.json()


async def _me(client, token: str) -> int:
    response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    return response.status_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end",
    [
        pytest.param(lambda root, p: _session(root, "alice", "s1", "logged_out"), id="logout"),
        pytest.param(
            lambda root, p: (root / "var/check_mk/web/alice/serial.mk").write_text("1"),
            id="password-change",
        ),
        pytest.param(lambda root, p: p["alice"].update(locked=True), id="lock"),
        # Checkmk keeps a deleted user's cached profile and sessions.
        pytest.param(
            lambda root, p: (root / "var/check_mk/web/alice/serial.mk").unlink(), id="delete"
        ),
    ],
)
async def test_a_token_ends_with_what_ends_the_checkmk_session(client, site, end) -> None:
    root, profiles = site
    tokens = await _sso(client, _session(root, "alice", "s1"))
    assert await _me(client, tokens["access_token"]) == 200
    end(root, profiles)
    auth_service._account_checks.clear()
    assert await _me(client, tokens["access_token"]) == 401
    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refresh.status_code == 401


@pytest.mark.asyncio
async def test_tokens_issued_in_exchange_keep_the_session(client, site) -> None:
    root, _profiles = site
    tokens = await _sso(client, _session(root, "alice", "s1"))
    refreshed = (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).json()
    ticket = (
        await client.post(
            "/api/v1/auth/stream-ticket",
            headers={"Authorization": f"Bearer {refreshed['access_token']}"},
        )
    ).json()["ticket"]
    for token in (refreshed["access_token"], refreshed["refresh_token"], ticket):
        assert decode_token(token)["cmk"] == {"ser": 0, "sid": "s1"}


@pytest.mark.asyncio
async def test_a_token_from_before_the_binding_is_refused_inside_checkmk(
    client, site, admin_user
) -> None:
    assert await _me(client, create_access_token(admin_user.user_id)) == 401


@pytest.mark.asyncio
async def test_a_user_checkmk_does_not_know_keeps_their_token_until_checkmk_does(
    client, site, admin_user
) -> None:
    _root, _profiles = site
    token = (
        await client.post("/api/v1/auth/login", json={"username": "admin", "password": "secret"})
    ).json()["access_token"]
    assert decode_token(token)["cmk"] is None
    assert await _me(client, token) == 200
    (_root / "var/check_mk/web/admin").mkdir(parents=True)
    (_root / "var/check_mk/web/admin/serial.mk").write_text("0")
    auth_service._account_checks.clear()
    assert await _me(client, token) == 401


@pytest.mark.asyncio
async def test_the_session_files_are_read_once_a_minute(client, site, monkeypatch) -> None:
    root, profiles = site
    tokens = await _sso(client, _session(root, "alice", "s1"))
    reads: list[str] = []
    monkeypatch.setattr(
        cmk_integration, "user_profile", lambda name: reads.append(name) or profiles[name]
    )
    for _ in range(3):
        assert await _me(client, tokens["access_token"]) == 200
    assert reads == ["alice"]


def _stream(board: BoardConfig, monkeypatch, *, scope: MonitoringScope, folder=None):
    monkeypatch.setattr(board_service, "get_board", lambda _n: board)
    monkeypatch.setattr(states_api, "_can_view_board", lambda _u, _n: True)
    monkeypatch.setattr(states_api, "resolve_monitoring_scope", lambda _n, _a: scope)
    monkeypatch.setattr(
        states_api, "resolve_folder_scope", lambda _n, _a: FolderScope(see_all=False)
    )
    return Subscriber(scope=scope, viewer="alice", folder_scope=folder)


@pytest.fixture
def alice(site, db_session) -> User:
    _session(site[0], "alice", "s1")
    cursor = db_session.execute(
        "INSERT INTO users (name, password, is_active, is_admin, must_change_password)"
        " VALUES ('alice', 'x', 1, 0, 0)"
    )
    db_session.commit()
    assert cursor.lastrowid is not None
    return User(user_id=cursor.lastrowid, name="alice")


def test_a_stream_goes_on_while_nothing_changed(alice, monkeypatch) -> None:
    scope = MonitoringScope(auth_user="alice")
    sub = _stream(BoardConfig(name="b", view=StaticView()), monkeypatch, scope=scope)
    payload = {"cmk": {"ser": 0, "sid": "s1"}}
    assert states_api._stream_may_go_on(alice.user_id, payload, "b", sub)


@pytest.mark.parametrize(
    "change", ["session", "logout", "inactive", "view", "scope", "folder-tree"]
)
def test_a_stream_ends_once_its_user_may_not_watch_it_so_any_more(
    alice, db_session, monkeypatch, change
) -> None:
    scope = MonitoringScope(auth_user="alice")
    board = BoardConfig(name="b", view=StaticView())
    sub = _stream(board, monkeypatch, scope=scope)
    payload: dict[str, object] = {"cmk": {"ser": 0, "sid": "s1"}, "jti": f"jti-{change}"}
    if change == "session":
        payload["cmk"] = {"ser": 0, "sid": "gone"}
    elif change == "logout":
        blocklist_token(f"jti-{change}", datetime.now(UTC) + timedelta(minutes=5))
    elif change == "inactive":
        db_session.execute("UPDATE users SET is_active = 0 WHERE user_id = ?", (alice.user_id,))
        db_session.commit()
    elif change == "view":
        monkeypatch.setattr(states_api, "_can_view_board", lambda _u, _n: False)
    elif change == "scope":
        monkeypatch.setattr(
            states_api,
            "resolve_monitoring_scope",
            lambda _n, _a: MonitoringScope(auth_user="alice", sites=frozenset({"a"})),
        )
    else:
        board.view = FolderTreeView()
    assert not states_api._stream_may_go_on(alice.user_id, payload, "b", sub)


@pytest.mark.asyncio
async def test_a_refusal_does_not_outlast_a_rewritten_file(client, site, monkeypatch) -> None:
    root, _profiles = site
    tokens = await _sso(client, _session(root, "alice", "s1"))
    serial = root / "var/check_mk/web/alice/serial.mk"
    serial.write_text("garbled")
    assert await _me(client, tokens["access_token"]) == 401
    serial.write_text("0")
    now = time.monotonic()
    monkeypatch.setattr(auth_service.time, "monotonic", lambda: now + 6)
    assert await _me(client, tokens["access_token"]) == 200
