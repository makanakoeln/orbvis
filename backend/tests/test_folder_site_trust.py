"""Per-site trust: dead federation sites replay their last known foldertree
host rows (marked stale) instead of silently vanishing from the tree."""

from __future__ import annotations

import pytest

from app.connections import livestatus as ls_mod
from app.connections.base import MonitoringScope
from app.connections.livestatus import LivestatusConnection


def _row(name: str) -> list:
    # name filename state plugin_output ack downtime ok warn crit unk pend flap last_change
    return [name, "/wato/dc/hosts.mk", 0, "OK", 0, 0, 5, 0, 0, 0, 0, 0, 1000.0]


@pytest.mark.asyncio
async def test_dead_site_hosts_replay_as_stale(monkeypatch):
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._sites = {"central": {}, "remote": {}}

    async def _no_folders():
        return []

    monkeypatch.setattr(ls_mod, "_load_wato_folders", _no_folders)

    ticks = [
        [("central", _row("c1")), ("remote", _row("r1"))],
        [("central", _row("c1"))],
    ]

    async def _fake_query(_lql: str):
        return ticks.pop(0)

    monkeypatch.setattr(conn, "_query_with_site", _fake_query)

    # Tick 1: both sites answer — nothing stale, nothing dead.
    data = await conn.get_folder_tree()
    assert data.dead_sites == []
    assert {h["host_name"] for h in data.hosts} == {"c1", "r1"}
    assert not any(h.get("stale") for h in data.hosts)

    # Tick 2: remote died — its host rows replay from the cache, marked stale.
    conn._mc_dead = {"remote"}
    data = await conn.get_folder_tree()
    assert data.dead_sites == ["remote"]
    by_name = {h["host_name"]: h for h in data.hosts}
    assert set(by_name) == {"c1", "r1"}
    assert by_name["r1"].get("stale") is True
    assert by_name["r1"]["site_id"] == "remote"
    assert not by_name["c1"].get("stale")


@pytest.mark.asyncio
async def test_single_site_never_reports_dead_sites(monkeypatch):
    conn = LivestatusConnection(socket_path="/dev/null")

    async def _no_folders():
        return []

    monkeypatch.setattr(ls_mod, "_load_wato_folders", _no_folders)

    async def _fake_query(_lql: str):
        return [(None, _row("h1"))]

    monkeypatch.setattr(conn, "_query_with_site", _fake_query)
    conn._mc_dead = {"ghost"}  # leftover state must be ignored without federation
    data = await conn.get_folder_tree()
    assert data.dead_sites == []
    assert not any(h.get("stale") for h in data.hosts)


@pytest.mark.asyncio
async def test_replay_cache_is_auth_scoped(monkeypatch):
    """A contact-scoped user must never receive another scope's cached rows —
    the replay cache is keyed by the livestatus auth context."""
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._sites = {"central": {}, "remote": {}}

    async def _no_folders():
        return []

    monkeypatch.setattr(ls_mod, "_load_wato_folders", _no_folders)

    ticks = [
        [("central", _row("c1")), ("remote", _row("r1"))],  # admin, both alive
        [("central", _row("c1"))],  # scoped user, remote already dead
    ]

    async def _fake_query(_lql: str):
        return ticks.pop(0)

    monkeypatch.setattr(conn, "_query_with_site", _fake_query)

    # Unscoped (admin) fetch fills the unscoped cache slot.
    await conn.get_folder_tree()
    conn._mc_dead = {"remote"}

    # Scoped user has no cached rows for the dead site → nothing replayed,
    # but the dead site is still reported for the banner.
    token = ls_mod._scope_ctx.set(MonitoringScope(auth_user="scoped_user"))
    try:
        data = await conn.get_folder_tree()
    finally:
        ls_mod._scope_ctx.reset(token)
    assert data.dead_sites == ["remote"]
    assert {h["host_name"] for h in data.hosts} == {"c1"}
    assert not any(h.get("stale") for h in data.hosts)


async def _two_ticks(
    conn: LivestatusConnection, monkeypatch, *, second_only_hard: bool, age: float = 0.0
):
    async def _no_folders():
        return []

    monkeypatch.setattr(ls_mod, "_load_wato_folders", _no_folders)
    ticks = [
        [("central", _row("c1")), ("remote", _row("r1"))],
        [("central", _row("c1"))],
    ]

    async def _fake_query(_lql: str):
        return ticks.pop(0)

    monkeypatch.setattr(conn, "_query_with_site", _fake_query)
    await conn.get_folder_tree()
    for site_cache in conn._ft_rows_cache.values():
        for site, (ts, rows) in list(site_cache.items()):
            site_cache[site] = (ts - age, rows)
    conn._mc_dead = {"remote"}
    return await conn.get_folder_tree(only_hard=second_only_hard)


@pytest.mark.asyncio
async def test_replay_cache_keeps_hard_and_current_states_apart(monkeypatch):
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._sites = {"central": {}, "remote": {}}
    data = await _two_ticks(conn, monkeypatch, second_only_hard=True)
    assert {h["host_name"] for h in data.hosts} == {"c1"}


@pytest.mark.asyncio
async def test_replay_cache_drops_rows_older_than_any_refresh(monkeypatch):
    conn = LivestatusConnection(socket_path="/dev/null")
    conn._sites = {"central": {}, "remote": {}}
    data = await _two_ticks(
        conn, monkeypatch, second_only_hard=False, age=ls_mod._FOLDER_TREE_REPLAY_FOR + 1
    )
    assert data.dead_sites == ["remote"]
    assert {h["host_name"] for h in data.hosts} == {"c1"}


@pytest.mark.asyncio
async def test_services_summary_cache_is_auth_scoped(monkeypatch):
    conn = LivestatusConnection(socket_path="/dev/null")
    calls: list[str] = []

    async def _fake_query(lql: str):
        calls.append(lql)
        return [["h1", 1, 0, 0, 0, 0]]

    monkeypatch.setattr(conn, "_query", _fake_query)
    await conn.get_services_summary(["h1"])
    token = ls_mod._scope_ctx.set(MonitoringScope(auth_user="scoped_user"))
    try:
        await conn.get_services_summary(["h1"])
    finally:
        ls_mod._scope_ctx.reset(token)
    assert len(calls) == 2
