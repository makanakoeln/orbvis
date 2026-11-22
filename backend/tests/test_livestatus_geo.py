"""Host coordinates from labels or custom variables, as Livestatus returns them."""

from __future__ import annotations

import pytest

from app.connections.livestatus import _resolve_host_coords, _to_coords


@pytest.mark.parametrize(
    ("lat", "lng", "expected"),
    [
        pytest.param("48.1", "-0.5", (48.1, -0.5), id="decimal"),
        pytest.param("90", "-180", (90.0, -180.0), id="bounds"),
        pytest.param(" 48.1 ", "11.5", (48.1, 11.5), id="padded"),
        pytest.param(".5", "+1.", (0.5, 1.0), id="short-forms"),
        pytest.param("nan", "11.5", None, id="nan"),
        pytest.param("48.1", "inf", None, id="inf"),
        pytest.param("1e1", "11.5", None, id="exponent"),
        pytest.param("48_1", "11.5", None, id="underscore"),
        pytest.param("90.1", "11.5", None, id="lat-out-of-range"),
        pytest.param("48.1", "180.5", None, id="lng-out-of-range"),
        pytest.param(None, "11.5", None, id="missing"),
        pytest.param("٤٨", "11.5", None, id="non-ascii-digits"),
    ],
)
def test_to_coords(lat: object, lng: object, expected: tuple[float, float] | None) -> None:
    assert _to_coords(lat, lng) == expected


def test_labels_win_over_custom_variables() -> None:
    labels: dict[str, object] = {"orbvis_lat": "1", "orbvis_lng": "2"}
    assert _resolve_host_coords(labels, ["LAT", "LONG"], ["3", "4"]) == (1.0, 2.0)


def test_invalid_labels_fall_back_to_custom_variables() -> None:
    labels: dict[str, object] = {"orbvis_lat": "nan", "orbvis_lng": "2"}
    assert _resolve_host_coords(labels, ["LAT", "LONG"], ["3", "4"]) == (3.0, 4.0)


def test_nothing_usable_yields_none() -> None:
    assert _resolve_host_coords({}, ["LAT", "LONG"], ["inf", "4"]) is None
