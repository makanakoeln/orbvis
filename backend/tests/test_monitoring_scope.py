"""What the monitoring shows a user: the contacts' objects and their sites."""

from __future__ import annotations

import sys
import types
from collections.abc import Mapping

import pytest

from app.api.v1 import states as states_api
from app.api.v1.deps import resolve_monitoring_scope
from app.connections import livestatus as ls_mod
from app.connections.base import UNSCOPED, MonitoringScope
from app.connections.livestatus import LivestatusConnection
from app.core.sse import Subscriber, manager
from app.integrations import checkmk as cmk_integration
from app.schemas.board import BoardConfig, BoardObject, StaticView
from app.schemas.state import MapStates
from app.services import board_service, state_service

CENTRAL_ONLY = MonitoringScope(sites=frozenset({"central"}))


class _FakeMultiSite:
    def __init__(self) -> None:
        self.only_sites: list[list[str] | None] = []
        self.queries: list[tuple[str, str]] = []
        self._current: list[str] | None = None

    def set_only_sites(self, sites: list[str] | None) -> None:
        self._current = sites
        if sites is not None:
            self.only_sites.append(sites)

    def query(self, lql: str, add_headers: str = "") -> list[list[object]]:
        self.queries.append((lql, add_headers))
        return [[site, "h"] for site in (self._current or ["central", "remote"])]

    def dead_sites(self) -> Mapping[str, Mapping[str, object]]:
        return {}


@pytest.fixture
def federated(monkeypatch) -> tuple[LivestatusConnection, _FakeMultiSite]:
    conn = LivestatusConnection(socket_path="/dev/null")
    mc = _FakeMultiSite()
    conn._sites = {"central": {}, "remote": {}}
    conn._mc = mc  # type: ignore[assignment]
    monkeypatch.setattr(ls_mod._cmk_sites, "sites_mk_mtime", lambda: conn._mc_mtime)
    client = types.ModuleType("cmk.livestatus_client")
    client.MultiSiteConnection = None  # type: ignore[attr-defined]
    client.SiteConfigurations = None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cmk", types.ModuleType("cmk"))
    monkeypatch.setitem(sys.modules, "cmk.livestatus_client", client)
    return conn, mc


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (["central", "remote"], frozenset({"central", "remote"})),
        ([], frozenset()),
        ("central", frozenset()),
    ],
)
def test_authorized_sites_fails_closed_on_values_checkmk_does_not_write(value, expected) -> None:
    profile = {} if value is None else {"authorized_sites": value}
    assert cmk_integration.authorized_sites(profile) == expected


def test_outside_checkmk_nothing_is_scoped(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "")
    assert resolve_monitoring_scope("regular", is_admin=False) == UNSCOPED


@pytest.mark.parametrize(
    ("is_admin", "see_all", "auth_user"),
    [(True, False, None), (False, True, None), (False, False, "guest")],
)
def test_every_user_keeps_to_their_sites(monkeypatch, is_admin, see_all, auth_user) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/omd/sites/x")
    monkeypatch.setattr(
        cmk_integration, "user_profile", lambda _name: {"authorized_sites": ["central"]}
    )
    monkeypatch.setattr(cmk_integration, "profile_has_permission", lambda _p, _perm: see_all)
    scope = resolve_monitoring_scope("guest", is_admin=is_admin)
    assert scope == MonitoringScope(auth_user=auth_user, sites=frozenset({"central"}))
    assert scope.restricted


def test_a_federated_query_asks_only_the_users_sites(federated) -> None:
    conn, mc = federated
    token = ls_mod._scope_ctx.set(CENTRAL_ONLY)
    try:
        rows = conn._run_multisite_sync("GET hosts\n")
        assert conn._run_multisite_sync("GET hosts\n", only_sites=["remote"]) == []
    finally:
        ls_mod._scope_ctx.reset(token)
    assert rows == [["central", "h"]]
    assert mc.only_sites == [["central"]]
    assert len(mc.queries) == 1


def test_dead_sites_and_commands_keep_to_the_users_sites(federated) -> None:
    conn, _mc = federated
    conn._mc_dead = {"central", "remote"}
    token = ls_mod._scope_ctx.set(CENTRAL_ONLY)
    try:
        assert conn.dead_sites() == ["central"]
        assert conn.site_in_scope("central")
        assert not conn.site_in_scope("remote")
    finally:
        ls_mod._scope_ctx.reset(token)
    assert conn.dead_sites() == ["central", "remote"]
    assert conn.site_in_scope("remote")


def test_the_own_socket_answers_nothing_when_the_own_site_is_not_the_users(
    monkeypatch,
) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_site", "central")
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._local_socket = True

    def no_socket():
        raise AssertionError("queried")

    monkeypatch.setattr(conn, "_make_singlesite_connection", no_socket)
    token = ls_mod._scope_ctx.set(MonitoringScope(sites=frozenset({"remote"})))
    try:
        assert conn._run_singlesite_sync("GET hosts\n") == []
        assert not conn.site_in_scope(None)
    finally:
        ls_mod._scope_ctx.reset(token)


@pytest.mark.asyncio
async def test_users_on_other_sites_share_no_cached_summary(monkeypatch) -> None:
    conn = LivestatusConnection(socket_path="/dev/null")
    calls: list[str] = []

    async def fake_query(lql: str):
        calls.append(lql)
        return [["h1", 1, 0, 0, 0, 0]]

    monkeypatch.setattr(conn, "_query", fake_query)
    async with conn.with_monitoring_scope(CENTRAL_ONLY):
        await conn.get_services_summary(["h1"])
    async with conn.with_monitoring_scope(MonitoringScope(sites=frozenset({"remote"}))):
        await conn.get_services_summary(["h1"])
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_see_all_user_sees_only_the_linked_boards_they_may_view(
    monkeypatch, tmp_path
) -> None:
    """A see-all user has no AuthUser, but their board permissions still count."""
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/omd/sites/x")
    monkeypatch.setattr("app.core.config.settings.boards_dir", str(tmp_path))
    monkeypatch.setattr(
        board_service,
        "get_board",
        lambda _n: BoardConfig(
            name="b",
            view=StaticView(),
            objects=[BoardObject(id="m", type="map", map_name="other")],
        ),
    )
    asked: list[object] = []

    async def fake_states(cfg, *, scope, can_view_board, folder_scope):
        asked.append(can_view_board)
        manager.unsubscribe("b", sub)
        return MapStates(map_name=cfg.name, states=[], generated_at=0)

    monkeypatch.setattr(state_service, "get_board_states", fake_states)
    sub = manager.subscribe("b", MonitoringScope(sites=frozenset({"central"})), viewer="guest")
    await states_api._broadcast_loop("b")
    assert len(asked) == 1
    assert asked[0] is not None


def test_an_empty_site_list_asks_no_site_for_a_scoped_user_too(federated) -> None:
    conn, mc = federated
    token = ls_mod._scope_ctx.set(MonitoringScope(sites=frozenset({"central", "remote"})))
    try:
        assert conn._run_multisite_sync("GET hosts\n", only_sites=[]) == []
    finally:
        ls_mod._scope_ctx.reset(token)
    assert mc.queries == []


@pytest.mark.asyncio
async def test_the_native_socket_answers_nothing_when_the_own_site_is_not_the_users(
    monkeypatch,
) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_site", "central")
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._local_socket = True

    async def no_socket():
        raise AssertionError("queried")

    monkeypatch.setattr(conn, "_open_connection", no_socket)
    async with conn.with_monitoring_scope(MonitoringScope(sites=frozenset({"remote"}))):
        assert await conn._query_raw("GET hosts\n") == []


@pytest.mark.asyncio
async def test_a_command_target_must_be_visible_on_the_site_it_goes_to(federated) -> None:
    conn, _mc = federated

    async def rows_on_central(_query: str):
        return [("central", ["web1"])]

    conn._query_with_site = rows_on_central  # type: ignore[method-assign]
    assert await conn.host_visible("web1", "central")
    assert not await conn.host_visible("web1", "remote")


@pytest.mark.asyncio
async def test_bi_keeps_a_user_with_sites_to_them(monkeypatch) -> None:
    conn = LivestatusConnection(socket_path="/dev/null")
    asked: list[bool] = []
    monkeypatch.setattr(ls_mod._cmk_integration, "cmk_bi_available", lambda: True)

    def fake_list(_query, _site, scoped: bool):
        asked.append(scoped)
        return []

    monkeypatch.setattr(ls_mod._cmk_integration, "cmk_bi_list_aggregations", fake_list)
    async with conn.with_monitoring_scope(CENTRAL_ONLY):
        await conn.list_aggregations()
    assert asked == [True]


def test_a_profile_that_cannot_be_read_names_no_site(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/omd/sites/x")
    monkeypatch.setattr(cmk_integration, "user_profile", lambda _name: {})
    assert resolve_monitoring_scope("guest", is_admin=False).sites == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize("checkmk", [True, False])
async def test_a_joining_stream_resends_the_board_in_full(
    client, admin_user, monkeypatch, checkmk
) -> None:
    """The join must drop the snapshot the broadcast loop diffs against."""
    if checkmk:
        monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/omd/sites/x")
        monkeypatch.setattr(cmk_integration, "user_profile", lambda _name: {"roles": ["admin"]})
    token = (
        await client.post("/api/v1/auth/login", json={"username": "admin", "password": "secret"})
    ).json()["access_token"]
    monkeypatch.setattr(
        states_api.board_service, "get_board", lambda n: BoardConfig(name=n, view=StaticView())
    )
    monkeypatch.setattr(states_api, "_can_view_board", lambda _u, _n: True)
    dropped: list[object] = []

    def record(_board: str, group: object = None) -> None:
        dropped.append(group)
        raise RuntimeError("stop before streaming")

    monkeypatch.setattr(state_service, "drop_states_snapshot", record)
    with pytest.raises(RuntimeError):
        await client.get(f"/api/v1/sse/boards/b?token={token}")
    sub = Subscriber(scope=resolve_monitoring_scope("admin", is_admin=True))
    expected = sub.group_key(by_viewer=False) if checkmk else None
    assert dropped == [expected]


@pytest.mark.asyncio
async def test_a_socket_of_unknown_site_answers_only_users_kept_to_no_site(monkeypatch) -> None:
    conn = LivestatusConnection(host="branch1.example", port=6557)

    async def no_socket():
        raise AssertionError("queried")

    monkeypatch.setattr(conn, "_open_connection", no_socket)
    async with conn.with_monitoring_scope(CENTRAL_ONLY):
        assert not conn.site_in_scope(None)
        assert await conn._query_raw("GET hosts\n") == []
    async with conn.with_monitoring_scope(MonitoringScope(auth_user="guest")):
        assert conn.site_in_scope(None)


def test_a_tcp_socket_counts_as_the_site_sites_mk_names_for_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", str(tmp_path))
    sites_mk = tmp_path / "etc" / "check_mk" / "multisite.d" / "sites.mk"
    sites_mk.parent.mkdir(parents=True)
    sites_mk.write_text(
        "sites.update({'branch1': {'socket': ('tcp', {'address': ('10.0.0.5', 6557),"
        " 'tls': ('plain_text', {})})}})\n"
    )
    conn = LivestatusConnection(host="10.0.0.5", port=6557)
    other = LivestatusConnection(host="10.0.0.6", port=6557)
    token = ls_mod._scope_ctx.set(MonitoringScope(sites=frozenset({"branch1"})))
    try:
        assert conn.site_in_scope(None)
        assert not other.site_in_scope(None)
    finally:
        ls_mod._scope_ctx.reset(token)


@pytest.mark.asyncio
async def test_a_tcp_socket_named_by_a_name_for_its_ip_is_resolved_only_off_the_loop(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", str(tmp_path))
    sites_mk = tmp_path / "etc" / "check_mk" / "multisite.d" / "sites.mk"
    sites_mk.parent.mkdir(parents=True)
    sites_mk.write_text(
        "sites.update({'branch1': {'socket': ('tcp', {'address': ('10.0.0.5', 6557),"
        " 'tls': ('plain_text', {})})}})\n"
    )
    lookups: list[str] = []

    def addresses(host: str) -> frozenset[str]:
        lookups.append(host)
        return frozenset({"10.0.0.5"})

    monkeypatch.setattr("app.integrations.checkmk_sites._addresses", addresses)
    conn = LivestatusConnection(host="branch1.example", port=6557)
    assert lookups == []

    async def no_socket():
        raise AssertionError("queried")

    monkeypatch.setattr(conn, "_open_connection", no_socket)
    async with conn.with_monitoring_scope(MonitoringScope(auth_user="guest")):
        with pytest.raises(AssertionError, match="queried"):
            await conn._query_raw("GET hosts\n")
    assert lookups == []
    async with conn.with_monitoring_scope(MonitoringScope(sites=frozenset({"branch1"}))):
        with pytest.raises(AssertionError, match="queried"):
            await conn._query_raw("GET hosts\n")
    assert lookups


def test_a_profile_that_could_not_be_read_is_asked_for_again(monkeypatch) -> None:
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/omd/sites/x")
    profiles = iter([{}, {"roles": ["user"]}])
    monkeypatch.setattr(cmk_integration, "user_profile", lambda _name: next(profiles))
    monkeypatch.setattr(cmk_integration, "profile_has_permission", lambda _p, _perm: False)
    assert resolve_monitoring_scope("guest", is_admin=False).sites == frozenset()
    assert resolve_monitoring_scope("guest", is_admin=False).sites is None
