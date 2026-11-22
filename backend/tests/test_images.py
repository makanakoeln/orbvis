"""Image library API tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.routing import Mount

from app.main import UPLOAD_CSP, UploadStaticFiles, app

# A 1x1 transparent PNG that passes the magic-byte image check.
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6300010000000500010d0a2db40000000049454e44ae426082"
)


def _patch_dirs(monkeypatch, tmp_path: Path) -> Path:
    """Point boards_dir at tmp_path; the images dir lives next to it."""
    boards = tmp_path / "boards"
    boards.mkdir()
    monkeypatch.setattr("app.core.config.settings.boards_dir", str(boards))
    monkeypatch.setattr("app.services.board_service.settings.boards_dir", str(boards))
    monkeypatch.setattr("app.api.v1.boards.settings.boards_dir", str(boards))
    monkeypatch.setattr("app.api.v1.images.settings.boards_dir", str(boards))
    images = tmp_path / "images"
    images.mkdir()
    return images


def _patch_builtin_dir(monkeypatch, builtins: Path) -> None:
    """Patch the built-in icon directory used to flag built-in images."""
    monkeypatch.setattr("app.api.v1.images._BUILTIN_DIR", builtins)


@pytest.mark.asyncio
async def test_list_marks_builtins(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    builtins = tmp_path / "builtin"
    builtins.mkdir()
    (builtins / "shipped.png").write_bytes(_PNG_BYTES)
    _patch_builtin_dir(monkeypatch, builtins)

    (images_dir / "shipped.png").write_bytes(_PNG_BYTES)
    (images_dir / "user.png").write_bytes(_PNG_BYTES)

    response = await client.get(
        "/api/v1/images", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 200
    by_name = {entry["name"]: entry for entry in response.json()}
    assert by_name["shipped.png"]["builtin"] is True
    assert by_name["user.png"]["builtin"] is False


@pytest.mark.asyncio
async def test_delete_builtin_is_forbidden(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    builtins = tmp_path / "builtin"
    builtins.mkdir()
    (builtins / "shipped.png").write_bytes(_PNG_BYTES)
    _patch_builtin_dir(monkeypatch, builtins)
    (images_dir / "shipped.png").write_bytes(_PNG_BYTES)

    response = await client.delete(
        "/api/v1/images/shipped.png",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 403
    # File must still exist after a rejected delete.
    assert (images_dir / "shipped.png").exists()


@pytest.mark.asyncio
async def test_delete_in_use_returns_409_until_forced(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    _patch_builtin_dir(monkeypatch, tmp_path / "no-builtins")
    (images_dir / "icon.png").write_bytes(_PNG_BYTES)

    # Create a board that references the image as an object icon.
    create = await client.post(
        "/api/v1/boards",
        json={"name": "uses-icon", "alias": "Uses Icon"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert create.status_code == 201

    add_object = await client.post(
        "/api/v1/boards/uses-icon/objects",
        json={
            "id": "img1",
            "type": "image",
            "x": 10,
            "y": 10,
            "image_src": "icon.png",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert add_object.status_code in (200, 201), add_object.text

    # First attempt: server reports usage and refuses.
    blocked = await client.delete(
        "/api/v1/images/icon.png",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["usage"][0]["board"] == "uses-icon"
    assert (images_dir / "icon.png").exists()

    # Forced delete succeeds.
    forced = await client.delete(
        "/api/v1/images/icon.png?force=true",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert forced.status_code == 204
    assert not (images_dir / "icon.png").exists()


@pytest.mark.asyncio
async def test_usage_endpoint_lists_referencing_boards(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    _patch_builtin_dir(monkeypatch, tmp_path / "no-builtins")
    (images_dir / "bg.png").write_bytes(_PNG_BYTES)

    await client.post(
        "/api/v1/boards",
        json={
            "name": "with-bg",
            "alias": "With BG",
            "background_image": "bg.png",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    usage = await client.get(
        "/api/v1/images/bg.png/usage",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert usage.status_code == 200
    body = usage.json()
    assert body[0]["board"] == "with-bg"
    assert body[0]["is_background"] is True


# ---------------------------------------------------------------------------
# Upload hardening: stem sanitisation, builtin protection, GIF rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_sanitizes_windows_path_stem(client, admin_token, tmp_path, monkeypatch):
    _patch_dirs(monkeypatch, tmp_path)
    resp = await client.post(
        "/api/v1/images",
        files={"file": (r"C:\Users\x\my icon.png", _PNG_BYTES, "image/png")},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201
    name = resp.json()["name"]
    assert "\\" not in name and "/" not in name and " " not in name
    # The sanitised name must be addressable by the delete endpoint.
    del_resp = await client.delete(
        f"/api/v1/images/{name}?force=true",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert del_resp.status_code == 204


@pytest.mark.asyncio
async def test_upload_cannot_overwrite_builtin(client, admin_token, tmp_path, monkeypatch):
    _patch_dirs(monkeypatch, tmp_path)
    builtin_dir = tmp_path / "builtin"
    builtin_dir.mkdir()
    (builtin_dir / "server.png").write_bytes(_PNG_BYTES)
    _patch_builtin_dir(monkeypatch, builtin_dir)
    resp = await client.post(
        "/api/v1/images",
        files={"file": ("server.png", _PNG_BYTES, "image/png")},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_upload_rejects_gif_with_faked_content_type(
    client, admin_token, tmp_path, monkeypatch
):
    _patch_dirs(monkeypatch, tmp_path)
    gif = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    resp = await client.post(
        "/api/v1/images",
        files={"file": ("anim.png", gif, "image/png")},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 415


async def test_uploads_are_served_with_a_sandboxing_csp(tmp_path: Path) -> None:
    (tmp_path / "icon.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>')
    upload_app = Starlette(routes=[Mount("/images", UploadStaticFiles(directory=str(tmp_path)))])
    async with AsyncClient(transport=ASGITransport(app=upload_app), base_url="http://t") as ac:
        response = await ac.get("/images/icon.svg")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == UPLOAD_CSP


def test_both_upload_mounts_use_the_csp_static_files() -> None:
    mounts = {r.path: r.app for r in app.routes if isinstance(r, Mount)}
    assert isinstance(mounts["/images"], UploadStaticFiles)
    assert isinstance(mounts["/boards/backgrounds"], UploadStaticFiles)


# ---------------------------------------------------------------------------
# Library visibility, usage scoping and upload integrity
# ---------------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_upload_never_replaces_an_existing_image(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    _patch_builtin_dir(monkeypatch, tmp_path / "no-builtins")
    (images_dir / "logo.png").write_bytes(b"in use")
    resp = await client.post(
        "/api/v1/images",
        files={"file": ("logo.png", _PNG_BYTES, "image/png")},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "logo_2.png"
    assert (images_dir / "logo.png").read_bytes() == b"in use"
    assert (images_dir / "logo_2.png").read_bytes() == _PNG_BYTES
    assert not [p for p in images_dir.iterdir() if p.name.startswith("upload_")]


@pytest.mark.asyncio
async def test_image_names_with_control_characters_are_refused(
    client, admin_token, tmp_path, monkeypatch
):
    _patch_dirs(monkeypatch, tmp_path)
    resp = await client.get("/api/v1/images/a%0Ab.png/usage", headers=_auth(admin_token))
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_image_list_is_for_board_editors_only(client, regular_token, tmp_path, monkeypatch):
    _patch_dirs(monkeypatch, tmp_path)
    monkeypatch.setattr("app.api.v1.images.can_edit_board", lambda _u, _n: False)
    resp = await client.get("/api/v1/images", headers=_auth(regular_token))
    assert resp.status_code == 403


async def _presentation_using(client, admin_token, name: str) -> None:
    resp = await client.post(
        "/api/v1/boards",
        json={"name": "deck", "view": {"type": "presentation", "background_image": "bg.png"}},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 201, resp.text
    cfg = (await client.get("/api/v1/boards/deck", headers=_auth(admin_token))).json()
    cfg["view"]["elements"] = [
        {"id": "e1", "kind": "image", "x": 0, "y": 0, "w": 10, "h": 10, "src": name}
    ]
    resp = await client.put(
        "/api/v1/boards/deck",
        json={"view": cfg["view"]},
        headers={**_auth(admin_token), "If-Match": str(cfg["version"])},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_usage_counts_presentation_elements(client, admin_token, tmp_path, monkeypatch):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    _patch_builtin_dir(monkeypatch, tmp_path / "no-builtins")
    (images_dir / "pic.png").write_bytes(_PNG_BYTES)
    await _presentation_using(client, admin_token, "pic.png")
    usage = (await client.get("/api/v1/images/pic.png/usage", headers=_auth(admin_token))).json()
    assert usage == [{"board": "deck", "alias": "", "object_ids": ["e1"], "is_background": False}]


@pytest.mark.asyncio
async def test_an_image_used_on_a_hidden_board_is_neither_named_nor_deleted(
    client, admin_token, tmp_path, monkeypatch
):
    images_dir = _patch_dirs(monkeypatch, tmp_path)
    _patch_builtin_dir(monkeypatch, tmp_path / "no-builtins")
    (images_dir / "pic.png").write_bytes(_PNG_BYTES)
    await _presentation_using(client, admin_token, "pic.png")
    monkeypatch.setattr("app.api.v1.images.can_view_board", lambda _u, _n: False)
    usage = await client.get("/api/v1/images/pic.png/usage", headers=_auth(admin_token))
    assert usage.json() == []
    resp = await client.delete("/api/v1/images/pic.png?force=true", headers=_auth(admin_token))
    assert resp.status_code == 409
    assert resp.json()["detail"]["usage"] == []
    assert (images_dir / "pic.png").exists()
