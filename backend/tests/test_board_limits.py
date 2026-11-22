"""Limits a board keeps when it is written; stored boards keep loading."""

from __future__ import annotations

import json
import math

import pytest
from pydantic import ValidationError

from app.schemas.board import (
    BoardConfig,
    BoardCreate,
    BoardObject,
    BoardObjectUpdate,
    BoardUpdate,
    WorldmapView,
)
from app.services import board_limits, board_service
from app.services.board_limits import BoardLimitError


@pytest.fixture
def boards_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.board_service.settings.boards_dir", str(tmp_path))
    monkeypatch.setattr("app.api.v1.boards.settings.boards_dir", str(tmp_path))
    return tmp_path


def _obj(i: int, **extra: object) -> BoardObject:
    return BoardObject.model_validate(
        {"id": f"o{i}", "type": "host", "host_name": f"h{i}", **extra}
    )


def test_an_object_beyond_the_count_limit_is_refused(boards_dir, monkeypatch) -> None:
    monkeypatch.setattr(board_limits, "MAX_OBJECTS", 2)
    board_service.create_board(BoardCreate(name="b"))
    board_service.add_object("b", _obj(1))
    board_service.add_object("b", _obj(2))
    with pytest.raises(BoardLimitError):
        board_service.add_object("b", _obj(3))
    assert len(board_service.get_board("b").objects) == 2


def test_the_size_is_tracked_per_object_change(boards_dir, monkeypatch) -> None:
    board_service.create_board(BoardCreate(name="b"))
    for i in range(3):
        board_service.add_object("b", _obj(i))
    board_service.update_object("b", "o1", BoardObjectUpdate(host_name="x" * 500))
    tracked = board_service._SIZES["b"]
    measured = board_limits.json_size(board_service.get_board("b"))
    assert abs(tracked - measured) <= 8
    monkeypatch.setattr(board_limits, "MAX_BOARD_BYTES", tracked + 100)
    with pytest.raises(BoardLimitError):
        board_service.update_object("b", "o1", BoardObjectUpdate(host_name="y" * 1000))


def test_a_lone_surrogate_is_refused_before_it_is_stored(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="b"))
    with pytest.raises(BoardLimitError):
        board_service.add_object("b", _obj(1, label={"text": "\ud800"}))
    assert board_service.get_board("b").objects == []


@pytest.mark.parametrize(
    "extra",
    [
        {"bundle_hosts": ["h"] * (board_limits.MAX_BUNDLE_HOSTS + 1)},
        {"bundle_hosts": ["ok", "bad\nFilter: x"]},
        {"type": "dyngroup", "object_filter": "Filter: name = " + "x" * (64 * 1024)},
    ],
)
def test_bundles_and_filters_are_bounded(extra: dict[str, object]) -> None:
    cfg = BoardConfig(name="b", objects=[_obj(1, **extra)])
    with pytest.raises(BoardLimitError):
        board_limits.check_board(board_limits.measure(cfg, board_limits.json_size(cfg)))


def test_the_bundle_hosts_of_a_board_are_bounded_in_all(monkeypatch) -> None:
    monkeypatch.setattr(board_limits, "MAX_BUNDLE_HOSTS_TOTAL", 3)
    cfg = BoardConfig(name="b", objects=[_obj(i, bundle_hosts=["a", "b"]) for i in range(2)])
    with pytest.raises(BoardLimitError):
        board_limits.check_board(board_limits.measure(cfg, board_limits.json_size(cfg)))


def test_a_stored_board_beyond_a_limit_still_loads(boards_dir, monkeypatch) -> None:
    monkeypatch.setattr(board_limits, "MAX_OBJECTS", 1)
    cfg = BoardConfig(name="big", objects=[_obj(1), _obj(2)])
    (boards_dir / "big.json").write_text(cfg.model_dump_json())
    assert len(board_service.get_board("big").objects) == 2


@pytest.mark.asyncio
async def test_the_api_answers_a_limit_with_400(client, admin_token, boards_dir, monkeypatch):
    monkeypatch.setattr(board_limits, "MAX_OBJECTS", 0)
    auth = {"Authorization": f"Bearer {admin_token}"}
    await client.post("/api/v1/boards", json={"name": "b"}, headers=auth)
    resp = await client.post(
        "/api/v1/boards/b/objects", json={"id": "o1", "type": "host"}, headers=auth
    )
    assert resp.status_code == 400
    assert "objects" in resp.json()["detail"]


def test_a_geo_view_is_mended_not_refused() -> None:
    view = WorldmapView.model_validate(json.loads('{"lat": NaN, "lng": 541.5, "zoom": 99}'))
    assert (view.lat, view.lng, view.zoom) == (51.0, -178.5, 20)


@pytest.mark.parametrize(
    ("lat", "lng", "expected"),
    [(math.inf, -190.0, (None, None)), (95.0, 180.0, (None, None)), (48.1, 191.5, (48.1, -168.5))],
)
def test_object_coordinates_leaflet_cannot_place_are_dropped(
    lat: float, lng: float, expected: tuple[float | None, float | None]
) -> None:
    obj = _obj(1, lat=lat, lng=lng)
    assert (obj.lat, obj.lng) == expected


@pytest.mark.parametrize("update", [{"lat": 95.0, "lng": 11.0}, {"lat": 48.0, "lng": math.nan}])
def test_an_object_update_with_a_coordinate_out_of_range_is_refused(
    update: dict[str, float],
) -> None:
    with pytest.raises(ValidationError):
        BoardObjectUpdate.model_validate(update)


@pytest.fixture
def oversized(boards_dir, monkeypatch):
    cfg = BoardConfig(name="big", objects=[_obj(i) for i in range(4)])
    (boards_dir / "big.json").write_text(cfg.model_dump_json())
    monkeypatch.setattr(board_limits, "MAX_OBJECTS", 2)
    return "big"


def test_a_board_over_a_limit_can_be_brought_back_within_it(oversized) -> None:
    assert board_service.delete_object(oversized, "o0")
    board_service.update_object(oversized, "o1", BoardObjectUpdate(host_name="renamed"))
    board_service.update_board(oversized, BoardUpdate(alias="still editable"))
    board_service.reorder_boards([(oversized, 7)])
    with pytest.raises(BoardLimitError):
        board_service.add_object(oversized, _obj(9))
    assert len(board_service.get_board(oversized).objects) == 3


def test_a_stored_lone_surrogate_is_mended_so_the_board_stays_editable(boards_dir) -> None:
    (boards_dir / "s.json").write_text(
        '{"name": "s", "objects": [{"id": "o1", "type": "textbox", "label": {"text": "a\\ud800b"}}]}'
    )
    cfg = board_service.get_board("s")
    assert cfg.objects[0].label.text == "a\ufffdb"
    board_service.update_object("s", "o1", BoardObjectUpdate(x=5))
