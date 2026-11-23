"""Unit tests for the CMK-version-agnostic site_config helpers."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.integrations import checkmk_sites
from app.integrations.checkmk_sites import (
    _encode_socket_for_livestatus,
    _filter_enabled,
    _is_single_local_site,
    _site_config_for_livestatus,
)

LIVESTATUS_SOCK = "/omd/sites/test/tmp/run/live"


def test_filter_enabled_drops_disabled() -> None:
    raw = {
        "a": {"socket": ("local", None)},
        "b": {"socket": ("local", None), "disabled": True},
        "c": {"socket": ("local", None), "disabled": False},
    }
    out = _filter_enabled(raw)
    assert set(out) == {"a", "c"}


def test_filter_enabled_returns_copies() -> None:
    raw = {"a": {"socket": ("local", None), "alias": "A"}}
    out = _filter_enabled(raw)
    out["a"]["alias"] = "X"
    assert raw["a"]["alias"] == "A"


def test_is_single_local_site_empty() -> None:
    assert _is_single_local_site({}, LIVESTATUS_SOCK) is True


def test_is_single_local_site_multiple() -> None:
    sites = {
        "a": {"socket": ("local", None)},
        "b": {"socket": ("local", None)},
    }
    assert _is_single_local_site(sites, LIVESTATUS_SOCK) is False


def test_is_single_local_site_one_local() -> None:
    sites = {"a": {"socket": ("local", None)}}
    assert _is_single_local_site(sites, LIVESTATUS_SOCK) is True


def test_is_single_local_site_unix_matching_path() -> None:
    sites = {"a": {"socket": ("unix", {"path": LIVESTATUS_SOCK})}}
    assert _is_single_local_site(sites, LIVESTATUS_SOCK) is True


def test_is_single_local_site_unix_other_path() -> None:
    sites = {"a": {"socket": ("unix", {"path": "/some/other/socket"})}}
    assert _is_single_local_site(sites, LIVESTATUS_SOCK) is False


def test_is_single_local_site_remote_tcp() -> None:
    sites = {"a": {"socket": ("tcp", {"address": ("10.0.0.1", 6557), "tls": ("plain_text", {})})}}
    assert _is_single_local_site(sites, LIVESTATUS_SOCK) is False


def test_encode_socket_local() -> None:
    assert (
        _encode_socket_for_livestatus("s", {"socket": ("local", None)}, LIVESTATUS_SOCK)
        == f"unix:{LIVESTATUS_SOCK}"
    )


def test_encode_socket_unix() -> None:
    spec = {"socket": ("unix", {"path": "/x"})}
    assert _encode_socket_for_livestatus("s", spec, LIVESTATUS_SOCK) == "unix:/x"


def test_encode_socket_tcp() -> None:
    spec = {
        "socket": ("tcp", {"address": ("1.2.3.4", 6557), "tls": ("plain_text", {})}),
    }
    assert _encode_socket_for_livestatus("s", spec, LIVESTATUS_SOCK) == "tcp:1.2.3.4:6557"


def test_encode_socket_proxy() -> None:
    spec = {"socket": ("local", None), "proxy": {}}
    assert (
        _encode_socket_for_livestatus("remote", spec, LIVESTATUS_SOCK)
        == f"unix:{LIVESTATUS_SOCK}proxy/remote"
    )


def test_site_config_includes_tls_for_tcp() -> None:
    spec = {
        "socket": ("tcp", {"address": ("1.2.3.4", 6557), "tls": ("plain_text", {})}),
        "alias": "Remote",
    }
    out = _site_config_for_livestatus("r", spec, LIVESTATUS_SOCK)
    assert out["tls"] == ("plain_text", {})
    assert out["socket"] == "tcp:1.2.3.4:6557"
    assert out["alias"] == "Remote"


_SITES_MK = """
sites.update({
    'central': {'socket': ('local', None)},
    'remote1': {'socket': ('tcp', {'address': ('remote1.example.com', 6557), 'tls': ('plain_text', {})})},
    'remote6': {'socket': ('tcp6', {'address': ('fd00::1', 6557), 'tls': ('plain_text', {})})},
})
"""

_DNS = {
    "remote1.example.com": frozenset({"10.0.0.5"}),
    "10.0.0.5": frozenset({"10.0.0.5"}),
    "localhost": frozenset({"127.0.0.1"}),
    "127.0.0.1": frozenset({"127.0.0.1"}),
}


@pytest.fixture
def omd_site(tmp_path, monkeypatch):
    mk = tmp_path / "etc" / "check_mk" / "multisite.d" / "sites.mk"
    mk.parent.mkdir(parents=True)
    mk.write_text(_SITES_MK)
    conf = tmp_path / "etc" / "omd" / "site.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("CONFIG_LIVESTATUS_TCP='on'\nCONFIG_LIVESTATUS_TCP_PORT='6559'\n")
    monkeypatch.setattr(settings, "checkmk_omd_root", str(tmp_path))
    monkeypatch.setattr(settings, "checkmk_site", "central")
    monkeypatch.setattr(checkmk_sites, "_addresses", lambda host: _DNS.get(host, frozenset()))


@pytest.mark.parametrize(
    ("host", "port", "site"),
    [
        ("remote1.example.com", 6557, "remote1"),
        ("REMOTE1.example.com.", 6557, "remote1"),
        ("10.0.0.5", 6557, "remote1"),
        ("[fd00::1]", 6557, "remote6"),
        ("fd00:0::1", 6557, "remote6"),
        ("localhost", 6559, "central"),
        ("127.0.0.1", 6559, "central"),
        ("[::1]", 6559, "central"),
        ("localhost.", 6559, "central"),
        ("remote1.example.com", 6558, None),
        ("localhost", 6557, None),
        ("unknown.example.com", 6557, None),
    ],
)
def test_site_at_finds_the_site_however_its_address_is_spelled(omd_site, host, port, site):
    assert checkmk_sites.site_at(host, port) == site


def test_site_at_leaves_names_for_ips_to_a_resolving_call(omd_site) -> None:
    assert checkmk_sites.site_at("10.0.0.5", 6557, resolve=False) is None
    assert checkmk_sites.site_at("REMOTE1.example.com", 6557, resolve=False) == "remote1"
    assert checkmk_sites.site_at("127.0.0.1", 6559, resolve=False) == "central"


def test_the_own_port_counts_only_while_livestatus_tcp_is_on(omd_site, tmp_path) -> None:
    (tmp_path / "etc" / "omd" / "site.conf").write_text(
        "CONFIG_LIVESTATUS_TCP='off'\nCONFIG_LIVESTATUS_TCP_PORT='6559'\n"
    )
    assert checkmk_sites.site_at("localhost", 6559) is None


def test_a_failed_lookup_is_tried_again(monkeypatch) -> None:
    answers = [OSError("resolver down"), [(0, 0, 0, "", ("10.0.0.5", 0))]]

    def lookup(*_args, **_kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(checkmk_sites.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(checkmk_sites, "_resolved", {})
    assert checkmk_sites._addresses("remote1.example.com") == frozenset()
    assert checkmk_sites._addresses("remote1.example.com") == frozenset({"10.0.0.5"})
    assert checkmk_sites._addresses("remote1.example.com") == frozenset({"10.0.0.5"})
