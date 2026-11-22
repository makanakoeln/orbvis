"""URLs a board loads by itself, with the viewer's session, as soon as it shows."""

from __future__ import annotations

import pytest

from app.core.request_hosts import RequestHostsMiddleware, request_hosts
from app.schemas import _validators
from app.schemas._validators import validate_auto_load_url
from app.schemas.board import (
    BoardConfig,
    BoardCreate,
    BoardObject,
    BoardObjectUpdate,
    BoardUpdate,
    WorldmapView,
)
from app.schemas.presentation import PresentationView
from app.services import board_service
from app.services.board_limits import BoardLimitError


@pytest.fixture(autouse=True)
def _own_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _validators, "_own_host_names", lambda: frozenset({"mon.example", "cmk.example"})
    )


@pytest.mark.parametrize(
    ("kind", "url"),
    [
        ("tile", "https://{s}.tile.example/{z}/{x}/{y}.png"),
        ("tile", "/site/tiles/{z}/{x}/{y}.png"),
        ("graph", "https://grafana.example/anything.php?x=1"),
        ("graph", "/site/check_mk/graph_image.py?host=h"),
        ("graph", "https://mon.example:8443/site/check_mk/view.py?view_name=host"),
        ("graph", "/site/pnp4nagios/index.php/image?host=h&srv=s"),
        ("graph", "/site/grafana/render/d-solo/abc?panelId=2"),
        ("graph", "/site/nagvis/userfiles/images/graph.png"),
        ("image", "logo.png"),
        ("image", "https://cdn.example/avatar?id=7"),
        ("image", "https://cdn.example/logo.png?v=3"),
        ("image", "/site/check_mk/images/icon_host.png"),
    ],
)
def test_an_auto_loaded_url_that_names_no_page_of_the_site_passes(kind, url) -> None:
    assert validate_auto_load_url(kind, url) == url


@pytest.mark.parametrize(
    ("kind", "url"),
    [
        ("tile", "/site/check_mk/logout.py?{z}{x}{y}"),
        ("tile", "https://mon.example/site/check_mk/logout.py?{z}"),
        ("tile", "https://t.example/{z}/{x}/{y}.png?u={username}"),
        ("tile", "https://{z}.t.example/{x}/{y}.png"),
        ("tile", "/site/check_mk/logout.py{r}?x={z}"),
        ("tile", "/site/orbvis/api/v1/boards?{z}{x}{y}"),
        ("graph", "http://2130706433/site/check_mk/logout.py"),
        ("graph", "http://0x7f.1/site/check_mk/logout.py"),
        ("graph", "http://%6Don.example/site/check_mk/logout.py"),
        ("graph", "http://\uff4don.example/site/check_mk/logout.py"),
        ("tile", "https://{s}mk.example/site/check_mk/logout.py"),
        ("graph", "/site/check_mk/logout.py"),
        ("graph", "https://MON.example./site/check_mk/logout.py"),
        ("graph", "/site/check_mk/wato.py/view.py"),
        ("graph", "/site/check_mk/wato.py/check_mk/view.py"),
        ("graph", "/site/nagvis/ajax_handler.php/grafana/d/x"),
        ("graph", "http:/site/check_mk/logout.py"),
        ("graph", "view.py?view_name=host"),
        ("image", "images/logo.png"),
        ("graph", "/site/check_mk\\logout.py"),
        ("graph", "/site/orbvis/boards/%62ackgrounds/a.png"),
        ("graph", "mailto:ops@example.com"),
        ("image", ".."),
        ("image", "/site/check_mk/logout.py/x.png"),
        ("image", "https://mon.example/site/check_mk/view.py?a.png"),
        ("image", "/site/orbvis/boards/backgrounds/other.png"),
    ],
)
def test_an_auto_loaded_url_naming_a_page_or_a_background_is_refused(kind, url) -> None:
    with pytest.raises(ValueError):
        validate_auto_load_url(kind, url)


@pytest.fixture
def boards_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.board_service.settings.boards_dir", str(tmp_path))
    return tmp_path


def _graph(url: str) -> BoardObject:
    return BoardObject.model_validate({"id": "g", "type": "graph", "graph_url": url})


def test_a_stored_url_stays_and_only_a_new_one_is_checked(boards_dir) -> None:
    legacy = "/site/check_mk/index.py"
    cfg = BoardConfig(name="b", objects=[_graph(legacy)])
    (boards_dir / "b.json").write_text(cfg.model_dump_json())
    board_service.update_object("b", "g", BoardObjectUpdate(x=10))
    assert board_service.get_board("b").objects[0].graph_url == legacy
    with pytest.raises(BoardLimitError):
        board_service.update_object("b", "g", BoardObjectUpdate(graph_url="/s/check_mk/logout.py"))


def test_a_clone_keeps_the_urls_of_its_source(boards_dir) -> None:
    cfg = BoardConfig(name="src", objects=[_graph("/site/check_mk/index.py")])
    (boards_dir / "src.json").write_text(cfg.model_dump_json())
    clone = board_service.clone_board("src", "dst")
    assert clone.objects[0].graph_url == "/site/check_mk/index.py"


def test_a_new_board_is_held_to_the_rule(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="b"))
    with pytest.raises(BoardLimitError):
        board_service.add_object("b", _graph("/site/check_mk/logout.py"))


def test_an_import_drops_a_url_it_would_refuse(boards_dir) -> None:
    data = BoardConfig(name="imp", objects=[_graph("/site/check_mk/logout.py")]).model_dump()
    assert board_service.import_board(data).objects[0].graph_url is None


def test_a_url_kept_as_a_graph_is_not_let_in_as_a_tile(boards_dir) -> None:
    legacy = "/site/check_mk/index.py"
    cfg = BoardConfig(name="b", objects=[_graph(legacy)])
    (boards_dir / "b.json").write_text(cfg.model_dump_json())
    with pytest.raises(BoardLimitError):
        board_service.update_board(
            "b", BoardUpdate(view=WorldmapView(type="worldmap", tile_url=legacy))
        )


def test_a_data_element_icon_is_held_to_the_image_rule(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="p"))
    view = PresentationView.model_validate(
        {
            "type": "presentation",
            "elements": [
                {"id": "d", "kind": "data", "display": {"image": "/s/check_mk/logout.py"}}
            ],
        }
    )
    with pytest.raises(BoardLimitError):
        board_service.update_board("p", BoardUpdate(view=view))


def test_a_url_naming_the_host_the_request_came_by_is_this_site() -> None:
    url = "https://monitoring.corp/site/check_mk/logout.py"
    assert validate_auto_load_url("graph", url) == url
    token = request_hosts.set(("Monitoring.corp",))
    try:
        with pytest.raises(ValueError):
            validate_auto_load_url("graph", url)
    finally:
        request_hosts.reset(token)


@pytest.mark.asyncio
async def test_the_middleware_records_the_request_hosts() -> None:
    seen: list[tuple[str, ...]] = []

    async def app(scope, receive, send) -> None:
        seen.append(request_hosts.get())

    headers = [
        (b"host", b"127.0.0.1:8422"),
        (b"x-forwarded-host", b"mon.corp, [::1]:443"),
        (b"x-forwarded-server", b"fe80::1"),
    ]
    await RequestHostsMiddleware(app)({"type": "http", "headers": headers}, None, None)
    assert seen == [("127.0.0.1", "mon.corp", "::1", "fe80::1")]
    assert request_hosts.get() == ()


def test_a_url_kept_in_one_field_is_not_let_into_a_new_one(boards_dir) -> None:
    legacy = "/site/check_mk/index.py"
    cfg = BoardConfig(name="b", objects=[_graph(legacy)])
    (boards_dir / "b.json").write_text(cfg.model_dump_json())
    copy = BoardObject.model_validate({"id": "g2", "type": "graph", "graph_url": legacy})
    with pytest.raises(BoardLimitError):
        board_service.add_object("b", copy)
