"""Background images: random names, kept to their board, cleaned up with it."""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time

import pytest

from app import main
from app.schemas.board import BoardConfig, BoardCreate, BoardUpdate
from app.services import board_backgrounds, board_service
from app.services.board_limits import BoardLimitError

_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xfc\xcf\xc0P\x0f\x00\x05\x01\x01\x02\xa0\xb5\xe1+\x00\x00\x00\x00IEND\xaeB`\x82"
)
_UPLOAD = re.compile(r"(?P<board>[\w-]+)\.[\w-]{22}\.png")


@pytest.fixture
def boards_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.boards_dir", str(tmp_path))
    (tmp_path / "backgrounds").mkdir()
    return tmp_path


def _upload(client, token, board: str):
    return client.post(
        f"/api/v1/boards/{board}/background",
        files={"file": ("x.png", _PNG, "image/png")},
        headers={"Authorization": f"Bearer {token}"},
    )


def _files(boards_dir) -> set[str]:
    return {p.name for p in (boards_dir / "backgrounds").iterdir()}


@pytest.mark.asyncio
async def test_a_clone_gets_its_own_copy_that_outlives_a_new_upload_on_the_source(
    client, admin_token, boards_dir
) -> None:
    board_service.create_board(BoardCreate(name="a"))
    first = (await _upload(client, admin_token, "a")).json()["filename"]
    clone = board_service.clone_board("a", "b")
    assert _UPLOAD.fullmatch(clone.background_image or "")["board"] == "b"
    await _upload(client, admin_token, "a")
    assert first not in _files(boards_dir)
    assert clone.background_image in _files(boards_dir)


@pytest.mark.asyncio
async def test_a_failed_upload_keeps_the_old_background(
    client, admin_token, boards_dir, monkeypatch
) -> None:
    board_service.create_board(BoardCreate(name="a"))
    first = (await _upload(client, admin_token, "a")).json()["filename"]

    def refuse(*_args, **_kwargs):
        raise BoardLimitError("full")

    monkeypatch.setattr(board_service, "_save_board", refuse)
    assert (await _upload(client, admin_token, "a")).status_code == 400
    assert _files(boards_dir) == {first}


@pytest.mark.asyncio
async def test_a_board_called_demo_leaves_the_shipped_demo_background(
    client, admin_token, boards_dir
) -> None:
    (boards_dir / "backgrounds" / "demo.svg").write_text("<svg/>")
    board_service.create_board(BoardCreate(name="demo"))
    name = (await _upload(client, admin_token, "demo")).json()["filename"]
    assert _files(boards_dir) == {"demo.svg", name}
    board_service.delete_board("demo")
    assert _files(boards_dir) == {"demo.svg"}


def test_deleting_a_board_keeps_files_it_did_not_upload(boards_dir) -> None:
    # A NagVis map image put there by hand, named like the board.
    (boards_dir / "backgrounds" / "netz.png").write_bytes(_PNG)
    cfg = BoardConfig(name="netz", background_image="netz.png")
    (boards_dir / "netz.json").write_text(cfg.model_dump_json())
    board_service.delete_board("netz")
    assert _files(boards_dir) == {"netz.png"}


def test_nothing_is_deleted_while_a_board_file_is_unreadable(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="a"))
    upload = board_backgrounds.write_new("a", _PNG, ".png")
    (boards_dir / "broken.json").write_text("{")
    board_service.delete_board("a")
    assert _files(boards_dir) == {upload}


def test_changing_the_background_another_way_removes_the_old_upload(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="a"))
    old = board_service.set_background("a", _PNG, ".png").background_image
    board_service.update_board("a", BoardUpdate(background_image=None))
    assert old not in _files(boards_dir)


def test_reimporting_a_map_whose_image_was_renamed_keeps_the_background(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="foo"))
    current = board_service.set_background("foo", _PNG, ".png").background_image
    data = BoardConfig(name="foo", background_image="foo.png").model_dump()
    assert board_service.import_board(data, overwrite=True).background_image == current


def test_a_board_may_not_take_the_upload_of_another_board(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="a"))
    board_service.create_board(BoardCreate(name="b"))
    theirs = board_backgrounds.new_name("a", ".png")
    with pytest.raises(BoardLimitError):
        board_service.update_board("b", BoardUpdate(background_image=theirs))
    # Names without an owner, such as a NagVis map image, may be shared.
    board_service.update_board("b", BoardUpdate(background_image="a.png"))


def test_an_import_drops_the_upload_of_another_board(boards_dir) -> None:
    board_service.create_board(BoardCreate(name="a"))
    theirs = board_backgrounds.new_name("a", ".png")
    data = BoardConfig(name="b", background_image=theirs).model_dump()
    assert board_service.import_board(data).background_image is None


def test_old_upload_names_get_random_ones_once(boards_dir) -> None:
    bg = boards_dir / "backgrounds"
    for name, image in [("a", "a.png"), ("b", "shared.png"), ("c", "shared.png"), ("d", "x.png")]:
        (boards_dir / f"{name}.json").write_text(
            json.dumps({"name": name, "background_image": image})
        )
        (bg / image).write_bytes(_PNG)
    board_backgrounds.rename_guessable(boards_dir)

    renamed = json.loads((boards_dir / "a.json").read_text())["background_image"]
    assert _UPLOAD.fullmatch(renamed)["board"] == "a"
    assert _files(boards_dir) == {renamed, "shared.png", "x.png"}
    assert json.loads((boards_dir / "b.json").read_text())["background_image"] == "shared.png"

    (boards_dir / "e.json").write_text(json.dumps({"name": "e", "background_image": "e.png"}))
    (bg / "e.png").write_bytes(_PNG)
    board_backgrounds.rename_guessable(boards_dir)
    assert "e.png" in _files(boards_dir)


@pytest.mark.asyncio
async def test_a_background_is_kept_out_of_shared_caches(client) -> None:
    path = main._bg_dir / f"t.{secrets.token_urlsafe(16)}.png"
    path.write_bytes(_PNG)
    try:
        resp = await client.get(f"/boards/backgrounds/{path.name}")
    finally:
        path.unlink()
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, max-age=86400"


def test_a_failed_rename_is_tried_again_on_the_next_start(boards_dir, monkeypatch) -> None:
    (boards_dir / "a.json").write_text(json.dumps({"name": "a", "background_image": "a.png"}))
    (boards_dir / "z.json").write_text(json.dumps({"name": "z", "background_image": ["x"]}))
    (boards_dir / "backgrounds" / "a.png").write_bytes(_PNG)

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(board_backgrounds, "_write_board", full)
    board_backgrounds.rename_guessable(boards_dir)
    assert _files(boards_dir) == {"a.png"}
    monkeypatch.undo()
    monkeypatch.setattr("app.core.config.settings.boards_dir", str(boards_dir))
    board_backgrounds.rename_guessable(boards_dir)
    assert "a.png" not in _files(boards_dir)


def test_a_worker_waits_for_a_rename_another_one_runs(boards_dir) -> None:
    lock = boards_dir / ".backgrounds-renamed.lock"
    lock.touch()
    (boards_dir / "a.json").write_text(json.dumps({"name": "a", "background_image": "a.png"}))
    (boards_dir / "backgrounds" / "a.png").write_bytes(_PNG)
    threading.Timer(0.3, lock.unlink).start()
    started = time.monotonic()
    board_backgrounds.rename_guessable(boards_dir)
    assert time.monotonic() - started >= 0.3
    # The other worker renames; this one leaves the files alone.
    assert _files(boards_dir) == {"a.png"}


def test_a_lock_left_by_a_dead_start_is_cleared(boards_dir) -> None:
    lock = boards_dir / ".backgrounds-renamed.lock"
    lock.touch()
    os.utime(lock, (0, 0))
    (boards_dir / "a.json").write_text(json.dumps({"name": "a", "background_image": "a.png"}))
    (boards_dir / "backgrounds" / "a.png").write_bytes(_PNG)
    board_backgrounds.rename_guessable(boards_dir)
    assert "a.png" not in _files(boards_dir)
    assert not lock.exists()


def test_an_old_upload_shared_with_a_clone_gives_each_board_its_own_copy(boards_dir) -> None:
    for name in ("a", "b"):
        (boards_dir / f"{name}.json").write_text(
            json.dumps({"name": name, "background_image": "a.png"})
        )
    (boards_dir / "backgrounds" / "a.png").write_bytes(_PNG)
    board_backgrounds.rename_guessable(boards_dir)
    shown = {
        n: json.loads((boards_dir / f"{n}.json").read_text())["background_image"]
        for n in ("a", "b")
    }
    assert {n: _UPLOAD.fullmatch(bg)["board"] for n, bg in shown.items()} == {"a": "a", "b": "b"}
    assert _files(boards_dir) == set(shown.values())


@pytest.mark.asyncio
async def test_a_bulk_delete_keeps_what_a_board_it_could_not_delete_shows(
    client, admin_token, boards_dir, monkeypatch
) -> None:
    board_service.create_board(BoardCreate(name="a"))
    upload = board_service.set_background("a", _PNG, ".png").background_image
    cfg = BoardConfig(name="x", background_image=upload)
    (boards_dir / "x.json").write_text(cfg.model_dump_json())
    monkeypatch.setattr("app.api.v1.boards.can_edit_board", lambda _user, name: name != "x")
    resp = await client.post(
        "/api/v1/boards/bulk-delete",
        json={"names": ["a", "x"]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.json()["deleted"] == ["a"]
    assert upload in _files(boards_dir)


def test_a_file_that_cannot_be_removed_does_not_fail_the_change(boards_dir, monkeypatch) -> None:
    board_service.create_board(BoardCreate(name="a"))
    board_service.set_background("a", _PNG, ".png")

    def refuse(*_args, **_kwargs):
        raise PermissionError("owned by root")

    monkeypatch.setattr("pathlib.Path.unlink", refuse)
    assert board_service.set_background("a", None).background_image is None


def test_half_written_uploads_are_swept(boards_dir) -> None:
    (boards_dir / "backgrounds" / ".a.x1y2.tmp").write_bytes(b"half")
    board_backgrounds.sweep_temp_files()
    assert _files(boards_dir) == set()
