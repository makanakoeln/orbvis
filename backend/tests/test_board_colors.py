"""Colors that end up in inline styles (Leaflet builds marker HTML as strings)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.board import (
    BoardConfig,
    BoardCreate,
    BoardObject,
    BoardObjectUpdate,
    BoardUpdate,
    LabelConfig,
)

_INJECTION = 'red" onmouseover="alert(1)'


def test_label_colors_drop_a_value_that_is_no_color() -> None:
    label = LabelConfig.model_validate({"color": _INJECTION, "background": "red;x:url(y)"})
    assert (label.color, label.background) == ("#ffffff", "transparent")


def test_label_colors_keep_a_legacy_rgb_color_as_hex() -> None:
    label = LabelConfig.model_validate(
        {"color": "rgb(255, 0, 16)", "background": "rgba(0,0,0,0.5)"}
    )
    assert (label.color, label.background) == ("#ff0010", "#00000080")


@pytest.mark.parametrize("field", ["label_border", "textbox_background", "textbox_border"])
def test_stored_object_colors_drop_a_value_that_is_no_color(field: str) -> None:
    obj = BoardObject.model_validate({"id": "o1", "type": "textbox", field: _INJECTION})
    assert getattr(obj, field) is None


@pytest.mark.parametrize("field", ["label_border", "textbox_background", "textbox_border"])
def test_object_update_refuses_a_value_that_is_no_color(field: str) -> None:
    with pytest.raises(ValidationError):
        BoardObjectUpdate.model_validate({field: _INJECTION})
    assert getattr(BoardObjectUpdate.model_validate({field: "#abc"}), field) == "#abc"


def test_stored_board_drops_a_background_color_that_is_no_color() -> None:
    cfg = BoardConfig.model_validate({"name": "b", "background_color": "#fff; background: url(x)"})
    assert cfg.background_color is None


@pytest.mark.parametrize("model", [BoardCreate, BoardUpdate])
def test_board_payload_refuses_a_background_color_that_is_no_color(
    model: type[BoardCreate] | type[BoardUpdate],
) -> None:
    payload = {"name": "b", "background_color": "#fff; background: url(x)"}
    with pytest.raises(ValidationError):
        model.model_validate(payload)
