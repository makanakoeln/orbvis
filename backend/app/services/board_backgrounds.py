"""Background images of boards.

They are served without a login check (an <img> carries no token), so the name
of a file is what keeps it to the viewers of its board: random, and new with
every upload and every copy.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from app.core.config import settings
from app.core.image_security import BACKGROUND_SUFFIXES
from app.seed_boards import SEED_DIR

logger = logging.getLogger(__name__)

# What new_name gives: board name, 16 random bytes, image suffix.
_UPLOAD_NAME = re.compile(r"([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9]+")

# Set once the names of earlier uploads were made random.
_RENAMED_MARKER = ".backgrounds-renamed"
_STALE_LOCK_SECONDS = 600


def backgrounds_dir() -> Path:
    return Path(settings.boards_dir) / "backgrounds"


@functools.cache
def _shipped_names() -> frozenset[str]:
    # The demo backgrounds ship with OrbVis and are public anyway.
    seed = SEED_DIR / "backgrounds"
    return frozenset(p.name for p in seed.iterdir()) if seed.is_dir() else frozenset()


def new_name(board: str, suffix: str) -> str:
    return f"{board}.{secrets.token_urlsafe(16)}{suffix}"


def is_own(board: str, filename: str) -> bool:
    """Whether *filename* is a background uploaded for *board*.

    Board names hold no dot, so the part before the first one names the board.
    """
    return filename.split(".", 1)[0] == board and filename not in _shipped_names()


def upload_owner(filename: str) -> str | None:
    """The board *filename* was uploaded for, when it carries an upload name.

    Older names (``<board>.<ext>``, NagVis map images) say nothing about an
    owner: boards may share them.
    """
    m = _UPLOAD_NAME.fullmatch(filename)
    return m.group(1) if m else None


def remove_unused(
    board: str, keep: str | None, in_use: Callable[[], set[str | None] | None]
) -> None:
    """Delete the uploads of *board* other than *keep* that no board shows.

    Only files an upload created: anything else in the directory, such as a
    NagVis map image put there by hand, stays. *in_use* is asked only when
    there is such a file, as listing every board is the costly part; when it
    cannot tell (None), nothing is deleted.
    """
    try:
        candidates = [
            p
            for p in backgrounds_dir().glob(f"{board}.*")
            if p.name != keep and upload_owner(p.name) == board
        ]
        if not candidates:
            return
        used = in_use()
        if used is None:
            return
        for path in candidates:
            if path.name not in used:
                path.unlink(missing_ok=True)
    except OSError as exc:
        # Cleaning up is best effort: the change it follows is stored already.
        logger.warning("Could not remove old backgrounds of board %s: %s", board, exc)


def write_new(board: str, contents: bytes, suffix: str) -> str:
    """Store *contents* as a new background of *board* and return its name."""
    bg_dir = backgrounds_dir()
    bg_dir.mkdir(parents=True, exist_ok=True)
    name = new_name(board, suffix)
    fd, tmp = tempfile.mkstemp(dir=bg_dir, prefix=f".{board}.", suffix=".tmp")
    try:
        try:
            os.write(fd, contents)
        finally:
            os.close(fd)
        Path(tmp).replace(bg_dir / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return name


def copy_for(board: str, filename: str) -> str | None:
    """A copy of background *filename* under a new name of *board*, or None
    when the file is gone."""
    src = backgrounds_dir() / filename
    name = new_name(board, Path(filename).suffix)
    try:
        shutil.copyfile(src, src.with_name(name))
    except FileNotFoundError:
        return None
    return name


def _write_board(path: Path, data: dict[str, object]) -> None:
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def rename_guessable(boards_dir: Path) -> None:
    """Give every background uploaded before names were random a random name.

    Runs once, before any board is loaded. A file only one board shows and
    named after it (``<board>.<ext>``) is the old upload name; anything else,
    such as a NagVis map image shared by several boards, keeps its name.
    """
    marker = boards_dir / _RENAMED_MARKER
    if marker.exists():
        return
    # Several workers may start at once; one renames, the others go on.
    lock = boards_dir / f"{_RENAMED_MARKER}.lock"
    with contextlib.suppress(OSError):
        # Left by a start that died halfway; renaming takes seconds.
        if time.time() - lock.stat().st_mtime > _STALE_LOCK_SECONDS:
            lock.unlink()
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # Another worker renames; serve only once the boards name the new files.
        deadline = time.monotonic() + _STALE_LOCK_SECONDS
        while lock.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        return
    os.close(fd)
    try:
        if not marker.exists() and _rename_all(boards_dir):
            marker.touch()
    finally:
        lock.unlink(missing_ok=True)


def _rename_all(boards_dir: Path) -> bool:
    """Rename every candidate; False when one failed and is left for the next start."""
    bg_dir = boards_dir / "backgrounds"
    showing: dict[str, list[tuple[Path, dict[str, object]]]] = defaultdict(list)
    names: set[str] = set()
    for path in boards_dir.glob("*.json"):
        names.add(path.stem)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(bg := data.get("background_image"), str):
            showing[bg].append((path, data))
    renamed = 0
    complete = True
    for bg, boards in showing.items():
        suffix = Path(bg).suffix
        src = bg_dir / bg
        # The old upload name is the name of a board; a clone made before
        # names were random shows the file too.
        if (
            bg in _shipped_names()
            or suffix.lower() not in BACKGROUND_SUFFIXES
            or bg[: -len(suffix)] not in names
            or not src.is_file()
        ):
            continue
        if _give_own_copies(src, boards):
            # Each board names its new file before the old one goes, so a
            # crash in between leaves a spare file, never a board without one.
            with contextlib.suppress(OSError):
                src.unlink()
            renamed += len(boards)
        else:
            complete = False
    if renamed:
        logger.info("Gave %d board background(s) a new random name.", renamed)
    return complete


def _give_own_copies(src: Path, boards: list[tuple[Path, dict[str, object]]]) -> bool:
    for path, data in boards:
        name = new_name(path.stem, src.suffix)
        dst = src.with_name(name)
        try:
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
            _write_board(path, {**data, "background_image": name})
        except OSError as exc:
            dst.unlink(missing_ok=True)
            logger.warning("Could not rename the background of board %s: %s", path.stem, exc)
            return False
    return True


def sweep_temp_files() -> None:
    """Delete uploads a crash left half written."""
    for path in backgrounds_dir().glob(".*.tmp"):
        with contextlib.suppress(OSError):
            path.unlink()
