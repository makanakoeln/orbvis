"""REST credentials stay with their connection's site and out of logs."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.connections import livestatus as ls_mod
from app.connections.livestatus import LivestatusConnection
from app.schemas import _validators
from app.schemas._validators import credentialed_url_allowed
from app.schemas.connection import ConnectionConfig
from app.services import connection_service

_SECRET = "s3cr3t-value"


def _conn(url: str, host: str | None = None) -> LivestatusConnection:
    return LivestatusConnection(
        socket_path="/dev/null",
        host=host,
        tls=False,
        checkmk_url=url,
        automation_user="automation",
        automation_secret=_SECRET,
    )


@pytest.mark.parametrize(
    "url", ["http://169.254.169.254./x", "http://[::ffff:169.254.169.254]/x", "http://METADATA/x"]
)
def test_metadata_host_is_blocked_in_every_spelling(url: str) -> None:
    with pytest.raises(ValidationError):
        ConnectionConfig.model_validate({"id": "c", "socket_path": "/tmp/l", "checkmk_url": url})  # nosec B108


def test_an_unbound_stored_url_gets_no_credentials() -> None:
    assert _conn("https://elsewhere.example/site/check_mk")._cmk_base_and_auth() is None
    assert _conn("https://h.example/s/check_mk", host="h.example")._cmk_base_and_auth() is not None
    base_auth = _conn("/site/check_mk")._cmk_base_and_auth()
    assert base_auth == ("http://127.0.0.1/site/check_mk", f"Bearer automation {_SECRET}")


@pytest.mark.asyncio
async def test_the_own_site_is_reached_past_any_proxy() -> None:
    conn = _conn("/site/check_mk")
    async with conn._rest_client("http://127.0.0.1/site/check_mk") as local:
        assert local._trust_env is False
    async with conn._rest_client("https://remote.example/site/check_mk") as remote:
        assert remote._trust_env is True


def test_rest_calls_trust_the_site_cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _conn("/site/check_mk")
    assert conn._rest_tls is True
    ca = tmp_path / "ca-certificates.crt"
    ca.write_text("")
    conn._ss_ca_file = str(ca)
    loaded: list[str] = []
    monkeypatch.setattr(ls_mod, "_trusted_cas", lambda f, _m: loaded.append(f) or "ctx")
    assert conn._rest_tls == "ctx"
    assert loaded == [str(ca)]
    conn._verify_ssl = False
    assert conn._rest_tls is False


def test_a_connection_repr_holds_no_secret() -> None:
    cfg = ConnectionConfig(
        id="c",
        socket_path="/tmp/l",  # nosec B108
        automation_secret=_SECRET,
        icinga2_password=_SECRET,
    )
    assert _SECRET not in repr(cfg)


def test_an_invalid_stored_connection_logs_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "connections.json"
    path.write_text(
        json.dumps([{"id": "c", "socket_path": "/tmp/l", "automation_secret": _SECRET * 100}])
    )  # nosec B108
    monkeypatch.setattr(connection_service.settings, "connections_file", str(path))
    with caplog.at_level(logging.WARNING):
        assert connection_service.load_all() == []
    assert "automation_secret" in caplog.text
    assert _SECRET not in caplog.text


def test_a_socket_connection_may_name_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_validators, "_own_host_names", lambda: frozenset({"mon.example"}))
    assert credentialed_url_allowed("https://MON.example./site/check_mk", None)
    assert not credentialed_url_allowed("https://mon.example.evil/site/check_mk", None)


def test_an_ipv6_host_matches_its_url() -> None:
    assert credentialed_url_allowed("https://[fd00::5]/site/check_mk", "[fd00::5]")
    assert credentialed_url_allowed("https://[fd00:0::5]/site/check_mk", "fd00::5")
