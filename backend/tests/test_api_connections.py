"""Tests for the connections API endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.v1 import connections as connections_api
from app.api.v1.connections import _parse_metric_names
from app.connections.base import UNSCOPED, MonitoringScope
from app.schemas.state import ServicesSummary
from app.services import connection_service, state_service


def _patch(monkeypatch, tmp_path):
    connections_file = tmp_path / "connections.json"
    monkeypatch.setattr("app.core.config.settings.connections_file", str(connections_file))
    monkeypatch.setattr(
        "app.services.connection_service.settings.connections_file", str(connections_file)
    )
    return connections_file


_SAMPLE_BACKEND = {
    "id": "live_1",
    "type": "livestatus",
    "label": "Test Connection",
    "socket_path": "/tmp/live",  # nosec B108
}


# ---------------------------------------------------------------------------
# _parse_metric_names — pure unit tests
# ---------------------------------------------------------------------------


def test_parse_metric_names_simple():
    assert _parse_metric_names("rta=1.5ms;50;200;0;") == ["rta"]


def test_parse_metric_names_multiple():
    result = _parse_metric_names("load1=0.5;1;2 load5=0.3;1;2")
    assert result == ["load1", "load5"]


def test_parse_metric_names_quoted_label():
    result = _parse_metric_names("'load average'=0.5;1;2")
    assert result == ["load average"]


def test_parse_metric_names_empty():
    assert _parse_metric_names("") == []


# ---------------------------------------------------------------------------
# Connections CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_backends_empty(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    response = await client.get(
        "/api/v1/connections", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_list_backends_non_admin_forbidden(
    client, regular_token, regular_user, tmp_path, monkeypatch
):
    _patch(monkeypatch, tmp_path)
    response = await client.get(
        "/api/v1/connections", headers={"Authorization": f"Bearer {regular_token}"}
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_backend(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    response = await client.post(
        "/api/v1/connections",
        json=_SAMPLE_BACKEND,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 201
    assert response.json()["id"] == "live_1"


@pytest.mark.asyncio
async def test_create_backend_duplicate_id(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    await client.post(
        "/api/v1/connections",
        json=_SAMPLE_BACKEND,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    response = await client.post(
        "/api/v1/connections",
        json=_SAMPLE_BACKEND,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_update_backend(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    await client.post(
        "/api/v1/connections",
        json=_SAMPLE_BACKEND,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    response = await client.put(
        "/api/v1/connections/live_1",
        json={"type": "livestatus", "label": "Updated", "socket_path": "/tmp/live2"},  # nosec B108
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert response.json()["label"] == "Updated"


@pytest.mark.asyncio
async def test_update_backend_not_found(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    response = await client.put(
        "/api/v1/connections/nonexistent",
        # socket_path keeps the body itself valid; the 404 then comes from the
        # route's "no such connection" check, not from schema validation.
        json={"type": "livestatus", "label": "X", "socket_path": "/run/live"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_list_backends_redacts_secrets(client, admin_token, tmp_path, monkeypatch):
    """GET /connections must never return raw automation_secret values."""
    _patch(monkeypatch, tmp_path)
    await client.post(
        "/api/v1/connections",
        json={**_SAMPLE_BACKEND, "automation_secret": "very-secret-token"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    response = await client.get(
        "/api/v1/connections", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body[0]["automation_secret"] == "***REDACTED***"
    assert "very-secret-token" not in response.text


@pytest.mark.asyncio
async def test_update_backend_preserves_secret_when_redacted_sent(
    client, admin_token, tmp_path, monkeypatch
):
    """Frontend echoes the redaction sentinel when the admin doesn't retype the
    secret — connection must keep the previously stored value, not overwrite with
    the sentinel string."""
    _patch(monkeypatch, tmp_path)
    await client.post(
        "/api/v1/connections",
        json={**_SAMPLE_BACKEND, "automation_secret": "real-secret"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    response = await client.put(
        "/api/v1/connections/live_1",
        json={
            "type": "livestatus",
            "label": "Updated",
            "socket_path": "/tmp/live",  # nosec B108
            "automation_secret": "***REDACTED***",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    # The redacted sentinel was preserved server-side; reload via service to
    # confirm the on-disk value is still the original.
    cfg = next(b for b in connection_service.load_all() if b.id == "live_1")
    assert cfg.automation_secret == "real-secret"


_CREDENTIALED = {
    **_SAMPLE_BACKEND,
    "checkmk_url": "/site/check_mk",
    "automation_user": "automation",
    "automation_secret": "real-secret",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"checkmk_url": "/other/check_mk"}, {"automation_user": "someone-else"}],
)
async def test_update_refuses_to_keep_a_secret_for_a_changed_target(
    client, admin_token, tmp_path, monkeypatch, change
):
    _patch(monkeypatch, tmp_path)
    auth = {"Authorization": f"Bearer {admin_token}"}
    await client.post("/api/v1/connections", json=_CREDENTIALED, headers=auth)
    payload = {**_CREDENTIALED, **change, "automation_secret": "***REDACTED***"}
    payload.pop("id")
    response = await client.put("/api/v1/connections/live_1", json=payload, headers=auth)
    assert response.status_code == 400
    cfg = next(b for b in connection_service.load_all() if b.id == "live_1")
    assert cfg.checkmk_url == "/site/check_mk"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["https://evil.example/site/check_mk", "//evil.example/site", "http://10.0.0.9/s"]
)
async def test_credentials_are_only_saved_for_the_own_site(
    client, admin_token, tmp_path, monkeypatch, url
):
    _patch(monkeypatch, tmp_path)
    response = await client.post(
        "/api/v1/connections",
        json={**_CREDENTIALED, "checkmk_url": url},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_credentials_may_name_the_connection_host(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    payload = {
        **_CREDENTIALED,
        "socket_path": None,
        "host": "Remote.Example.",
        "checkmk_url": "https://remote.example/site/check_mk",
    }
    response = await client.post(
        "/api/v1/connections", json=payload, headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_create_backend_rejects_redacted_sentinel(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    response = await client.post(
        "/api/v1/connections",
        json={**_SAMPLE_BACKEND, "automation_secret": "***REDACTED***"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_delete_backend(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    await client.post(
        "/api/v1/connections",
        json=_SAMPLE_BACKEND,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert state_service.get_connection("live_1") is not None
    response = await client.delete(
        "/api/v1/connections/live_1", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 204
    # Delete must mirror activation: the runtime instance goes away too,
    # otherwise boards keep getting live data from the deleted connection.
    assert state_service.get_connection("live_1") is None


@pytest.mark.asyncio
async def test_delete_backend_not_found(client, admin_token, tmp_path, monkeypatch):
    _patch(monkeypatch, tmp_path)
    response = await client.delete(
        "/api/v1/connections/nonexistent", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# GET /connections/{id}/test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_backend_available(client, admin_token, mock_connection, monkeypatch):
    mock_connection.is_available.return_value = True
    monkeypatch.setitem(state_service._connections, "live_test", mock_connection)

    response = await client.get(
        "/api/v1/connections/live_test/test",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_test_backend_unavailable(client, admin_token, mock_connection, monkeypatch):
    mock_connection.is_available.return_value = False
    monkeypatch.setitem(state_service._connections, "live_test2", mock_connection)

    response = await client.get(
        "/api/v1/connections/live_test2/test",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False


@pytest.mark.asyncio
async def test_test_backend_exception(client, admin_token, mock_connection, monkeypatch):
    from unittest.mock import AsyncMock

    mock_connection.is_available = AsyncMock(side_effect=Exception("Connection refused"))
    monkeypatch.setitem(state_service._connections, "live_test3", mock_connection)

    response = await client.get(
        "/api/v1/connections/live_test3/test",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "Connection refused" in response.json()["message"]


@pytest.mark.asyncio
async def test_test_backend_not_registered(client, admin_token, tmp_path, monkeypatch):
    # Ensure a clean _backends dict without this ID
    monkeypatch.setattr(state_service, "_connections", {})

    response = await client.get(
        "/api/v1/connections/unregistered/test",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# POST /connections/test-connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_connection_success(client, admin_token, mock_connection, monkeypatch):
    from unittest.mock import patch

    with patch("app.services.connection_service.build_instance", return_value=mock_connection):
        response = await client.post(
            "/api/v1/connections/test-connection",
            json=_SAMPLE_BACKEND,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.asyncio
async def test_test_connection_failure(client, admin_token, mock_connection, monkeypatch):
    from unittest.mock import AsyncMock, patch

    mock_connection.is_available = AsyncMock(side_effect=Exception("refused"))

    with patch("app.services.connection_service.build_instance", return_value=mock_connection):
        response = await client.post(
            "/api/v1/connections/test-connection",
            json=_SAMPLE_BACKEND,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert response.status_code == 200
    assert response.json()["ok"] is False


# ---------------------------------------------------------------------------
# GET /connections/{id}/topology — bulk fetch, caching, truncation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_topology_cache():
    connections_api._topology_cache.clear()
    yield
    connections_api._topology_cache.clear()


def _topology_row(name: str, parents: list[str] | None = None) -> dict:
    return {
        "name": name,
        "parents": parents or [],
        "state": "UP",
        "output": "ok",
    }


@pytest.mark.asyncio
async def test_topology_uses_bulk_services_query(client, admin_token, mock_connection, monkeypatch):
    """include_services must call get_hosts_services_batch once, not get_host_services per host."""
    monkeypatch.setitem(state_service._connections, "live_topo1", mock_connection)
    mock_connection.get_topology.return_value = [
        _topology_row("h1"),
        _topology_row("h2"),
        _topology_row("h3"),
    ]
    mock_connection.get_hosts_services_batch.return_value = {
        "h1": [{"name": "cpu", "state": "OK", "output": "fine"}],
        "h2": [],
        "h3": [{"name": "mem", "state": "WARNING", "output": "high"}],
    }

    response = await client.get(
        "/api/v1/connections/live_topo1/topology?include_services=true",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert mock_connection.get_hosts_services_batch.await_count == 1
    assert mock_connection.get_host_services.await_count == 0
    nodes = response.json()
    by_name = {n["name"]: n for n in nodes}
    assert [s["name"] for s in by_name["h1"]["services"]] == ["cpu"]
    assert by_name["h2"]["services"] == []
    assert [s["name"] for s in by_name["h3"]["services"]] == ["mem"]


@pytest.mark.asyncio
async def test_topology_truncates_and_sorts_services(
    client, admin_token, mock_connection, monkeypatch
):
    """services_per_host caps the list, non-OK first; truncated count is reported."""
    monkeypatch.setitem(state_service._connections, "live_topo2", mock_connection)
    mock_connection.get_topology.return_value = [_topology_row("h1")]
    mock_connection.get_hosts_services_batch.return_value = {
        "h1": [{"name": f"svc-ok-{i:02d}", "state": "OK", "output": ""} for i in range(10)]
        + [
            {"name": "alpha-warn", "state": "WARNING", "output": "high"},
            {"name": "beta-crit", "state": "CRITICAL", "output": "down"},
        ],
    }

    response = await client.get(
        "/api/v1/connections/live_topo2/topology?include_services=true&services_per_host=3",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    node = response.json()[0]
    names = [s["name"] for s in node["services"]]
    # Critical sorts before warning; OK fills the remaining slot alphabetically.
    assert names[0] == "beta-crit"
    assert names[1] == "alpha-warn"
    assert names[2] == "svc-ok-00"
    assert node["services_truncated_count"] == 12 - 3


@pytest.mark.asyncio
async def test_topology_caches_within_ttl(client, admin_token, mock_connection, monkeypatch):
    monkeypatch.setitem(state_service._connections, "live_topo3", mock_connection)
    mock_connection.get_topology.return_value = [_topology_row("h1")]
    mock_connection.get_hosts_services_batch.return_value = {"h1": []}

    headers = {"Authorization": f"Bearer {admin_token}"}
    url = "/api/v1/connections/live_topo3/topology?include_services=true"
    r1 = await client.get(url, headers=headers)
    r2 = await client.get(url, headers=headers)
    assert r1.status_code == 200
    assert r2.status_code == 200
    # Second call within TTL is served from cache.
    assert mock_connection.get_topology.await_count == 1
    assert mock_connection.get_hosts_services_batch.await_count == 1


@pytest.mark.asyncio
async def test_topology_top_k_skips_unaffected_hosts(
    client, admin_token, mock_connection, monkeypatch
):
    """Outside the top-K affected hosts: services_omitted=True, no bulk fetch."""
    monkeypatch.setitem(state_service._connections, "live_topo4", mock_connection)

    def row_with_summary(name: str, *, crit: int = 0, warn: int = 0) -> dict:
        return {
            "name": name,
            "parents": [],
            "state": "UP",
            "output": "ok",
            "services_summary": ServicesSummary(
                ok=0, warning=warn, critical=crit, unknown=0, pending=0
            ),
        }

    mock_connection.get_topology.return_value = [
        row_with_summary("h-clean-1"),
        row_with_summary("h-clean-2"),
        row_with_summary("h-clean-3"),
        row_with_summary("h-warn", warn=2),
        row_with_summary("h-crit", crit=5),
    ]
    mock_connection.get_hosts_services_batch.return_value = {
        "h-warn": [{"name": "svc", "state": "WARNING", "output": ""}],
        "h-crit": [{"name": "svc", "state": "CRITICAL", "output": ""}],
    }

    response = await client.get(
        "/api/v1/connections/live_topo4/topology?include_services=true&top_affected_hosts=2",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert mock_connection.get_hosts_services_batch.await_count == 1
    bulk_arg = sorted(mock_connection.get_hosts_services_batch.await_args.args[0])
    assert bulk_arg == ["h-crit", "h-warn"]

    by_name = {n["name"]: n for n in response.json()}
    assert by_name["h-crit"]["services_omitted"] is False
    assert by_name["h-warn"]["services_omitted"] is False
    for clean in ("h-clean-1", "h-clean-2", "h-clean-3"):
        assert by_name[clean]["services_omitted"] is True
        assert by_name[clean]["services"] == []


@pytest.mark.asyncio
async def test_topology_lock_dropped_on_failure(client, admin_token, mock_connection, monkeypatch):
    """Failed queries must not leave dangling entries in the lock dict.

    Otherwise repeated timeouts grow _topology_cache_locks without bound
    until the cache itself overflows and triggers eviction.
    """
    monkeypatch.setitem(state_service._connections, "live_topo_lock", mock_connection)
    connections_api._topology_cache.clear()
    connections_api._topology_cache_locks.clear()

    mock_connection.get_topology.side_effect = TimeoutError("livestatus timed out")
    with pytest.raises(TimeoutError):
        await client.get(
            "/api/v1/connections/live_topo_lock/topology?include_services=true",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert connections_api._topology_cache_locks == {}


@pytest.mark.asyncio
async def test_topology_top_k_zero_skips_bulk_fetch(
    client, admin_token, mock_connection, monkeypatch
):
    """top_affected_hosts=0 must omit all service bulk fetches.

    Previously this fell into the "no top-K, fetch all" branch and could
    issue a 500-host OR-filter query against livestatus on large sites.
    """
    monkeypatch.setitem(state_service._connections, "live_topo5", mock_connection)
    mock_connection.get_topology.return_value = [
        {"name": f"h-{i}", "parents": [], "state": "UP", "output": "ok"} for i in range(3)
    ]
    response = await client.get(
        "/api/v1/connections/live_topo5/topology?include_services=true&top_affected_hosts=0",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    mock_connection.get_hosts_services_batch.assert_not_awaited()
    for n in response.json():
        assert n["services_omitted"] is True
        assert n["services"] == []


def _attach_scope_recorder(mock_connection: MagicMock) -> MagicMock:
    """Wire an async-context-manager ``with_monitoring_scope`` onto a mock connection.

    The mock returned can be inspected via ``.assert_called_with(...)`` on the
    returned MagicMock to verify which scope the endpoint passes.
    """
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=None)
    ctx.__aexit__ = AsyncMock(return_value=None)
    holder = MagicMock(return_value=ctx)
    mock_connection.with_monitoring_scope = holder
    return holder


@pytest.mark.asyncio
async def test_topology_scopes_to_caller_auth_user(
    client, regular_user, mock_connection, monkeypatch, login
):
    """Non-admin caller's contact-group filter must be applied via ``with_monitoring_scope``."""
    monkeypatch.setitem(state_service._connections, "live_topo_auth", mock_connection)
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    # Disable the see_all bypass so the regular user actually gets scoped.
    monkeypatch.setattr(
        "app.api.v1.deps.cmk_integration.profile_has_permission",
        lambda *_a, **_k: False,
    )
    mock_connection.get_topology.return_value = [_topology_row("h1")]
    holder = _attach_scope_recorder(mock_connection)

    login = await client.post(
        "/api/v1/auth/login", json={"username": "regular", "password": "secret"}
    )
    token = login.json()["access_token"]

    response = await client.get(
        "/api/v1/connections/live_topo_auth/topology",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    holder.assert_called_once_with(MonitoringScope(auth_user=regular_user.name))


@pytest.mark.asyncio
async def test_topology_admin_sees_every_contacts_hosts(
    client, admin_token, mock_connection, monkeypatch, login
):
    """Admins run unscoped — they see everything."""
    monkeypatch.setitem(state_service._connections, "live_topo_admin", mock_connection)
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    admin_token = await login("admin")
    mock_connection.get_topology.return_value = [_topology_row("h1")]
    holder = _attach_scope_recorder(mock_connection)

    response = await client.get(
        "/api/v1/connections/live_topo_admin/topology",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    holder.assert_called_once_with(UNSCOPED)


@pytest.mark.asyncio
async def test_topology_cache_isolated_per_auth_user(
    client, admin_token, regular_user, mock_connection, monkeypatch, login
):
    """Cache must not let a non-admin's restricted view leak into an admin's
    response (or vice versa) — the cache key includes auth_user."""
    monkeypatch.setitem(state_service._connections, "live_topo_iso", mock_connection)
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    admin_token = await login("admin")
    monkeypatch.setattr(
        "app.api.v1.deps.cmk_integration.profile_has_permission",
        lambda *_a, **_k: False,
    )
    mock_connection.get_topology.return_value = [_topology_row("h1")]
    _attach_scope_recorder(mock_connection)

    login = await client.post(
        "/api/v1/auth/login", json={"username": "regular", "password": "secret"}
    )
    user_token = login.json()["access_token"]

    url = "/api/v1/connections/live_topo_iso/topology"
    r_admin = await client.get(url, headers={"Authorization": f"Bearer {admin_token}"})
    r_user = await client.get(url, headers={"Authorization": f"Bearer {user_token}"})
    assert r_admin.status_code == 200
    assert r_user.status_code == 200
    # Two distinct auth-user cache keys → two upstream fetches.
    assert mock_connection.get_topology.await_count == 2


# ---------------------------------------------------------------------------
# Detail endpoints must apply contact-group scoping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_object_details_scopes_to_caller_auth_user(
    client, regular_user, mock_connection, monkeypatch, login
):
    """A non-admin reading object-details must be wrapped in ``with_monitoring_scope``
    so they can't read hosts outside their contact groups."""
    monkeypatch.setitem(state_service._connections, "live_det_auth", mock_connection)
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    monkeypatch.setattr(
        "app.api.v1.deps.cmk_integration.profile_has_permission",
        lambda *_a, **_k: False,
    )
    mock_connection.get_host_details = AsyncMock(return_value=None)
    holder = _attach_scope_recorder(mock_connection)

    login = await client.post(
        "/api/v1/auth/login", json={"username": "regular", "password": "secret"}
    )
    token = login.json()["access_token"]

    resp = await client.get(
        "/api/v1/connections/live_det_auth/object-details",
        params={"type": "host", "host": "secret-host"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    holder.assert_called_once_with(MonitoringScope(auth_user=regular_user.name))


@pytest.mark.asyncio
async def test_object_details_admin_sees_every_contacts_hosts(
    client, admin_token, mock_connection, monkeypatch, login
):
    """Admins must NOT be scoped — they see everything."""
    monkeypatch.setitem(state_service._connections, "live_det_admin", mock_connection)
    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    admin_token = await login("admin")
    mock_connection.get_host_details = AsyncMock(return_value=None)
    holder = _attach_scope_recorder(mock_connection)

    resp = await client.get(
        "/api/v1/connections/live_det_admin/object-details",
        params={"type": "host", "host": "any-host"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    holder.assert_called_once_with(UNSCOPED)


# ---------------------------------------------------------------------------
# GET /connections/{id}/groups/{type}/{name}/members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_members_hostgroup(client, admin_token, mock_connection, monkeypatch):
    from unittest.mock import AsyncMock

    mock_connection.get_group_member_states = AsyncMock(
        return_value=[
            {"host": "srv1", "service": "", "state": "DOWN", "output": "ping fail"},
            {
                "host": "srv2",
                "service": "",
                "state": "UP",
                "output": "PING OK",
                "acknowledged": True,
            },
        ]
    )
    monkeypatch.setitem(state_service._connections, "live_grp", mock_connection)

    resp = await client.get(
        "/api/v1/connections/live_grp/groups/hostgroup/web/members",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2
    assert body[0]["host"] == "srv1"
    assert body[0]["state"] == "DOWN"
    assert body[1]["acknowledged"] is True


@pytest.mark.asyncio
async def test_group_members_invalid_group_type(client, admin_token, mock_connection, monkeypatch):
    monkeypatch.setitem(state_service._connections, "live_grp2", mock_connection)
    resp = await client.get(
        "/api/v1/connections/live_grp2/groups/bogus/web/members",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    # Pydantic Literal rejects anything outside hostgroup/servicegroup → 422
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_group_members_unknown_connection(client, admin_token):
    resp = await client.get(
        "/api/v1/connections/ghost/groups/hostgroup/x/members",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    # Default is empty list — connection missing is non-fatal for this read-only endpoint.
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_group_members_admin_bypasses_authuser_filter(
    client, admin_token, mock_connection, monkeypatch, login
):
    """Admins / see_all users must see every member, not the authuser-scoped subset.

    Regression: scoping an admin to ``user.name`` clipped the response to 0
    rows when cmkadmin wasn't an explicit contact on any host. An admin's
    scope has no AuthUser — this test pins that behaviour.
    """
    from unittest.mock import AsyncMock

    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    admin_token = await login("admin")
    _attach_scope_recorder(mock_connection)
    mock_connection.get_group_member_states = AsyncMock(
        return_value=[{"host": "srv1", "service": "", "state": "UP", "output": ""}]
    )
    monkeypatch.setitem(state_service._connections, "live_admin", mock_connection)

    resp = await client.get(
        "/api/v1/connections/live_admin/groups/hostgroup/web/members",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 1
    # An admin caller sees every contact's objects.
    mock_connection.with_monitoring_scope.assert_called_once_with(UNSCOPED)


@pytest.mark.asyncio
async def test_group_members_non_admin_uses_authuser_filter(
    client, regular_user, mock_connection, monkeypatch, login
):
    """Non-admin users keep the AuthUser scope (CMK-side contact-group filter)."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("app.core.config.settings.checkmk_omd_root", "/tmp/dummy")  # nosec B108
    monkeypatch.setattr("app.integrations.checkmk.user_profile", lambda _n: {"roles": ["user"]})
    monkeypatch.setattr(
        "app.api.v1.deps.cmk_integration.profile_has_permission",
        lambda *_a, **_k: False,
    )
    _attach_scope_recorder(mock_connection)
    mock_connection.get_group_member_states = AsyncMock(return_value=[])
    monkeypatch.setitem(state_service._connections, "live_user", mock_connection)

    login = await client.post(
        "/api/v1/auth/login", json={"username": "regular", "password": "secret"}
    )
    user_token = login.json()["access_token"]

    resp = await client.get(
        "/api/v1/connections/live_user/groups/hostgroup/web/members",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200
    # AuthUser scope IS active for a regular user.
    mock_connection.with_monitoring_scope.assert_called_once_with(
        MonitoringScope(auth_user="regular")
    )


# ---------------------------------------------------------------------------
# host-action / service-action — target visibility gate
# ---------------------------------------------------------------------------


class _CommandConn:
    """Livestatus-like connection stub: records commands, fakes visibility."""

    def __init__(self, visible: bool) -> None:
        self._visible = visible
        self.sent: list[tuple[str, str | None]] = []

    async def send_command(self, command: str, site_id: str | None = None) -> None:
        self.sent.append((command, site_id))

    @asynccontextmanager
    async def with_monitoring_scope(self, scope: MonitoringScope) -> AsyncIterator[None]:
        yield

    async def host_visible(self, hostname: str, site_id: str | None = None) -> bool:
        return self._visible and site_id in (None, "central")

    async def service_visible(self, host: str, service: str, site_id: str | None = None) -> bool:
        return self._visible and site_id in (None, "central")


@pytest.mark.asyncio
async def test_host_action_rejected_when_target_not_visible(client, admin_token, monkeypatch):
    conn = _CommandConn(visible=False)
    monkeypatch.setitem(state_service._connections, "live_cmd", conn)
    resp = await client.post(
        "/api/v1/connections/live_cmd/host-action",
        json={"action": "acknowledge", "host_name": "h1", "comment": "x"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 404
    assert conn.sent == []


@pytest.mark.asyncio
async def test_a_command_to_a_site_outside_the_users_sites_is_refused(
    client, admin_token, monkeypatch
):
    conn = _CommandConn(visible=True)
    monkeypatch.setitem(state_service._connections, "live_cmd_site", conn)
    resp = await client.post(
        "/api/v1/connections/live_cmd_site/host-action",
        json={"action": "acknowledge", "host_name": "h1", "comment": "x", "site_id": "remote"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 404
    assert conn.sent == []


@pytest.mark.asyncio
async def test_service_action_sent_when_target_visible(client, admin_token, monkeypatch):
    conn = _CommandConn(visible=True)
    monkeypatch.setitem(state_service._connections, "live_cmd", conn)
    resp = await client.post(
        "/api/v1/connections/live_cmd/service-action",
        json={
            "action": "acknowledge",
            "host_name": "h1",
            "service_description": "CPU",
            "comment": "x",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 204
    assert len(conn.sent) == 1
    assert conn.sent[0][0].startswith("ACKNOWLEDGE_SVC_PROBLEM;h1;CPU;")
